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
    AnalysisResult,
    ChartEvent,
    EventType,
    RawEventInput,
    RiskLevel,
    UnmappedEvidence,
)
from backend.app.services.yfinance_tool import (
    extract_chart_window_context,
    fetch_chart_data,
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


async def analyze_ticker_stream(
    raw_ticker: str,
    *,
    settings: Settings | None = None,
    repository: BigQueryRepository | None = None,
    meta_out: dict[str, Any] | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """2-Pass 병렬 멀티 에이전트 파이프라인을 실행하며 SSE 이벤트(progress/result/error)를 생성한다.

    전체 제너레이터를 try ... except Exception으로 감싸 InvalidTickerError를 포함한
    모든 예외에서 event: error를 전송한 뒤 안전 종료한다.
    """
    started = time.perf_counter()
    analysis_id = str(uuid.uuid4())
    rejected_ids_all: list[str] = []
    catalog = EvidenceCatalog()
    bq_saved = False
    stage_timings_ms: dict[str, int] = {}
    bg_log_tasks: list[asyncio.Task[None]] = []

    try:
        cfg = settings or get_settings()
        repo = repository if repository is not None else BigQueryRepository(cfg)
        agent_client = GeminiAgentClient(settings=cfg, repository=repo)

        # Step 0 & Step 1: Gatekeeper + yfinance 정량/뉴스 수집
        yield {
            "event": "progress",
            "data": {
                "step": "quant_gatekeeper",
                "message": f"{raw_ticker.strip().upper()} 미국 상장 주식 검증 및 정량 데이터 수집 중...",
            },
        }
        t0 = time.perf_counter()
        chart = await asyncio.to_thread(fetch_chart_data, raw_ticker)
        stage_timings_ms["stage1_yfinance_ms"] = int((time.perf_counter() - t0) * 1000)

        ticker = chart.ticker
        peak_date = chart.quant_snapshot.peak_date
        window_ctx = extract_chart_window_context(chart.ohlcv)
        chart_start_date = window_ctx.chart_start_date
        chart_end_date = window_ctx.chart_end_date
        inflection_dates = window_ctx.inflection_dates
        ticker_news_count = len(chart.ticker_news)

        if chart.ticker_news:
            catalog.add_ticker_news(chart.ticker_news)
        else:
            logger.info(
                "[orchestrator] [Info] [%s ticker_news 0건 — Google Search Grounding 중심으로 분석 진행]",
                ticker,
            )

        # Phase A (병렬 Pass 1): Catalyst 재료 검색 + Auditor 악재·오버행 검색 동시 실행
        yield {
            "event": "progress",
            "data": {
                "step": "catalyst_search",
                "message": f"{ticker} 상승 재료 및 오버행·악재 웹 검색(Pass 1) 병렬 진행 중...",
            },
        }
        t_p1 = time.perf_counter()
        catalyst_grounding, risk_grounding = await asyncio.gather(
            run_catalyst_pass1_grounding(
                ticker=ticker,
                peak_date=peak_date,
                settings=cfg,
                chart_start_date=chart_start_date,
                chart_end_date=chart_end_date,
                inflection_dates=inflection_dates,
            ),
            run_auditor_pass1_grounding(
                ticker=ticker,
                peak_date=peak_date,
                settings=cfg,
                chart_start_date=chart_start_date,
                chart_end_date=chart_end_date,
                inflection_dates=inflection_dates,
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
                chart_start_date=chart_start_date,
                chart_end_date=chart_end_date,
                inflection_dates=inflection_dates,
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
        if (
            reinvestigation_count < MAX_REINVESTIGATIONS
            and _should_trigger_reinvestigation(audit_output, verification)
        ):
            reinvestigated = True
            reinvestigation_count += 1
            followup_question = (
                audit_output.reinvestigation_question.strip()
                if audit_output.reinvestigation_question
                and audit_output.reinvestigation_question.strip()
                else _build_default_reinvestigation_question(ticker, peak_date)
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
                peak_date=peak_date,
                settings=cfg,
                chart_start_date=chart_start_date,
                chart_end_date=chart_end_date,
                inflection_dates=inflection_dates,
                reinvestigation_question=followup_question,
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
                chart_start_date=chart_start_date,
                chart_end_date=chart_end_date,
                inflection_dates=inflection_dates,
                reinvestigation_question=followup_question,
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

        # Step 5: ET 비거래일 날짜 보정 + 중복 마커 병합 + BigQuery Append-Only 적재
        yield {
            "event": "progress",
            "data": {
                "step": "finalize",
                "message": f"{ticker} 비거래일 날짜 보정, 중복 마커 정리 및 최종 리포트 생성 중...",
            },
        }
        evidence_map = catalog.as_map()
        raw_events = _build_raw_events_from_verified(verification, evidence_map)
        snapped = snap_events_to_trading_days(raw_events, chart.ohlcv)
        deduped_chart_events = _deduplicate_chart_events(snapped.chart_events)
        deduped_unmapped = _deduplicate_unmapped_evidences(snapped.unmapped_evidences)

        final_risk_level = _resolve_final_risk_level(
            audit_output.risk_level,
            has_official=verification.has_verified_official_catalyst,
        )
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
