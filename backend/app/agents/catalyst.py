"""Step 2 Catalyst Investigator (2-Pass: Flash Grounding -> Flash Structured Output).

- Pass 1: services/grounding.py(GEMINI_FLASH_MODEL)로 호재·재료 검색 결과와 grounding_chunks 수집.
- Pass 2: 검색 도구 없이 EvidenceCatalog(G-*, N-*) + 정량 스냅샷만 입력받아
          evidence_id 기반 CatalystLLMOutput Structured Output 생성.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence

from pydantic import BaseModel, Field

from backend.app.agents.base import (
    EvidenceCatalog,
    GeminiAgentClient,
    StructuredCallResult,
)
from backend.app.config import Settings
from backend.app.schemas import CatalystCategory, GroundingResult, QuantSnapshot
from backend.app.services.grounding import search_with_grounding

CATALYST_SYSTEM_INSTRUCTION = """당신은 미국 주식(NYSE/NASDAQ) 급등·이상 거래량 종목의 상승 재료(Catalyst)를 팩트체크하는 조사 에이전트입니다.
반드시 아래 규칙을 엄격히 준수하세요:
1. 매수/매도 권유, 목표주가 제시, 수익 보장 등 투자 자문으로 오인될 수 있는 표현을 절대 작성하지 마세요.
2. 입력으로 주어진 [수집된 근거 목록]의 evidence_id(예: G-1, N-1)만 인용하세요. 목록에 없는 ID나 임의의 URL을 절대 만들어내지 마세요.
3. 각 재료의 event_type은 반드시 아래 3종 중 하나로 정확히 분류하세요:
   - OFFICIAL: 기업 공식 공시(SEC 8-K/10-Q/10-K), 공식 실적 발표, 공식 IR/보도자료, FDA 승인, 공식 대형 계약
   - ANALYST_MEDIA: 증권사 애널리스트 리포트/목표가 상향 보도, 주요 금융 언론사 기사
   - RUMOR_THEME: 공식 확인 없는 테마 편입, 동반 상승(sympathy play), 커뮤니티/SNS 루머
4. original_date는 미국 동부시간(ET) 기준 'YYYY-MM-DD' 형식으로 정확히 확인된 경우만 기입하고, 날짜가 불명확하면 반드시 null로 두세요(날짜를 추측하지 마세요).
5. 정량 지표 중 '데이터 확인 불가'로 표시된 항목을 임의의 수치나 0으로 추정하지 마세요.
6. 한국어로 간결하고 객관적인 사실만 작성하세요."""


class CatalystLLMEvidence(BaseModel):
    """Pass 2 Catalyst LLM 출력 개별 재료 항목 (URL 대신 evidence_id만 반환)."""

    event_type: CatalystCategory
    original_date: str | None = Field(
        default=None,
        description="미국 동부시간(ET) 기준 YYYY-MM-DD 또는 확인 불가 시 null",
    )
    label: str = Field(..., description="차트 마커 및 카드에 표시할 간결한 한국어 요약 라벨")
    summary: str = Field(..., description="근거에 기반한 객관적 사실 요약")
    evidence_id: str = Field(..., description="입력 근거 목록에 실존하는 G-* 또는 N-* ID")


class CatalystLLMOutput(BaseModel):
    """Pass 2 Catalyst Investigator Structured Output 내부 스키마."""

    ticker: str
    summary_lines: list[str] = Field(
        default_factory=list,
        description="핵심 재료 요약 2~4줄 (한국어, 투자 자문 금지)",
    )
    catalysts: list[CatalystLLMEvidence] = Field(
        default_factory=list,
        description="분류된 재료 목록 (최대 6건)",
    )


def build_catalyst_grounding_query(
    ticker: str,
    peak_date: str | None,
    reinvestigation_question: str | None = None,
) -> str:
    """Pass 1 Google Search Grounding용 재료 탐색 질의를 생성한다."""
    if reinvestigation_question:
        return (
            f"For US stock ticker {ticker} (NYSE/NASDAQ), investigate the following specific "
            f"follow-up question using official press releases, SEC filings (8-K, 10-Q, 10-K), "
            f"earnings announcements, and reputable financial news with exact publication dates (ET): "
            f"{reinvestigation_question}"
        )

    peak_clause = f" especially around {peak_date} and the most recent 60 trading days" if peak_date else ""
    return (
        f"Find the most important recent price catalysts for US stock ticker {ticker}{peak_clause}. "
        f"Prioritize official company press releases, SEC filings (8-K, 10-Q, 10-K), quarterly earnings "
        f"releases, product/contract/FDA announcements, and major analyst or financial media reports. "
        f"Include exact announcement dates in US Eastern Time."
    )


async def run_catalyst_pass1_grounding(
    *,
    ticker: str,
    peak_date: str | None,
    settings: Settings,
    reinvestigation_question: str | None = None,
) -> GroundingResult:
    """Pass 1: GEMINI_FLASH_MODEL로 Google Search Grounding을 비동기 격리 실행한다."""
    query = build_catalyst_grounding_query(
        ticker=ticker,
        peak_date=peak_date,
        reinvestigation_question=reinvestigation_question,
    )
    return await asyncio.to_thread(
        search_with_grounding,
        query,
        model=settings.gemini_flash_model,
        settings=settings,
    )


async def run_catalyst_pass2_structure(
    *,
    agent_client: GeminiAgentClient,
    settings: Settings,
    analysis_id: str,
    ticker: str,
    quant_snapshot: QuantSnapshot,
    catalog: EvidenceCatalog,
    grounding_summaries: Sequence[str],
    reinvestigation_question: str | None = None,
) -> StructuredCallResult[CatalystLLMOutput]:
    """Pass 2: 수집된 근거 목록(evidence_id)과 검색 요약을 기반으로 Structured Output을 생성한다."""
    quant_json = json.dumps(quant_snapshot.to_prompt_dict(), ensure_ascii=False, indent=2)
    summaries_text = "\n\n---\n\n".join(s for s in grounding_summaries if s.strip()) or "(검색 요약 없음)"
    reinvestigation_block = (
        f"\n[재조사 지시 질문]\n{reinvestigation_question}\n"
        if reinvestigation_question
        else ""
    )

    prompt = (
        f"[분석 대상 티커]\n{ticker}\n\n"
        f"[정량 스냅샷 (결측 항목은 '데이터 확인 불가')]\n{quant_json}\n"
        f"{reinvestigation_block}\n"
        f"[Pass 1 웹 검색 요약]\n{summaries_text}\n\n"
        f"[수집된 근거 목록 — 아래 evidence_id(G-* / N-*)만 인용 가능]\n"
        f"{catalog.format_for_prompt()}\n\n"
        "위 근거 목록과 검색 요약만을 바탕으로 CatalystLLMOutput JSON을 생성하세요. "
        "근거 목록이 비어 있거나 확인된 재료가 없으면 catalysts를 빈 배열로 반환하세요."
    )

    agent_name = "catalyst_reinvestigation" if reinvestigation_question else "catalyst_investigator"
    return await agent_client.invoke_structured_output(
        agent_name=agent_name,
        model=settings.gemini_flash_model,
        prompt=prompt,
        response_schema=CatalystLLMOutput,
        analysis_id=analysis_id,
        ticker=ticker,
        system_instruction=CATALYST_SYSTEM_INSTRUCTION,
        max_retries=1,
    )
