"""Step 3 Risk & Fact Auditor (2-Pass + Python evidence_id 교차 검증 및 URL 주입).

- Pass 1: services/grounding.py(GEMINI_FLASH_MODEL)로 유상증자·S-3·전환사채·병합·소송 등 악재 전용 검색.
- Pass 2: 검색 도구 없이 GEMINI_PRO_MODEL로 재무 스냅샷 대조 및 AuditLLMOutput Structured Output 생성.
- Python 검증: verify_and_inject_evidence_urls()가 Catalyst/Auditor 모든 evidence_id를 evidence_map과
  대조해 미존재 ID를 폐기하고 실존 URL만 evidence_map[eid].url에서 직접 주입한다.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from backend.app.agents.base import (
    EvidenceCatalog,
    EvidenceEntry,
    GeminiAgentClient,
    StructuredCallResult,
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

AUDITOR_SYSTEM_INSTRUCTION = """당신은 미국 주식(NYSE/NASDAQ)의 재료 진위 여부와 재무·오버행 리스크를 감사하는 보수적 리스크 감사관(Risk & Fact Auditor)입니다.
반드시 아래 규칙을 엄격히 준수하세요:
1. 매수/매도 권유, 목표주가 제시, 확정적 수익 보장 등 투자 자문 표현을 절대 사용하지 마세요. 오직 재료 확인 여부와 리스크 등급(LOW, MODERATE, HIGH_RISK, SPECULATIVE)만 판단하세요.
2. 입력 [정량 스냅샷]에서 '데이터 확인 불가'로 표시된 필드는 절대 0으로 해석하거나 임의의 숫자를 지어내지 마세요.
3. 유상증자(offering/ATM), S-3 선반등록, 전환사채(convertible notes), 워런트(warrants), 주식병합(reverse split), SEC 조사/소송, 현금 대비 과도한 부채, 지속 적자 등 오버행 및 펀더멘털 리스크를 중점 점검하세요.
4. 외부 뉴스·공시 근거가 있는 리스크 항목은 반드시 [수집된 근거 목록]의 실존 evidence_id(G-* 또는 N-*)만 기입하세요. 정량 스냅샷 자체의 재무 구조 리스크(예: 부채/순이익 지표 분석)로 외부 기사가 없는 경우에만 evidence_id를 null로 두세요.
5. 공식 재료(OFFICIAL)가 없거나 근거가 빈약하여 추가 공시·IR 확인이 필요하면 needs_reinvestigation=true로 설정하고, 구체적인 영어/한국어 후속 검증 질문(reinvestigation_question)을 작성하세요.
6. original_date는 미국 동부시간(ET) 기준 'YYYY-MM-DD' 형식만 기입하고 불명확하면 null로 두세요.
7. 모든 설명은 한국어로 간결하고 객관적으로 작성하세요."""


class RiskLLMEvidence(BaseModel):
    """Pass 2 Auditor LLM 출력 개별 리스크 항목 (URL 대신 evidence_id 또는 null 반환)."""

    category: str = Field(
        ...,
        description="리스크 유형 (예: OVERHANG_DILUTION, FINANCIAL_RISK, LEGAL_REGULATORY, CONTRADICTION, SPECULATIVE_FLOW)",
    )
    severity: Literal["LOW", "MODERATE", "HIGH"]
    original_date: str | None = Field(
        default=None,
        description="미국 동부시간(ET) 기준 YYYY-MM-DD 또는 확인 불가 시 null",
    )
    label: str = Field(..., description="차트 마커 및 리스크 카드용 간결한 한국어 라벨")
    summary: str = Field(..., description="팩트 기반 리스크 설명 (투자 자문 금지)")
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
        description="감사 핵심 요약 2~4줄 (한국어, 투자 자문 금지)",
    )
    risks: list[RiskLLMEvidence] = Field(
        default_factory=list,
        description="식별된 재무·오버행·모순 리스크 목록 (최대 6건)",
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


def build_risk_grounding_query(ticker: str, peak_date: str | None) -> str:
    """Pass 1 악재·오버행 전용 Google Search Grounding 질의를 생성한다."""
    date_hint = f" around {peak_date} or recent months" if peak_date else " in recent months"
    return (
        f"Search for negative risks, overhang, dilution, S-3 shelf registration, ATM equity offering, "
        f"convertible notes, warrants, reverse stock split, SEC investigation, shareholder lawsuit, "
        f"export restrictions, or earnings miss for US stock ticker {ticker}{date_hint}. "
        f"Include exact dates in US Eastern Time if confirmed."
    )


async def run_auditor_pass1_grounding(
    *,
    ticker: str,
    peak_date: str | None,
    settings: Settings,
) -> GroundingResult:
    """Pass 1: GEMINI_FLASH_MODEL로 악재·오버행 전용 Grounding을 비동기 격리 실행한다."""
    query = build_risk_grounding_query(ticker=ticker, peak_date=peak_date)
    return await asyncio.to_thread(
        search_with_grounding,
        query,
        model=settings.gemini_flash_model,
        settings=settings,
    )


async def run_auditor_pass2_structure(
    *,
    agent_client: GeminiAgentClient,
    settings: Settings,
    analysis_id: str,
    ticker: str,
    quant_snapshot: QuantSnapshot,
    catalyst_output: CatalystLLMOutput,
    catalog: EvidenceCatalog,
    risk_grounding_summary: str,
    is_reinvestigation_audit: bool = False,
) -> StructuredCallResult[AuditLLMOutput]:
    """Pass 2: GEMINI_PRO_MODEL로 재무 스냅샷·Catalyst·악재 검색 결과를 대조 감사한다."""
    quant_json = json.dumps(quant_snapshot.to_prompt_dict(), ensure_ascii=False, indent=2)
    catalyst_json = catalyst_output.model_dump_json(indent=2)
    reinvest_note = (
        "\n[참고] 이번 감사는 최대 1회 재조사 이후 최종 감사입니다. 추가 재조사를 지시하지 말고 "
        "needs_reinvestigation=false로 최종 결론을 확정하세요.\n"
        if is_reinvestigation_audit
        else ""
    )

    prompt = (
        f"[감사 대상 티커]\n{ticker}\n\n"
        f"[정량 스냅샷 (결측치는 '데이터 확인 불가')]\n{quant_json}\n\n"
        f"[Catalyst Investigator 1차/재조사 출력]\n{catalyst_json}\n\n"
        f"[악재·오버행 전용 Pass 1 검색 요약]\n{risk_grounding_summary or '(검색 요약 없음)'}\n\n"
        f"[수집된 근거 목록 — 외부 근거 리스크는 아래 evidence_id(G-* / N-*)만 인용 가능]\n"
        f"{catalog.format_for_prompt()}\n"
        f"{reinvest_note}\n"
        "위 사실과 정량 지표만 근거로 AuditLLMOutput JSON을 생성하세요."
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
        resolved_url: str | None = None
        resolved_date = risk.original_date

        if risk.evidence_id is not None and risk.evidence_id.strip():
            eid = risk.evidence_id.strip().upper()
            entry = normalized_map.get(eid)
            if entry is None or not entry.url.startswith(("http://", "https://")):
                rejected_risk_ids.append(eid)
                logger.warning(
                    format_log_error(
                        "auditor",
                        "InvalidEvidenceId",
                        f"Risk 미존재 evidence_id 폐기: eid={eid!r}, label={risk.label!r}",
                    )
                )
                continue
            resolved_url = entry.url
            if not resolved_date:
                resolved_date = entry.published_at_et

        dedup_key = (risk.category.strip(), risk.label.strip(), resolved_url)
        if dedup_key in seen_risk_keys:
            continue
        seen_risk_keys.add(dedup_key)

        verified_risks.append(
            RiskItem(
                category=risk.category.strip(),
                severity=risk.severity,
                original_date=resolved_date,
                label=risk.label.strip(),
                summary=risk.summary.strip(),
                url=resolved_url,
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
