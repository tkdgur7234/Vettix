"""Vettix 멀티 에이전트 2-Pass 병렬 오케스트레이터, 최대 1회 재조사 게이트, SSE 제너레이터 및 CLI 진입점.

실행 예시:
    python -m backend.app.agents.orchestrator "NVDA"
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import time
import uuid
from collections.abc import AsyncGenerator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from backend.app.agents.auditor import (
    AuditLLMOutput,
    EvidenceVerificationSummary,
    run_auditor_pass1_grounding,
    run_auditor_pass2_structure,
    verify_and_inject_evidence_urls,
)
from backend.app.agents.base import EvidenceCatalog, EvidenceEntry, GeminiAgentClient
from backend.app.agents.catalyst import (
    run_catalyst_pass1_grounding,
    run_catalyst_pass2_structure,
)
from backend.app.config import Settings, get_settings
from backend.app.db.repository import BigQueryRepository
from backend.app.exceptions import (
    InvalidTickerError,
    VettixError,
    format_log_error,
)
from backend.app.schemas import (
    AnalysisMode,
    AnalysisResult,
    CatalystEvidenceItem,
    ChartEvent,
    EventType,
    RawEventInput,
    RiskItem,
    RiskLevel,
    UnmappedEvidence,
)
from backend.app.services.yfinance_tool import (
    extract_chart_window_context,
    fetch_chart_data,
    normalize_and_prevalidate_ticker,
    snap_events_to_trading_days,
)

logger = logging.getLogger(__name__)

NO_OFFICIAL_CATALYST_VERDICT = "확인된 공식 재료 없음 (투기적 수급 가능성)"
MAX_REINVESTIGATIONS = 1
MAX_SUMMARY_LINES = 3

KOREAN_CHAR_RE = re.compile(r"[가-힣]")
SUMMARY_TOKEN_RE = re.compile(r"[가-힣]{2,}|[A-Za-z0-9]+(?:[.,][A-Za-z0-9]+)*")
SUMMARY_STOPWORDS: frozenset[str] = frozenset(
    {
        "기록하며",
        "발표했습니다",
        "확인되었습니다",
        "진행",
        "중입니다",
        "관련",
        "관련하여",
        "바탕으로",
        "대비",
        "기준",
        "규모의",
        "통해",
        "따른",
        "있는",
        "있으며",
        "있습니다",
        "대한",
        "에서",
        "으로",
        "하며",
        "공식적인",
        "재료가",
    }
)
KOREAN_PARTICLE_SUFFIXES: tuple[str, ...] = (
    "에서는",
    "으로는",
    "이라는",
    "에서도",
    "으로",
    "에서",
    "에게",
    "까지",
    "부터",
    "보다",
    "처럼",
    "에는",
    "에도",
    "과의",
    "와의",
    "은",
    "는",
    "이",
    "가",
    "을",
    "를",
    "의",
    "에",
    "와",
    "과",
    "로",
    "도",
    "만",
)
EVENT_TYPE_PRIORITY: dict[EventType, int] = {
    "OFFICIAL_RISK": 4,
    "OFFICIAL": 3,
    "ANALYST_MEDIA": 2,
    "RUMOR_THEME": 1,
}
RISK_SEVERITY_PRIORITY: dict[str, int] = {
    "LOW": 1,
    "MODERATE": 2,
    "HIGH": 3,
}
VALID_ANALYSIS_MODES: frozenset[str] = frozenset({"default", "append", "refresh"})
ISO_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CACHE_TTL_HOURS = 24


@dataclass(frozen=True)
class AnalysisRunSummary:
    """단독 CLI 및 호출자용 실행 결과 요약."""

    analysis_id: str
    result: AnalysisResult
    elapsed_ms: int
    evidence_map: dict[str, EvidenceEntry]
    rejected_evidence_ids: list[str]
    bq_saved: bool
    stage_timings_ms: dict[str, int] = field(default_factory=dict)
    ticker_news_count: int = 0
    chart_start_date: str | None = None
    chart_end_date: str | None = None
    inflection_dates: list[str] = field(default_factory=list)


def format_sse_frame(event: str, data: dict[str, Any]) -> str:
    """브라우저 EventSource 호환 SSE 프레임 문자열을 포맷한다."""
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


def _normalize_url_key(url: str) -> str:
    """중복 마커 병합 비교용 URL 정규화 키(실제 반환 URL 원본은 보존)."""
    cleaned = url.strip()
    try:
        parts = urlsplit(cleaned)
        path = parts.path.rstrip("/") or "/"
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, parts.query, ""))
    except ValueError:
        return cleaned.rstrip("/")


def _contains_korean(text: str) -> bool:
    return bool(KOREAN_CHAR_RE.search(text))


def _strip_korean_particle(token: str) -> str:
    for suffix in KOREAN_PARTICLE_SUFFIXES:
        if len(token) > len(suffix) + 1 and token.endswith(suffix):
            return token[: -len(suffix)]
    return token


def _extract_summary_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for raw in SUMMARY_TOKEN_RE.findall(text):
        cleaned = raw.lower().replace(",", "")
        if cleaned in SUMMARY_STOPWORDS:
            continue
        stemmed = _strip_korean_particle(cleaned)
        if len(stemmed) >= 2 and stemmed not in SUMMARY_STOPWORDS:
            tokens.add(stemmed)
    return tokens


def _extract_char_bigrams(text: str) -> set[str]:
    compact = re.sub(r"[^가-힣a-zA-Z0-9]", "", text).lower()
    if len(compact) < 2:
        return set()
    return {compact[i : i + 2] for i in range(len(compact) - 1)}


def _is_semantically_redundant(candidate: str, existing_lines: Sequence[str]) -> bool:
    """기존 채택 요약 문장과 핵심 명사·수치·문자 n-gram이 과도하게 겹치는지 판별한다."""
    cand_norm = re.sub(r"\s+", "", candidate).lower()
    cand_tokens = _extract_summary_tokens(candidate)
    cand_bigrams = _extract_char_bigrams(candidate)

    for existing in existing_lines:
        exist_norm = re.sub(r"\s+", "", existing).lower()
        if cand_norm == exist_norm or cand_norm in exist_norm or exist_norm in cand_norm:
            return True

        exist_tokens = _extract_summary_tokens(existing)
        if cand_tokens and exist_tokens:
            min_tok = min(len(cand_tokens), len(exist_tokens))
            if min_tok >= 2:
                shared = cand_tokens & exist_tokens
                if (len(shared) / min_tok) >= 0.45:
                    return True

        exist_bigrams = _extract_char_bigrams(existing)
        if cand_bigrams and exist_bigrams:
            min_bg = min(len(cand_bigrams), len(exist_bigrams))
            if min_bg >= 6:
                shared_bg = cand_bigrams & exist_bigrams
                if (len(shared_bg) / min_bg) >= 0.50:
                    return True

    return False


def _should_trigger_reinvestigation(
    _audit_output: AuditLLMOutput,
    verification: EvidenceVerificationSummary,
) -> bool:
    """Step 4 Gate (PRD.md 기준): 공식 근거(OFFICIAL) 부재 또는 핵심 호재 URL 검증 실패 시에만 재조사."""
    return (
        (not verification.has_verified_official_catalyst)
        or verification.core_catalyst_url_failed
    )


def _build_default_reinvestigation_question(ticker: str, peak_date: str | None) -> str:
    date_part = f"around {peak_date}" if peak_date else "recently"
    return (
        f"Check official SEC filings (Form 8-K, 10-Q, 10-K, S-3), official company IR press releases, "
        f"and verified contract or FDA announcements for {ticker} {date_part} to confirm whether "
        f"any verified official catalyst exists."
    )


def _build_raw_events_from_verified(
    verification: EvidenceVerificationSummary,
    evidence_map: Mapping[str, EvidenceEntry],
) -> list[RawEventInput]:
    """검증 통과된 catalysts 및 (URL 존재하는) risks만 차트 날짜 보정기 입력으로 변환한다."""
    allowed_urls = {entry.url for entry in evidence_map.values()}
    raw_events: list[RawEventInput] = []

    for cat in verification.verified_catalysts:
        if cat.url not in allowed_urls:
            logger.warning(
                format_log_error(
                    "orchestrator",
                    "UnverifiedUrlBlocked",
                    f"Catalyst 미검증 URL 차단: {cat.url}",
                )
            )
            continue
        raw_events.append(
            RawEventInput(
                original_date=cat.original_date,
                event_type=cat.event_type,
                label=cat.label,
                url=cat.url,
                summary=cat.summary,
            )
        )

    for risk in verification.verified_risks:
        if not risk.url:
            continue
        if risk.url not in allowed_urls:
            logger.warning(
                format_log_error(
                    "orchestrator",
                    "UnverifiedUrlBlocked",
                    f"Risk 미검증 URL 차단: {risk.url}",
                )
            )
            continue
        raw_events.append(
            RawEventInput(
                original_date=risk.original_date,
                event_type="OFFICIAL_RISK",
                label=risk.label,
                url=risk.url,
                summary=risk.summary,
            )
        )

    return raw_events


def _merge_event_labels(existing_label: str, incoming_label: str) -> str:
    """동일 (snapped_date, url) 마커 병합 시 중복 라벨을 깔끔하게 통합한다."""
    a = existing_label.strip()
    b = incoming_label.strip()
    if not b or b == a or b in a:
        return a
    if not a or a in b:
        return b
    merged = f"{a} / {b}"
    return merged if len(merged) <= 90 else a


def _deduplicate_chart_events(events: Sequence[ChartEvent]) -> list[ChartEvent]:
    """동일 snapped_date와 동일 url을 가진 중복 chart_events를 병합·제거하고 시간 오름차순 정렬한다."""
    grouped: dict[tuple[str, str], ChartEvent] = {}

    for ev in events:
        key = (ev.snapped_date, _normalize_url_key(ev.url))
        existing = grouped.get(key)
        if existing is None:
            grouped[key] = ev
            continue

        existing_prio = EVENT_TYPE_PRIORITY.get(existing.event_type, 0)
        incoming_prio = EVENT_TYPE_PRIORITY.get(ev.event_type, 0)
        primary, secondary = (ev, existing) if incoming_prio > existing_prio else (existing, ev)

        is_non_trading = primary.is_non_trading_day or secondary.is_non_trading_day
        if primary.is_non_trading_day:
            orig_date = primary.original_date
            nt_note = primary.non_trading_note
        elif secondary.is_non_trading_day:
            orig_date = secondary.original_date
            nt_note = secondary.non_trading_note
        else:
            orig_date = primary.original_date
            nt_note = None

        grouped[key] = ChartEvent(
            event_id=primary.event_id,
            snapped_date=primary.snapped_date,
            original_date=orig_date,
            is_non_trading_day=is_non_trading,
            non_trading_note=nt_note,
            event_type=primary.event_type,
            label=_merge_event_labels(primary.label, secondary.label),
            url=primary.url,
        )

    deduped = sorted(
        grouped.values(),
        key=lambda item: (item.snapped_date, item.original_date, item.label, item.url),
    )

    return [
        item.model_copy(update={"event_id": f"evt-{idx}"})
        for idx, item in enumerate(deduped, start=1)
    ]


def _deduplicate_unmapped_evidences(items: Sequence[UnmappedEvidence]) -> list[UnmappedEvidence]:
    """동일 (reason, url) 중복 unmapped_evidences를 정리하고 ID를 재부여한다."""
    grouped: dict[tuple[str, str], UnmappedEvidence] = {}
    for item in items:
        key = (item.reason, _normalize_url_key(item.url))
        existing = grouped.get(key)
        if existing is None:
            grouped[key] = item
            continue
        if EVENT_TYPE_PRIORITY.get(item.event_type, 0) > EVENT_TYPE_PRIORITY.get(existing.event_type, 0):
            grouped[key] = item

    return [
        ev.model_copy(update={"event_id": f"unmapped-{idx}"})
        for idx, ev in enumerate(grouped.values(), start=1)
    ]


def _merge_summary_lines(
    *,
    audit_lines: list[str],
    catalyst_lines: list[str],
    has_official: bool,
) -> list[str]:
    """최종 summary_lines를 최대 3줄 한국어 문장으로 정제한다.

    - 공식 재료 부재 시 표준 확정 문구를 1번 줄로 고정한다.
    - 한국어 포함 문장을 우선 채택해 영문 혼재 문장을 제거한다.
    """
    merged: list[str] = []
    if not has_official:
        merged.append(NO_OFFICIAL_CATALYST_VERDICT)

    # Catalyst 핵심 재료 1줄 + Auditor 리스크 핵심 우선 조합으로 균형 있는 3줄 요약 생성
    interleaved: list[str] = []
    max_len = max(len(catalyst_lines), len(audit_lines))
    for i in range(max_len):
        if i < len(catalyst_lines):
            interleaved.append(catalyst_lines[i])
        if i < len(audit_lines):
            interleaved.append(audit_lines[i])

    korean_candidates: list[str] = []
    fallback_candidates: list[str] = []
    for raw_line in interleaved:
        cleaned = " ".join(raw_line.split()).strip()
        if not cleaned or cleaned in merged:
            continue
        if _contains_korean(cleaned):
            if cleaned not in korean_candidates:
                korean_candidates.append(cleaned)
        else:
            if cleaned not in fallback_candidates:
                fallback_candidates.append(cleaned)

    for line in korean_candidates:
        if len(merged) >= MAX_SUMMARY_LINES:
            break
        if _is_semantically_redundant(line, merged):
            continue
        merged.append(line)

    # 한국어 문장이 하나도 없는 극단적 예외 시에만 폴백 채택
    if not merged:
        for line in fallback_candidates:
            if len(merged) >= MAX_SUMMARY_LINES:
                break
            if _is_semantically_redundant(line, merged):
                continue
            merged.append(line)

    return merged[:MAX_SUMMARY_LINES]


def _resolve_final_risk_level(
    raw_risk_level: RiskLevel,
    *,
    has_official: bool,
) -> RiskLevel:
    if not has_official and raw_risk_level == "LOW":
        return "SPECULATIVE"
    return raw_risk_level


def _validate_mode(raw_mode: str | None) -> AnalysisMode:
    """분석 모드 쿼리 파라미터(default | append | refresh)를 검증한다."""
    cleaned = (raw_mode or "default").strip().lower()
    if cleaned not in VALID_ANALYSIS_MODES:
        raise VettixError(
            f"지원하지 않는 분석 모드입니다: {raw_mode!r} (허용: default, append, refresh)",
            code="INVALID_PARAMETERS",
            http_status=400,
        )
    return cleaned  # type: ignore[return-value]


def _parse_optional_iso_date(raw_value: str | None, field_name: str) -> str | None:
    """YYYY-MM-DD 형식 및 실존 달력 날짜 여부를 검증한다."""
    if raw_value is None:
        return None
    cleaned = raw_value.strip()
    if not cleaned:
        return None
    if not ISO_DATE_ONLY_RE.match(cleaned):
        raise VettixError(
            f"{field_name}는 'YYYY-MM-DD' 형식이어야 합니다: {raw_value!r}",
            code="INVALID_PARAMETERS",
            http_status=400,
        )
    try:
        date.fromisoformat(cleaned)
    except ValueError as exc:
        raise VettixError(
            f"{field_name}가 유효한 날짜가 아닙니다: {raw_value!r}",
            code="INVALID_PARAMETERS",
            http_status=400,
        ) from exc
    return cleaned


def validate_and_clamp_date_window(
    start_date: str | None,
    end_date: str | None,
    *,
    window_start: str,
    window_end: str,
) -> tuple[str, str] | None:
    """사용자 지정 start_date/end_date를 검증하고 최근 60거래일 차트 범위 내로 클램핑한다."""
    parsed_start = _parse_optional_iso_date(start_date, "start_date")
    parsed_end = _parse_optional_iso_date(end_date, "end_date")
    if parsed_start is None and parsed_end is None:
        return None

    if parsed_start is not None and parsed_end is not None and parsed_start > parsed_end:
        raise VettixError(
            f"start_date({parsed_start})는 end_date({parsed_end})보다 늦을 수 없습니다.",
            code="INVALID_PARAMETERS",
            http_status=400,
        )

    if parsed_end is not None and parsed_end < window_start:
        raise VettixError(
            f"end_date({parsed_end})가 최근 60거래일 차트 시작일({window_start}) 이전입니다.",
            code="INVALID_PARAMETERS",
            http_status=400,
        )
    if parsed_start is not None and parsed_start > window_end:
        raise VettixError(
            f"start_date({parsed_start})가 최근 60거래일 차트 종료일({window_end}) 이후입니다.",
            code="INVALID_PARAMETERS",
            http_status=400,
        )

    clamped_start = max(parsed_start or window_start, window_start)
    clamped_end = min(parsed_end or window_end, window_end)
    if clamped_start > clamped_end:
        raise VettixError(
            f"지정한 구간이 최근 60거래일 범위({window_start} ~ {window_end})와 겹치지 않습니다.",
            code="INVALID_PARAMETERS",
            http_status=400,
        )
    return clamped_start, clamped_end


def _is_similar_event_label(a: str, b: str, *, threshold: float = 0.55) -> bool:
    """URL 변동과 무관하게 두 이벤트 제목이 동일 사건을 가리키는지 판별한다."""
    compact_a = re.sub(r"[^가-힣a-zA-Z0-9]", "", a or "").lower()
    compact_b = re.sub(r"[^가-힣a-zA-Z0-9]", "", b or "").lower()
    if not compact_a or not compact_b:
        return False
    if compact_a == compact_b:
        return True
    if min(len(compact_a), len(compact_b)) >= 6 and (
        compact_a in compact_b or compact_b in compact_a
    ):
        return True

    tokens_a = _extract_summary_tokens(a or "")
    tokens_b = _extract_summary_tokens(b or "")
    if tokens_a and tokens_b:
        min_tok = min(len(tokens_a), len(tokens_b))
        if min_tok >= 2 and (len(tokens_a & tokens_b) / min_tok) >= threshold:
            return True

    bigrams_a = _extract_char_bigrams(a or "")
    bigrams_b = _extract_char_bigrams(b or "")
    if bigrams_a and bigrams_b:
        min_bg = min(len(bigrams_a), len(bigrams_b))
        if min_bg >= 5 and (len(bigrams_a & bigrams_b) / min_bg) >= threshold:
            return True

    return False


def _parse_stored_analysis_result(report_json: str) -> AnalysisResult | None:
    """BigQuery에 저장된 report_json 문자열을 AnalysisResult로 안전 파싱한다."""
    try:
        return AnalysisResult.model_validate_json(report_json)
    except Exception as exc:
        logger.warning(
            format_log_error(
                "orchestrator",
                "StoredReportParseError",
                f"저장된 report_json 파싱 실패(캐시/누적 기준 무시): {type(exc).__name__}: {exc}",
            )
        )
        return None


def _build_negative_context_list(
    base_result: AnalysisResult | None,
    *,
    focus_start: str | None = None,
    focus_end: str | None = None,
    max_items: int = 15,
) -> list[str]:
    """기존 분석에서 확보한 (original_date, event_type, label)을 제외 목록으로 구성한다."""
    if base_result is None:
        return []

    raw_items: list[tuple[str | None, str, str]] = []
    for ev in base_result.chart_events:
        raw_items.append((ev.original_date or ev.snapped_date, ev.event_type, ev.label))
    for cat in base_result.catalysts:
        raw_items.append((cat.original_date, cat.event_type, cat.label))
    for risk in base_result.risks:
        if risk.original_date:
            raw_items.append((risk.original_date, "OFFICIAL_RISK", risk.label))
    for unmapped in base_result.unmapped_evidences:
        raw_items.append((unmapped.original_date, unmapped.event_type, unmapped.label))

    in_window: list[tuple[str | None, str, str]] = []
    others: list[tuple[str | None, str, str]] = []
    for dt_str, etype, lbl in raw_items:
        clean_lbl = " ".join((lbl or "").split()).strip()
        if not clean_lbl:
            continue
        if focus_start and focus_end and dt_str and focus_start <= dt_str <= focus_end:
            in_window.append((dt_str, etype, clean_lbl))
        else:
            others.append((dt_str, etype, clean_lbl))

    ordered = [*in_window, *others]
    selected: list[tuple[str | None, str, str]] = []
    for dt_str, etype, clean_lbl in ordered:
        duplicate = any(
            prev_dt == dt_str and prev_type == etype and _is_similar_event_label(prev_lbl, clean_lbl)
            for prev_dt, prev_type, prev_lbl in selected
        )
        if duplicate:
            continue
        selected.append((dt_str, etype, clean_lbl))
        if len(selected) >= max_items:
            break

    return [
        f"{dt_str or '날짜미확인'} | {etype} | {clean_lbl}"
        for dt_str, etype, clean_lbl in selected
    ]


def _merge_analysis_results(
    *,
    base: AnalysisResult,
    incoming_catalysts: Sequence[CatalystEvidenceItem],
    incoming_risks: Sequence[RiskItem],
    incoming_chart_events: Sequence[ChartEvent],
    incoming_unmapped: Sequence[UnmappedEvidence],
    incoming_audit_lines: Sequence[str],
    incoming_catalyst_lines: Sequence[str],
    incoming_risk_level: RiskLevel,
    incoming_reinvestigated: bool,
    analyzed_at_iso: str,
) -> AnalysisResult:
    """기존 결과와 신규 탐색 결과를 URL이 아닌 날짜·유형·제목 유사도 기준으로 병합·중복 제거한다."""
    merged_chart_events: list[ChartEvent] = list(base.chart_events)
    for new_ev in incoming_chart_events:
        matched_idx: int | None = None
        for idx, existing in enumerate(merged_chart_events):
            if existing.snapped_date != new_ev.snapped_date:
                continue
            if existing.event_type == new_ev.event_type and _is_similar_event_label(
                existing.label, new_ev.label
            ):
                matched_idx = idx
                break
            if existing.event_type != new_ev.event_type and _is_similar_event_label(
                existing.label, new_ev.label, threshold=0.70
            ):
                matched_idx = idx
                break

        if matched_idx is None:
            merged_chart_events.append(new_ev)
            continue

        existing = merged_chart_events[matched_idx]
        existing_prio = EVENT_TYPE_PRIORITY.get(existing.event_type, 0)
        new_prio = EVENT_TYPE_PRIORITY.get(new_ev.event_type, 0)
        if new_prio > existing_prio:
            merged_chart_events[matched_idx] = new_ev

    merged_chart_events.sort(
        key=lambda item: (item.snapped_date, item.original_date, item.label, item.url)
    )
    final_chart_events = [
        item.model_copy(update={"event_id": f"evt-{idx}"})
        for idx, item in enumerate(merged_chart_events, start=1)
    ]

    merged_catalysts: list[CatalystEvidenceItem] = list(base.catalysts)
    for cat in incoming_catalysts:
        dup = any(
            (
                existing.event_type == cat.event_type
                and existing.original_date == cat.original_date
                and _is_similar_event_label(existing.label, cat.label)
            )
            or (
                existing.event_type == cat.event_type
                and _is_similar_event_label(existing.label, cat.label, threshold=0.75)
            )
            for existing in merged_catalysts
        )
        if not dup:
            merged_catalysts.append(cat)

    merged_risks: list[RiskItem] = list(base.risks)
    for risk in incoming_risks:
        matched_risk_idx: int | None = None
        for idx, existing in enumerate(merged_risks):
            if (
                existing.original_date == risk.original_date
                and existing.category.strip().upper() == risk.category.strip().upper()
                and _is_similar_event_label(existing.label, risk.label)
            ):
                matched_risk_idx = idx
                break
            if (
                existing.category.strip().upper() == risk.category.strip().upper()
                and _is_similar_event_label(existing.label, risk.label, threshold=0.75)
            ):
                matched_risk_idx = idx
                break
        if matched_risk_idx is None:
            merged_risks.append(risk)
        else:
            existing_risk = merged_risks[matched_risk_idx]
            if RISK_SEVERITY_PRIORITY.get(risk.severity, 0) > RISK_SEVERITY_PRIORITY.get(
                existing_risk.severity, 0
            ):
                merged_risks[matched_risk_idx] = risk

    merged_unmapped: list[UnmappedEvidence] = []
    for item in [*base.unmapped_evidences, *incoming_unmapped]:
        already_on_chart = any(
            (ev.original_date == item.original_date or ev.snapped_date == item.original_date)
            and _is_similar_event_label(ev.label, item.label, threshold=0.60)
            for ev in final_chart_events
        )
        if already_on_chart:
            continue
        dup = any(
            existing.reason == item.reason
            and existing.event_type == item.event_type
            and _is_similar_event_label(existing.label, item.label)
            for existing in merged_unmapped
        )
        if not dup:
            merged_unmapped.append(item)

    final_unmapped = [
        ev.model_copy(update={"event_id": f"unmapped-{idx}"})
        for idx, ev in enumerate(merged_unmapped, start=1)
    ]

    merged_has_official = any(cat.event_type == "OFFICIAL" for cat in merged_catalysts)
    base_non_verdict_lines = [
        line for line in base.summary_lines if line.strip() != NO_OFFICIAL_CATALYST_VERDICT
    ]
    merged_summary_lines = _merge_summary_lines(
        audit_lines=[*incoming_audit_lines, *base_non_verdict_lines],
        catalyst_lines=list(incoming_catalyst_lines),
        has_official=merged_has_official,
    )

    risk_order = {"LOW": 1, "MODERATE": 2, "SPECULATIVE": 3, "HIGH_RISK": 4}
    base_risk = base.risk_level
    if merged_has_official and base_risk == "SPECULATIVE":
        resolved_risk: RiskLevel = incoming_risk_level
    elif risk_order.get(incoming_risk_level, 0) >= risk_order.get(base_risk, 0):
        resolved_risk = incoming_risk_level
    else:
        resolved_risk = base_risk
    resolved_risk = _resolve_final_risk_level(resolved_risk, has_official=merged_has_official)

    return AnalysisResult(
        ticker=base.ticker,
        risk_level=resolved_risk,
        summary_lines=merged_summary_lines,
        catalysts=merged_catalysts,
        risks=merged_risks,
        chart_events=final_chart_events,
        unmapped_evidences=final_unmapped,
        reinvestigated=base.reinvestigated or incoming_reinvestigated,
        cached=False,
        analyzed_at=analyzed_at_iso,
    )


async def analyze_ticker_stream(
    raw_ticker: str,
    *,
    mode: str = "default",
    start_date: str | None = None,
    end_date: str | None = None,
    settings: Settings | None = None,
    repository: BigQueryRepository | None = None,
    meta_out: dict[str, Any] | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """2-Pass 병렬 멀티 에이전트 파이프라인을 실행하며 SSE 이벤트(progress/result/error)를 생성한다.

    - mode='default' (구간 미지정): 최근 24시간 내 BigQuery 캐시가 있으면 LLM 없이 즉시 반환한다.
    - mode='append' (또는 start_date/end_date 지정): 기존 결과의 제외 목록(Negative Context)을 주입해
      누락된 재료(또는 지정 구간)를 추가 탐색한 뒤 URL 비의존 중복 제거·병합하여 새 행으로 INSERT한다.
    - mode='refresh': 캐시를 무시하고 처음부터 신규 분석 후 새 행으로 INSERT한다.
    """
    started = time.perf_counter()
    analysis_id = str(uuid.uuid4())
    rejected_ids_all: list[str] = []
    catalog = EvidenceCatalog()
    bq_saved = False
    stage_timings_ms: dict[str, int] = {}
    bg_log_tasks: list[asyncio.Task[None]] = []

    try:
        parsed_mode = _validate_mode(mode)
        raw_start_parsed = _parse_optional_iso_date(start_date, "start_date")
        raw_end_parsed = _parse_optional_iso_date(end_date, "end_date")
        if raw_start_parsed is not None and raw_end_parsed is not None and raw_start_parsed > raw_end_parsed:
            raise VettixError(
                f"start_date({raw_start_parsed})는 end_date({raw_end_parsed})보다 늦을 수 없습니다.",
                code="INVALID_PARAMETERS",
                http_status=400,
            )

        has_subwindow_request = raw_start_parsed is not None or raw_end_parsed is not None
        effective_mode: AnalysisMode = "append" if (has_subwindow_request and parsed_mode == "default") else parsed_mode
        normalized_ticker = normalize_and_prevalidate_ticker(raw_ticker)

        cfg = settings or get_settings()
        repo = repository if repository is not None else BigQueryRepository(cfg)
        agent_client = GeminiAgentClient(settings=cfg, repository=repo)

        # Step 0 & Step 1: Gatekeeper (+ default 모드 시 24시간 BigQuery 캐시 우선 확인)
        yield {
            "event": "progress",
            "data": {
                "step": "quant_gatekeeper",
                "message": f"{normalized_ticker} 미국 상장 주식 검증 및 최근 분석 이력 확인 중...",
            },
        }

        if effective_mode == "default" and not has_subwindow_request:
            t_cache = time.perf_counter()
            cached_record = await asyncio.to_thread(
                repo.fetch_latest_cached_audit,
                normalized_ticker,
                ttl_hours=CACHE_TTL_HOURS,
            )
            stage_timings_ms["bq_cache_lookup_ms"] = int((time.perf_counter() - t_cache) * 1000)
            if cached_record is not None:
                parsed_cached = _parse_stored_analysis_result(cached_record.report_json)
                if parsed_cached is not None:
                    cached_result = parsed_cached.model_copy(
                        update={
                            "cached": True,
                            "analyzed_at": cached_record.created_at_iso,
                        }
                    )
                    if meta_out is not None:
                        meta_out["analysis_id"] = cached_record.analysis_id
                        meta_out["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
                        meta_out["evidence_map"] = {}
                        meta_out["rejected_evidence_ids"] = []
                        meta_out["bq_saved"] = False
                        meta_out["cached"] = True
                        meta_out["stage_timings_ms"] = stage_timings_ms
                        meta_out["ticker_news_count"] = 0
                    yield {
                        "event": "result",
                        "data": cached_result.model_dump(),
                    }
                    return

        t0 = time.perf_counter()
        chart = await asyncio.to_thread(fetch_chart_data, normalized_ticker)
        stage_timings_ms["stage1_yfinance_ms"] = int((time.perf_counter() - t0) * 1000)

        ticker = chart.ticker
        peak_date = chart.quant_snapshot.peak_date
        window_ctx = extract_chart_window_context(chart.ohlcv)
        chart_start_date = window_ctx.chart_start_date
        chart_end_date = window_ctx.chart_end_date
        inflection_dates = window_ctx.inflection_dates
        ticker_news_count = len(chart.ticker_news)

        focus_start: str | None = None
        focus_end: str | None = None
        is_subwindow_focus = False
        active_start = chart_start_date
        active_end = chart_end_date
        active_inflections = inflection_dates
        active_peak = peak_date

        if has_subwindow_request:
            if not chart_start_date or not chart_end_date:
                raise VettixError(
                    "60거래일 차트 기간 정보를 확인할 수 없어 구간 탐색을 수행할 수 없습니다.",
                    code="INVALID_PARAMETERS",
                    http_status=400,
                )
            clamped = validate_and_clamp_date_window(
                raw_start_parsed,
                raw_end_parsed,
                window_start=chart_start_date,
                window_end=chart_end_date,
            )
            if clamped is not None:
                focus_start, focus_end = clamped
                is_subwindow_focus = True
                active_start = focus_start
                active_end = focus_end
                sub_bars = [b for b in chart.ohlcv if focus_start <= b.time <= focus_end]
                if sub_bars:
                    sub_ctx = extract_chart_window_context(
                        sub_bars,
                        analysis_trading_days=len(sub_bars),
                    )
                    active_inflections = sub_ctx.inflection_dates
                    active_peak = max(sub_bars, key=lambda b: b.close).time
                else:
                    active_inflections = []

        base_result: AnalysisResult | None = None
        excluded_events: list[str] = []
        if effective_mode == "append":
            prior_record = await asyncio.to_thread(repo.fetch_latest_audit_by_ticker, ticker)
            if prior_record is not None:
                base_result = _parse_stored_analysis_result(prior_record.report_json)
                excluded_events = _build_negative_context_list(
                    base_result,
                    focus_start=focus_start,
                    focus_end=focus_end,
                )

        if chart.ticker_news:
            catalog.add_ticker_news(chart.ticker_news)
        else:
            logger.info(
                "[orchestrator] [Info] [%s ticker_news 0건 — Google Search Grounding 중심으로 분석 진행]",
                ticker,
            )

        # Phase A (병렬 Pass 1): Catalyst 재료 검색 + Auditor 악재·오버행 검색 동시 실행
        focus_label = f" ({active_start} ~ {active_end})" if is_subwindow_focus and active_start and active_end else ""
        yield {
            "event": "progress",
            "data": {
                "step": "catalyst_search",
                "message": (
                    f"{ticker}{focus_label} 누적 추가 탐색(Pass 1) 진행 중..."
                    if effective_mode == "append"
                    else f"{ticker} 상승 재료 및 오버행·악재 웹 검색(Pass 1) 병렬 진행 중..."
                ),
            },
        }
        t_p1 = time.perf_counter()
        catalyst_grounding, risk_grounding = await asyncio.gather(
            run_catalyst_pass1_grounding(
                ticker=ticker,
                peak_date=active_peak,
                settings=cfg,
                chart_start_date=active_start,
                chart_end_date=active_end,
                inflection_dates=active_inflections,
                excluded_events=excluded_events,
                is_subwindow_focus=is_subwindow_focus,
            ),
            run_auditor_pass1_grounding(
                ticker=ticker,
                peak_date=active_peak,
                settings=cfg,
                chart_start_date=active_start,
                chart_end_date=active_end,
                inflection_dates=active_inflections,
                excluded_events=excluded_events,
                is_subwindow_focus=is_subwindow_focus,
            ),
        )
        stage_timings_ms["pass1_parallel_ms"] = int((time.perf_counter() - t_p1) * 1000)
        stage_timings_ms["catalyst_grounding_ms"] = catalyst_grounding.latency_ms
        stage_timings_ms["auditor_grounding_ms"] = risk_grounding.latency_ms

        # 결정론적 순서로 EvidenceCatalog 등록 후 grounding 로그는 Pass 2와 겹쳐 비동기 백그라운드 적재
        catalog.add_grounding_chunks(catalyst_grounding.chunks)
        catalog.add_grounding_chunks(risk_grounding.chunks)
        catalyst_summaries: list[str] = [catalyst_grounding.summary_text]

        bg_log_tasks.append(
            asyncio.create_task(
                agent_client.record_grounding_log(
                    agent_name="catalyst_grounding",
                    analysis_id=analysis_id,
                    ticker=ticker,
                    grounding=catalyst_grounding,
                )
            )
        )
        bg_log_tasks.append(
            asyncio.create_task(
                agent_client.record_grounding_log(
                    agent_name="auditor_grounding",
                    analysis_id=analysis_id,
                    ticker=ticker,
                    grounding=risk_grounding,
                )
            )
        )

        # Phase B (병렬 Pass 2): Catalyst Flash 구조화 + Auditor Pro 리스크 감사 동시 실행
        yield {
            "event": "progress",
            "data": {
                "step": "auditor_review",
                "message": f"{ticker} 수집 근거({len(catalog)}건) 기반 재료 분류(Flash) 및 리스크 감사(Pro) 병렬 진행 중...",
            },
        }
        t_p2 = time.perf_counter()
        catalyst_call, audit_call = await asyncio.gather(
            run_catalyst_pass2_structure(
                agent_client=agent_client,
                settings=cfg,
                analysis_id=analysis_id,
                ticker=ticker,
                quant_snapshot=chart.quant_snapshot,
                catalog=catalog,
                grounding_summaries=catalyst_summaries,
                chart_start_date=active_start,
                chart_end_date=active_end,
                inflection_dates=active_inflections,
                excluded_events=excluded_events,
                is_subwindow_focus=is_subwindow_focus,
            ),
            run_auditor_pass2_structure(
                agent_client=agent_client,
                settings=cfg,
                analysis_id=analysis_id,
                ticker=ticker,
                quant_snapshot=chart.quant_snapshot,
                catalog=catalog,
                risk_grounding_summary=risk_grounding.summary_text,
                catalyst_output=None,
                catalyst_grounding_summary=catalyst_grounding.summary_text,
                is_reinvestigation_audit=False,
                excluded_events=excluded_events,
                is_subwindow_focus=is_subwindow_focus,
                chart_start_date=active_start,
                chart_end_date=active_end,
            ),
        )
        stage_timings_ms["pass2_parallel_ms"] = int((time.perf_counter() - t_p2) * 1000)
        stage_timings_ms["catalyst_pass2_ms"] = catalyst_call.latency_ms
        stage_timings_ms["auditor_pass2_ms"] = audit_call.latency_ms

        catalyst_output = catalyst_call.parsed
        audit_output = audit_call.parsed

        verification = verify_and_inject_evidence_urls(
            catalyst_output=catalyst_output,
            audit_output=audit_output,
            evidence_map=catalog.as_map(),
        )
        rejected_ids_all.extend(verification.rejected_catalyst_ids)
        rejected_ids_all.extend(verification.rejected_risk_ids)

        # Step 4: Orchestrator Gate (최대 1회 동적 재조사 루프)
        reinvestigated = False
        reinvestigation_count = 0
        base_has_official = bool(
            base_result and any(c.event_type == "OFFICIAL" for c in base_result.catalysts)
        )
        needs_reinvest = (
            verification.core_catalyst_url_failed
            if (effective_mode == "append" and (base_has_official or is_subwindow_focus))
            else _should_trigger_reinvestigation(audit_output, verification)
        )
        if reinvestigation_count < MAX_REINVESTIGATIONS and needs_reinvest:
            reinvestigated = True
            reinvestigation_count += 1
            followup_question = (
                audit_output.reinvestigation_question.strip()
                if audit_output.reinvestigation_question
                and audit_output.reinvestigation_question.strip()
                else _build_default_reinvestigation_question(ticker, active_peak)
            )
            yield {
                "event": "progress",
                "data": {
                    "step": "reinvestigation",
                    "message": f"{ticker} 공식 근거 보강을 위한 추가 재조사(1/1회) 진행 중...",
                },
            }

            t_re = time.perf_counter()
            re_grounding = await run_catalyst_pass1_grounding(
                ticker=ticker,
                peak_date=active_peak,
                settings=cfg,
                chart_start_date=active_start,
                chart_end_date=active_end,
                inflection_dates=active_inflections,
                reinvestigation_question=followup_question,
                excluded_events=excluded_events,
                is_subwindow_focus=is_subwindow_focus,
            )
            bg_log_tasks.append(
                asyncio.create_task(
                    agent_client.record_grounding_log(
                        agent_name="catalyst_reinvestigation_grounding",
                        analysis_id=analysis_id,
                        ticker=ticker,
                        grounding=re_grounding,
                    )
                )
            )
            catalog.add_grounding_chunks(re_grounding.chunks)
            catalyst_summaries.append(re_grounding.summary_text)

            re_catalyst_call = await run_catalyst_pass2_structure(
                agent_client=agent_client,
                settings=cfg,
                analysis_id=analysis_id,
                ticker=ticker,
                quant_snapshot=chart.quant_snapshot,
                catalog=catalog,
                grounding_summaries=catalyst_summaries,
                chart_start_date=active_start,
                chart_end_date=active_end,
                inflection_dates=active_inflections,
                reinvestigation_question=followup_question,
                excluded_events=excluded_events,
                is_subwindow_focus=is_subwindow_focus,
            )
            catalyst_output = re_catalyst_call.parsed

            re_audit_call = await run_auditor_pass2_structure(
                agent_client=agent_client,
                settings=cfg,
                analysis_id=analysis_id,
                ticker=ticker,
                quant_snapshot=chart.quant_snapshot,
                catalog=catalog,
                risk_grounding_summary=risk_grounding.summary_text,
                catalyst_output=catalyst_output,
                catalyst_grounding_summary=None,
                is_reinvestigation_audit=True,
                excluded_events=excluded_events,
                is_subwindow_focus=is_subwindow_focus,
                chart_start_date=active_start,
                chart_end_date=active_end,
            )
            audit_output = re_audit_call.parsed
            stage_timings_ms["reinvestigation_ms"] = int((time.perf_counter() - t_re) * 1000)

            verification = verify_and_inject_evidence_urls(
                catalyst_output=catalyst_output,
                audit_output=audit_output,
                evidence_map=catalog.as_map(),
            )
            rejected_ids_all.extend(verification.rejected_catalyst_ids)
            rejected_ids_all.extend(verification.rejected_risk_ids)

        # Step 5: ET 비거래일 날짜 보정 + 누적 병합·중복 마커 정리 + BigQuery Append-Only 적재
        yield {
            "event": "progress",
            "data": {
                "step": "finalize",
                "message": (
                    f"{ticker} 기존 이력과 병합·중복 제거 및 최종 리포트 저장 중..."
                    if effective_mode == "append" and base_result is not None
                    else f"{ticker} 비거래일 날짜 보정, 중복 마커 정리 및 최종 리포트 생성 중..."
                ),
            },
        }
        evidence_map = catalog.as_map()
        raw_events = _build_raw_events_from_verified(verification, evidence_map)
        snapped = snap_events_to_trading_days(raw_events, chart.ohlcv)
        deduped_chart_events = _deduplicate_chart_events(snapped.chart_events)
        deduped_unmapped = _deduplicate_unmapped_evidences(snapped.unmapped_evidences)

        analyzed_at_iso = datetime.now(timezone.utc).isoformat()
        final_risk_level = _resolve_final_risk_level(
            audit_output.risk_level,
            has_official=verification.has_verified_official_catalyst,
        )

        if effective_mode == "append" and base_result is not None:
            result = _merge_analysis_results(
                base=base_result,
                incoming_catalysts=verification.verified_catalysts,
                incoming_risks=verification.verified_risks,
                incoming_chart_events=deduped_chart_events,
                incoming_unmapped=deduped_unmapped,
                incoming_audit_lines=audit_output.summary_lines,
                incoming_catalyst_lines=catalyst_output.summary_lines,
                incoming_risk_level=final_risk_level,
                incoming_reinvestigated=reinvestigated,
                analyzed_at_iso=analyzed_at_iso,
            )
        else:
            final_summary_lines = _merge_summary_lines(
                audit_lines=audit_output.summary_lines,
                catalyst_lines=catalyst_output.summary_lines,
                has_official=verification.has_verified_official_catalyst,
            )
            result = AnalysisResult(
                ticker=ticker,
                risk_level=final_risk_level,
                summary_lines=final_summary_lines,
                catalysts=verification.verified_catalysts,
                risks=verification.verified_risks,
                chart_events=deduped_chart_events,
                unmapped_evidences=deduped_unmapped,
                reinvestigated=reinvestigated,
                cached=False,
                analyzed_at=analyzed_at_iso,
            )

        # BigQuery 적재 실패 시 로그만 남기고 최종 리포트 정상 반환 (백그라운드 grounding 로그 함께 회수)
        t_bq = time.perf_counter()
        insert_task = asyncio.to_thread(
            repo.insert_stock_audit,
            analysis_id=analysis_id,
            ticker=ticker,
            peak_date=peak_date,
            risk_level=result.risk_level,
            reinvestigated=result.reinvestigated,
            report_json=result.model_dump_json(),
            created_at=analyzed_at_iso,
        )
        if bg_log_tasks:
            bq_results = await asyncio.gather(insert_task, *bg_log_tasks, return_exceptions=True)
            bq_saved = bool(bq_results[0]) if not isinstance(bq_results[0], BaseException) else False
        else:
            bq_saved = await insert_task
        stage_timings_ms["bq_insert_ms"] = int((time.perf_counter() - t_bq) * 1000)

        if meta_out is not None:
            meta_out["analysis_id"] = analysis_id
            meta_out["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
            meta_out["evidence_map"] = evidence_map
            meta_out["rejected_evidence_ids"] = rejected_ids_all
            meta_out["bq_saved"] = bq_saved
            meta_out["cached"] = False
            meta_out["stage_timings_ms"] = stage_timings_ms
            meta_out["ticker_news_count"] = ticker_news_count
            meta_out["chart_start_date"] = chart_start_date
            meta_out["chart_end_date"] = chart_end_date
            meta_out["inflection_dates"] = inflection_dates

        yield {
            "event": "result",
            "data": result.model_dump(),
        }

    except InvalidTickerError as exc:
        logger.warning(format_log_error("orchestrator", exc, f"ticker={raw_ticker} {exc.message}"))
        yield {
            "event": "error",
            "data": exc.to_error_payload(),
        }
    except VettixError as exc:
        logger.error(format_log_error("orchestrator", exc, f"ticker={raw_ticker} {exc.message}"))
        yield {
            "event": "error",
            "data": exc.to_error_payload(),
        }
    except Exception as exc:
        logger.exception(
            format_log_error(
                "orchestrator",
                exc,
                f"ticker={raw_ticker} 예기치 못한 파이프라인 오류: {exc}",
            )
        )
        yield {
            "event": "error",
            "data": {
                "code": "STREAM_ERROR",
                "message": f"분석 파이프라인 실행 중 오류가 발생했습니다: {type(exc).__name__}: {exc}",
            },
        }


async def run_analysis(
    raw_ticker: str,
    *,
    mode: AnalysisMode = "default",
    start_date: str | None = None,
    end_date: str | None = None,
    settings: Settings | None = None,
    repository: BigQueryRepository | None = None,
    verbose: bool = False,
) -> AnalysisRunSummary:
    """analyze_ticker_stream을 소비하여 최종 AnalysisRunSummary를 반환한다(CLI·테스트용)."""
    meta: dict[str, Any] = {}
    final_result: AnalysisResult | None = None
    stream_error: dict[str, Any] | None = None

    async for event_obj in analyze_ticker_stream(
        raw_ticker,
        mode=mode,
        start_date=start_date,
        end_date=end_date,
        settings=settings,
        repository=repository,
        meta_out=meta,
    ):
        ev_type = event_obj["event"]
        ev_data = event_obj["data"]
        if ev_type == "progress" and verbose:
            print(f"[progress:{ev_data.get('step')}] {ev_data.get('message')}")
        elif ev_type == "result":
            final_result = AnalysisResult.model_validate(ev_data)
        elif ev_type == "error":
            stream_error = ev_data

    if stream_error is not None:
        raise VettixError(
            str(stream_error.get("message", "Unknown stream error")),
            code=str(stream_error.get("code", "STREAM_ERROR")),
        )
    if final_result is None:
        raise VettixError("스트림이 result 이벤트 없이 종료되었습니다.", code="STREAM_ERROR")

    return AnalysisRunSummary(
        analysis_id=str(meta.get("analysis_id", "")),
        result=final_result,
        elapsed_ms=int(meta.get("elapsed_ms", 0)),
        evidence_map=meta.get("evidence_map", {}),
        rejected_evidence_ids=meta.get("rejected_evidence_ids", []),
        bq_saved=bool(meta.get("bq_saved", False)),
        stage_timings_ms=dict(meta.get("stage_timings_ms", {})),
        ticker_news_count=int(meta.get("ticker_news_count", 0)),
        chart_start_date=meta.get("chart_start_date"),
        chart_end_date=meta.get("chart_end_date"),
        inflection_dates=list(meta.get("inflection_dates", [])),
    )


def _cli_main(argv: list[str]) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    ticker = argv[1] if len(argv) > 1 else "NVDA"
    print(f"=== Vettix Orchestrator Standalone CLI ({ticker}) ===")

    try:
        summary = asyncio.run(run_analysis(ticker, verbose=True))
    except VettixError as exc:
        print(f"\n[ERROR] {exc.code}: {exc.message}")
        return 1
    except Exception as exc:
        print(f"\n[ERROR] {type(exc).__name__}: {exc}")
        return 1

    res = summary.result
    print("\n=== 실행 요약 ===")
    print(f"  analysis_id           : {summary.analysis_id}")
    print(f"  ticker                : {res.ticker}")
    print(f"  chart_window          : {summary.chart_start_date} ~ {summary.chart_end_date}")
    print(f"  inflection_dates      : {summary.inflection_dates}")
    print(f"  ticker_news_count     : {summary.ticker_news_count}")
    print(f"  elapsed_ms            : {summary.elapsed_ms} ms ({summary.elapsed_ms / 1000:.2f}s)")
    print(f"  stage_timings_ms      : {json.dumps(summary.stage_timings_ms, ensure_ascii=False)}")
    print(f"  risk_level            : {res.risk_level}")
    print(f"  reinvestigated        : {res.reinvestigated}")
    print(f"  bq_saved              : {summary.bq_saved}")
    print(f"  evidence_map count    : {len(summary.evidence_map)}")
    print(f"  rejected_evidence_ids : {summary.rejected_evidence_ids}")
    print(f"  catalysts count       : {len(res.catalysts)}")
    print(f"  risks count           : {len(res.risks)}")
    print(f"  chart_events count    : {len(res.chart_events)}")
    print(f"  unmapped_evidences    : {len(res.unmapped_evidences)}")

    print("\n=== 최종 AnalysisResult JSON ===")
    print(json.dumps(res.model_dump(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main(sys.argv))
