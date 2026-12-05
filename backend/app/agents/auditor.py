"""Step 3 Risk & Fact Auditor (2-Pass + Python evidence_id 교차 검증 및 URL 주입).

- Pass 1: services/grounding.py(GEMINI_FLASH_MODEL)로 유상증자·S-3·전환사채·병합·소송 등 악재 전용 검색.
- Pass 2: 검색 도구 없이 GEMINI_PRO_MODEL로 재무 스냅샷 대조 및 AuditLLMOutput Structured Output 생성.
  (ThinkingConfig 축소 + 컨텍스트 축약으로 지연 최적화, 모델 비호환 시 기본 설정 폴백)
- Python 검증: verify_and_inject_evidence_urls()가 Catalyst/Auditor 모든 evidence_id를 evidence_map과
  대조해 미존재 ID를 폐기하고 실존 URL만 evidence_map[eid].url에서 직접 주입한다.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from backend.app.agents.base import (
    EvidenceCatalog,
    EvidenceEntry,
    GeminiAgentClient,
    StructuredCallResult,
    run_with_rate_limit_backoff,
    truncate_text,
)
from backend.app.agents.catalyst import CatalystLLMOutput
from backend.app.config import Settings
from backend.app.exceptions import format_log_error
from backend.app.schemas import (
    CatalystEvidenceItem,
    GroundingResult,
    QuantSnapshot,
    RiskItem,
    RiskLevel,
)
from backend.app.services.grounding import search_with_grounding

logger = logging.getLogger(__name__)

AUDITOR_THINKING_LEVEL = "LOW"

AUDITOR_SYSTEM_INSTRUCTION = """당신은 미국 주식(NYSE/NASDAQ)의 재료 진위 여부와 재무·오버행 리스크를 감사하는 보수적 리스크 감사관(Risk & Fact Auditor)입니다.
반드시 아래 규칙을 엄격히 준수하세요:
1. 매수/매도 권유, 목표주가 제시, 확정적 수익 보장 등 투자 자문 표현을 절대 사용하지 마세요. 오직 재료 확인 여부와 리스크 등급(LOW, MODERATE, HIGH_RISK, SPECULATIVE)만 판단하세요.
2. 입력 [정량 스냅샷]에서 '데이터 확인 불가'로 표시된 필드는 절대 0으로 해석하거나 임의의 숫자를 지어내지 마세요.
3. 유상증자(offering/ATM), S-3 선반등록, 전환사채(convertible notes), 워런트(warrants), 주식병합(reverse split), SEC/DOJ 조사·집단소송, CEO·임원 사임, 수출 통제, 현금 대비 과도한 부채, 지속 적자 등 오버행·규제·펀더멘털 리스크를 중점 점검하세요.
4. 외부 뉴스·공시 근거가 있는 리스크 항목(LEGAL_REGULATORY, OVERHANG_DILUTION, CONTRADICTION 등)은 반드시 [수집된 근거 목록]의 실존 evidence_id(G-* 또는 N-*)만 기입하세요. category="FINANCIAL_RISK"이면서 정량 스냅샷 자체의 재무 구조 리스크로 외부 기사가 없는 경우에만 evidence_id를 null로 두세요.
5. 공식 재료(OFFICIAL)가 없거나 근거가 빈약하여 추가 공시·IR 확인이 필요하면 needs_reinvestigation=true로 설정하고, 구체적인 후속 검증 질문(reinvestigation_question)을 작성하세요.
6. 후속 보도일이나 재인용 기사 발행일이 아닌, 해당 사건의 **최초 공시·발표일**(미국 동부시간 ET 기준 'YYYY-MM-DD') 기준으로 original_date를 기입하고 불명확하면 null로 두세요.
7. [100% 한국어 출력 강제] summary_lines, label, summary의 모든 문장은 반드시 자연스러운 한국어로만 작성하세요(영문 문장·영문 헤드라인 복붙 금지). summary_lines는 핵심 2~3줄, risks는 중요도 순 최대 4건으로 간결하게 작성하세요."""


class RiskLLMEvidence(BaseModel):
    """Pass 2 Auditor LLM 출력 개별 리스크 항목 (URL 대신 evidence_id 또는 null 반환)."""

    category: str = Field(
        ...,
        description="리스크 유형 (예: OVERHANG_DILUTION, FINANCIAL_RISK, LEGAL_REGULATORY, CONTRADICTION, SPECULATIVE_FLOW)",
    )
    severity: Literal["LOW", "MODERATE", "HIGH"]
    original_date: str | None = Field(
        default=None,
        description="후속 보도일이 아닌 최초 공시·발표일 기준 미국 동부시간(ET) YYYY-MM-DD 또는 확인 불가 시 null",
    )
    label: str = Field(..., description="차트 마커 및 리스크 카드용 간결한 한국어 라벨 (영문 헤드라인 금지)")
    summary: str = Field(..., description="팩트 기반 리스크 설명 (반드시 한국어, 투자 자문 금지)")
    evidence_id: str | None = Field(
        default=None,
        description="외부 뉴스·공시 근거가 있으면 G-* 또는 N-*, 정량 스냅샷 자체 분석이면 null",
    )


class AuditLLMOutput(BaseModel):
    """Pass 2 Risk & Fact Auditor Structured Output 내부 스키마."""

    ticker: str
    risk_level: RiskLevel
    has_official_catalyst: bool
    needs_reinvestigation: bool
    reinvestigation_question: str | None = None
    summary_lines: list[str] = Field(
        default_factory=list,
        description="감사 핵심 요약 최대 3줄 (반드시 한국어, 투자 자문 금지)",
    )
    risks: list[RiskLLMEvidence] = Field(
        default_factory=list,
        description="식별된 핵심 재무·오버행·규제·모순 리스크 목록 (최대 4건)",
    )


@dataclass(frozen=True)
class EvidenceVerificationSummary:
    """Python evidence_id 교차 검증 및 URL 직접 주입 결과."""

    verified_catalysts: list[CatalystEvidenceItem]
    rejected_catalyst_ids: list[str]
    verified_risks: list[RiskItem]
    rejected_risk_ids: list[str]
    verified_urls: list[str]
    has_verified_official_catalyst: bool
    core_catalyst_url_failed: bool


def build_risk_grounding_query(
    ticker: str,
    peak_date: str | None,
    *,
    chart_start_date: str | None = None,
    chart_end_date: str | None = None,
    inflection_dates: Sequence[str] | None = None,
    excluded_events: Sequence[str] | None = None,
    is_subwindow_focus: bool = False,
) -> str:
    """Pass 1 악재·오버행 전용 Google Search Grounding 질의를 생성한다."""
    range_phrase = (
        f" between {chart_start_date} and {chart_end_date}"
        if chart_start_date and chart_end_date
        else (f" around {peak_date}" if peak_date else "")
    )
    cleaned_inflections = [d.strip() for d in (inflection_dates or []) if d and d.strip()]
    if cleaned_inflections:
        inflection_csv = ", ".join(cleaned_inflections)
        peak_extra = (
            f" (and peak close date {peak_date})"
            if peak_date and peak_date not in cleaned_inflections
            else ""
        )
        priority_sentence = (
            f" Prioritize risk events around key price/volume inflection dates "
            f"({inflection_csv}){peak_extra}."
        )
    elif peak_date:
        priority_sentence = f" Pay special attention to risk events around {peak_date}."
    else:
        priority_sentence = ""

    cleaned_excluded = [e.strip() for e in (excluded_events or []) if e and e.strip()][:15]
    exclusion_clause = (
        " Already identified events (DO NOT repeat these; search for OTHER distinct dates or risk events "
        f"missed previously): {'; '.join(cleaned_excluded)}."
        if cleaned_excluded
        else ""
    )
    subwindow_clause = (
        f" Focus strictly on negative/risk events first announced between {chart_start_date} and {chart_end_date} (ET)."
        if is_subwindow_focus and chart_start_date and chart_end_date
        else ""
    )

    return (
        f"Search for negative risks, overhang, dilution, S-3 shelf registration, ATM equity offering, "
        f"convertible notes, warrants, reverse stock split, SEC investigation, shareholder lawsuit, "
        f"executive resignation, export restrictions, or earnings miss for US stock ticker {ticker}{range_phrase}."
        f"{priority_sentence} "
        f"Include exact original announcement dates in US Eastern Time (YYYY-MM-DD) for each event if confirmed."
        f"{subwindow_clause}{exclusion_clause}"
    )


async def run_auditor_pass1_grounding(
    *,
    ticker: str,
    peak_date: str | None,
    settings: Settings,
    chart_start_date: str | None = None,
    chart_end_date: str | None = None,
    inflection_dates: Sequence[str] | None = None,
    excluded_events: Sequence[str] | None = None,
    is_subwindow_focus: bool = False,
) -> GroundingResult:
    """Pass 1: GEMINI_FLASH_MODEL로 악재·오버행 전용 Grounding을 비동기 격리·429 백오프 실행한다."""
    query = build_risk_grounding_query(
        ticker=ticker,
        peak_date=peak_date,
        chart_start_date=chart_start_date,
        chart_end_date=chart_end_date,
        inflection_dates=inflection_dates,
        excluded_events=excluded_events,
        is_subwindow_focus=is_subwindow_focus,
    )
    return await run_with_rate_limit_backoff(
        search_with_grounding,
        query,
        model=settings.gemini_flash_model,
        settings=settings,
        module="auditor",
        op_name="auditor_grounding",
    )


def _format_compact_catalyst_context(
    catalyst_output: CatalystLLMOutput | None,
    catalyst_grounding_summary: str | None,
) -> str:
    """중복 컨텍스트를 줄여 Auditor Pass 2 입력 토큰을 절감한다."""
    if catalyst_output is not None:
        compact_items = [
            f"- [{c.event_type}] ({c.original_date or '날짜미확인'}) {c.label} [eid={c.evidence_id}]"
            for c in catalyst_output.catalysts[:6]
        ]
        lines_block = "\n".join(f"  * {line}" for line in catalyst_output.summary_lines[:3]) or "  (없음)"
        items_block = "\n".join(compact_items) or "  (확인된 재료 없음)"
        return f"[Catalyst 재조사 요약]\n{lines_block}\n[Catalyst 항목]\n{items_block}"

    trimmed_cat_summary = truncate_text(catalyst_grounding_summary or "", max_chars=2000)
    return f"[재료 탐색 Pass 1 검색 요약]\n{trimmed_cat_summary or '(검색 요약 없음)'}"


async def run_auditor_pass2_structure(
    *,
    agent_client: GeminiAgentClient,
    settings: Settings,
    analysis_id: str,
    ticker: str,
    quant_snapshot: QuantSnapshot,
    catalog: EvidenceCatalog,
    risk_grounding_summary: str,
    catalyst_output: CatalystLLMOutput | None = None,
    catalyst_grounding_summary: str | None = None,
    is_reinvestigation_audit: bool = False,
    excluded_events: Sequence[str] | None = None,
    is_subwindow_focus: bool = False,
    chart_start_date: str | None = None,
    chart_end_date: str | None = None,
) -> StructuredCallResult[AuditLLMOutput]:
    """Pass 2: GEMINI_PRO_MODEL로 재무 스냅샷·재료/악재 검색 결과를 대조 감사한다.

    초기 병렬 실행 시에는 catalyst_output=None + catalyst_grounding_summary를 사용해
    Catalyst Pass 2와 병렬 실행되며, 재조사 최종 감사 시에는 catalyst_output 요약을 반영한다.
    """
    quant_json = json.dumps(quant_snapshot.to_prompt_dict(), ensure_ascii=False)
    catalyst_block = _format_compact_catalyst_context(
        catalyst_output=catalyst_output,
        catalyst_grounding_summary=catalyst_grounding_summary,
    )
    trimmed_risk_summary = truncate_text(risk_grounding_summary, max_chars=2200) or "(검색 요약 없음)"
    reinvest_note = (
        "\n[참고] 이번 감사는 최대 1회 재조사 이후 최종 감사입니다. 추가 재조사를 지시하지 말고 "
        "needs_reinvestigation=false로 최종 결론을 확정하세요.\n"
        if is_reinvestigation_audit
        else ""
    )
    focus_note = (
        f"\n[세부 집중 탐색 구간(ET)]\n{chart_start_date} ~ {chart_end_date} 구간의 추가 리스크·모순을 우선 감사하세요.\n"
        if is_subwindow_focus and chart_start_date and chart_end_date
        else ""
    )
    cleaned_excluded = [e.strip() for e in (excluded_events or []) if e and e.strip()][:15]
    exclusion_block = (
        "\n[이미 확보된 기존 이벤트 제외 목록 (Negative Context — 동일 사건 중복 추출 금지)]\n"
        + "\n".join(f"- {item}" for item in cleaned_excluded)
        + "\n위 기존 사건과 겹치는 리스크는 반복 추출하지 말고, 누락된 다른 날짜·공시·악재만 우선 추출하세요.\n"
        if cleaned_excluded
        else ""
    )

    prompt = (
        f"[감사 대상 티커]\n{ticker}\n\n"
        f"[정량 스냅샷 (결측치는 '데이터 확인 불가')]\n{quant_json}\n"
        f"{focus_note}"
        f"{exclusion_block}\n"
        f"{catalyst_block}\n\n"
        f"[악재·오버행 전용 Pass 1 검색 요약]\n{trimmed_risk_summary}\n\n"
        f"[수집된 근거 목록 — 외부 근거 리스크는 아래 evidence_id(G-* / N-*)만 인용 가능]\n"
        f"{catalog.format_for_prompt(max_items=25)}\n"
        f"{reinvest_note}\n"
        "위 사실과 정량 지표만 근거로 AuditLLMOutput JSON을 생성하세요. "
        "original_date는 후속 보도일이 아닌 최초 공시·발표일(ET, YYYY-MM-DD) 기준으로 기입하세요. "
        "summary_lines(최대 3줄), label, summary는 반드시 한국어로만 간결하게 작성하고 risks는 핵심 최대 4건으로 제한하세요."
    )

    agent_name = "risk_auditor_final" if is_reinvestigation_audit else "risk_auditor"
    return await agent_client.invoke_structured_output(
        agent_name=agent_name,
        model=settings.gemini_pro_model,
        prompt=prompt,
        response_schema=AuditLLMOutput,
        analysis_id=analysis_id,
        ticker=ticker,
        system_instruction=AUDITOR_SYSTEM_INSTRUCTION,
        max_retries=1,
        thinking_level=AUDITOR_THINKING_LEVEL,
        temperature=0.0,
    )


def verify_and_inject_evidence_urls(
    catalyst_output: CatalystLLMOutput,
    audit_output: AuditLLMOutput,
    evidence_map: Mapping[str, EvidenceEntry],
) -> EvidenceVerificationSummary:
    """Catalyst 및 Auditor의 모든 evidence_id를 Python 코드로 전수 검증하고 실존 URL만 주입한다.

    - evidence_map에 존재하지 않거나 http(s) URL이 아닌 evidence_id 항목은 즉시 폐기한다.
    - 최종 url은 절대 LLM 문자열을 신뢰하지 않고 evidence_map[eid].url에서 직접 매핑한다.
    """
    normalized_map: dict[str, EvidenceEntry] = {
        key.strip().upper(): entry for key, entry in evidence_map.items()
    }

    verified_catalysts: list[CatalystEvidenceItem] = []
    rejected_catalyst_ids: list[str] = []
    official_rejected = False
    seen_catalyst_keys: set[tuple[str, str, str]] = set()

    for item in catalyst_output.catalysts:
        eid = item.evidence_id.strip().upper()
        entry = normalized_map.get(eid)
        if entry is None or not entry.url.startswith(("http://", "https://")):
            rejected_catalyst_ids.append(eid or "<EMPTY>")
            if item.event_type == "OFFICIAL":
                official_rejected = True
            logger.warning(
                format_log_error(
                    "auditor",
                    "InvalidEvidenceId",
                    f"Catalyst 미존재 evidence_id 폐기: eid={eid!r}, label={item.label!r}",
                )
            )
            continue

        dedup_key = (item.event_type, item.label.strip(), entry.url)
        if dedup_key in seen_catalyst_keys:
            continue
        seen_catalyst_keys.add(dedup_key)

        verified_catalysts.append(
            CatalystEvidenceItem(
                event_type=item.event_type,
                original_date=item.original_date or entry.published_at_et,
                label=item.label.strip(),
                summary=item.summary.strip(),
                url=entry.url,
            )
        )

    verified_risks: list[RiskItem] = []
    rejected_risk_ids: list[str] = []
    seen_risk_keys: set[tuple[str, str, str | None]] = set()

    for risk in audit_output.risks:
        normalized_category = risk.category.strip().upper()
        resolved_url: str | None = None
        resolved_date = risk.original_date
        resolved_source_type: Literal["EXTERNAL", "QUANT_SNAPSHOT"] = "EXTERNAL"

        if risk.evidence_id is not None and risk.evidence_id.strip():
            eid = risk.evidence_id.strip().upper()
            entry = normalized_map.get(eid)
            if entry is None or not entry.url.startswith(("http://", "https://")):
                rejected_risk_ids.append(eid)
                logger.warning(
                    format_log_error(
                        "auditor",
                        "InvalidEvidenceId",
                        f"Risk 미존재 evidence_id 폐기: eid={eid!r}, category={normalized_category}, label={risk.label!r}",
                    )
                )
                continue
            resolved_url = entry.url
            resolved_source_type = "EXTERNAL"
            if not resolved_date:
                resolved_date = entry.published_at_et
        else:
            if normalized_category != "FINANCIAL_RISK":
                rejected_risk_ids.append(f"<MISSING_EID:{normalized_category}>")
                logger.warning(
                    format_log_error(
                        "auditor",
                        "MissingRiskEvidenceId",
                        f"외부 사건 리스크에 evidence_id 누락(폐기): category={normalized_category}, label={risk.label!r}",
                    )
                )
                continue
            resolved_url = None
            resolved_date = None
            resolved_source_type = "QUANT_SNAPSHOT"

        dedup_key = (normalized_category, risk.label.strip(), resolved_url)
        if dedup_key in seen_risk_keys:
            continue
        seen_risk_keys.add(dedup_key)

        verified_risks.append(
            RiskItem(
                category=normalized_category,
                severity=risk.severity,
                original_date=resolved_date,
                label=risk.label.strip(),
                summary=risk.summary.strip(),
                url=resolved_url,
                source_type=resolved_source_type,
            )
        )

    verified_urls_set: set[str] = set()
    verified_urls: list[str] = []
    allowed_urls = {entry.url for entry in normalized_map.values()}

    for c in verified_catalysts:
        if c.url in allowed_urls and c.url not in verified_urls_set:
            verified_urls_set.add(c.url)
            verified_urls.append(c.url)
    for r in verified_risks:
        if r.url and r.url in allowed_urls and r.url not in verified_urls_set:
            verified_urls_set.add(r.url)
            verified_urls.append(r.url)

    has_verified_official = any(c.event_type == "OFFICIAL" for c in verified_catalysts)
    core_catalyst_url_failed = official_rejected or (
        bool(rejected_catalyst_ids) and not has_verified_official
    )

    return EvidenceVerificationSummary(
        verified_catalysts=verified_catalysts,
        rejected_catalyst_ids=rejected_catalyst_ids,
        verified_risks=verified_risks,
        rejected_risk_ids=rejected_risk_ids,
        verified_urls=verified_urls,
        has_verified_official_catalyst=has_verified_official,
        core_catalyst_url_failed=core_catalyst_url_failed,
    )
