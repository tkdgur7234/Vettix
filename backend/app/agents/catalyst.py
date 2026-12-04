"""Step 2 Catalyst Investigator (2-Pass: Flash Grounding -> Flash Structured Output).

- Pass 1: services/grounding.py(GEMINI_FLASH_MODEL)로 호재·재료 검색 결과와 grounding_chunks 수집.
- Pass 2: 검색 도구 없이 EvidenceCatalog(G-*, N-*) + 정량 스냅샷만 입력받아
          evidence_id 기반 CatalystLLMOutput Structured Output 생성.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from pydantic import BaseModel, Field

from backend.app.agents.base import (
    EvidenceCatalog,
    GeminiAgentClient,
    StructuredCallResult,
    run_with_rate_limit_backoff,
    truncate_text,
)
from backend.app.config import Settings
from backend.app.schemas import CatalystCategory, GroundingResult, QuantSnapshot
from backend.app.services.grounding import search_with_grounding

CATALYST_THINKING_BUDGET = None

CATALYST_SYSTEM_INSTRUCTION = """당신은 미국 주식(NYSE/NASDAQ) 급등·이상 거래량 종목의 상승 재료(Catalyst)만 팩트체크하는 조사 에이전트입니다.
반드시 아래 규칙을 엄격히 준수하세요:
1. 매수/매도 권유, 목표주가 제시, 수익 보장 등 투자 자문으로 오인될 수 있는 표현을 절대 작성하지 마세요.
2. 입력으로 주어진 [수집된 근거 목록]의 evidence_id(예: G-1, N-1)만 인용하세요. 목록에 없는 ID나 임의의 URL을 절대 만들어내지 마세요.
3. 각 재료의 event_type은 반드시 아래 3종 중 하나로 정확히 분류하세요:
   - OFFICIAL: 기업 공식 공시(SEC 8-K/10-Q/10-K), 공식 실적 발표, 공식 IR/보도자료, FDA 승인, 공식 대형 계약·제품 출시
   - ANALYST_MEDIA: 증권사 애널리스트 리포트/목표가 상향 보도, 주요 금융 언론사 기사
   - RUMOR_THEME: 공식 확인 없는 테마 편입, 동반 상승(sympathy play), 커뮤니티/SNS 루머
4. [악재성 공시 제외 — 매우 중요] CEO·임원 사임/해임, 집단 소송(lawsuit), SEC/DOJ 규제 조사, 유상증자·S-3·전환사채·워런트 희석(overhang), 실적 하회·가이던스 하향, 수출 통제 등 악재성 공시나 부정적 기사는 catalysts 배열에 절대 포함하지 마세요. (악재 분석은 별도의 Risk & Fact Auditor가 전담합니다.)
5. [100% 한국어 출력 강제] summary_lines, label, summary의 모든 문장은 반드시 자연스러운 한국어로만 작성하세요. 영문 문장이나 영문 기사 헤드라인을 그대로 복사해 넣지 마세요(기업명·티커·SEC 8-K·FDA 등 불가피한 고유명사/약어만 한국어 문장 내 허용).
6. 후속 보도일이나 재인용 기사 발행일이 아닌, 해당 사건의 **최초 공시·발표일**(미국 동부시간 ET 기준 'YYYY-MM-DD') 기준으로 original_date를 기입하세요. 최초 발표 날짜가 불명확하면 반드시 null로 두세요(날짜를 추측하지 마세요).
7. 정량 지표 중 '데이터 확인 불가'로 표시된 항목을 임의의 수치나 0으로 추정하지 마세요.
8. [차트 기간 내 개별 날짜 분리 추출] 입력된 [차트 분석 기간] 내에서 날짜가 확인되는 OFFICIAL 및 ANALYST_MEDIA 이벤트는 하나의 포괄적 요약으로 2~3건만 뭉치지 말고, 서로 다른 날짜·이슈라면 개별 발생 날짜(original_date)와 출처(evidence_id)별로 분리해 최대 8건까지 추출하세요. summary_lines는 핵심만 2~3줄로 중복 없이 간결하게 작성하세요."""


class CatalystLLMEvidence(BaseModel):
    """Pass 2 Catalyst LLM 출력 개별 재료 항목 (URL 대신 evidence_id만 반환)."""

    event_type: CatalystCategory
    original_date: str | None = Field(
        default=None,
        description="후속 보도일이 아닌 최초 공시·발표일 기준 미국 동부시간(ET) YYYY-MM-DD 또는 확인 불가 시 null",
    )
    label: str = Field(
        ...,
        description="차트 마커 및 카드에 표시할 간결한 한국어 요약 라벨 (영문 헤드라인 금지)",
    )
    summary: str = Field(
        ..., description="근거에 기반한 객관적 사실 요약 (반드시 한국어)"
    )
    evidence_id: str = Field(
        ..., description="입력 근거 목록에 실존하는 G-* 또는 N-* ID"
    )


class CatalystLLMOutput(BaseModel):
    """Pass 2 Catalyst Investigator Structured Output 내부 스키마."""

    ticker: str
    summary_lines: list[str] = Field(
        default_factory=list,
        description="핵심 상승 재료 요약 최대 3줄 (반드시 한국어, 투자 자문 금지)",
    )
    catalysts: list[CatalystLLMEvidence] = Field(
        default_factory=list,
        description="악재성 공시를 제외한 상승 재료 목록 (차트 기간 내 날짜별 분리 추출, 최대 8건)",
    )


def build_catalyst_grounding_query(
    ticker: str,
    peak_date: str | None,
    *,
    chart_start_date: str | None = None,
    chart_end_date: str | None = None,
    inflection_dates: Sequence[str] | None = None,
    reinvestigation_question: str | None = None,
    excluded_events: Sequence[str] | None = None,
    is_subwindow_focus: bool = False,
) -> str:
    """Pass 1 Google Search Grounding용 재료 탐색 질의를 생성한다."""
    range_phrase = (
        f"between {chart_start_date} and {chart_end_date}"
        if chart_start_date and chart_end_date
        else (f"around {peak_date}" if peak_date else "")
    )
    cleaned_excluded = [e.strip() for e in (excluded_events or []) if e and e.strip()][:15]
    exclusion_clause = (
        " Already identified events (DO NOT repeat these; search for OTHER distinct dates, SEC filings, "
        f"press releases, or catalysts missed previously): {'; '.join(cleaned_excluded)}."
        if cleaned_excluded
        else ""
    )
    subwindow_clause = (
        f" Focus strictly on events first announced between {chart_start_date} and {chart_end_date} (ET)."
        if is_subwindow_focus and chart_start_date and chart_end_date
        else ""
    )

    if reinvestigation_question:
        range_part = f" {range_phrase}" if range_phrase else ""
        return (
            f"For US stock ticker {ticker} (NYSE/NASDAQ){range_part}, investigate the following specific "
            f"follow-up question using official press releases, SEC filings (8-K, 10-Q, 10-K), "
            f"earnings announcements, and reputable financial news with exact original announcement dates (ET, YYYY-MM-DD): "
            f"{reinvestigation_question}.{subwindow_clause}{exclusion_clause}"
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
            f"Prioritize events and announcements around key price/volume inflection dates "
            f"({inflection_csv}){peak_extra}. "
        )
    elif peak_date:
        priority_sentence = f"Pay special attention to events around {peak_date}. "
    else:
        priority_sentence = ""

    window_scope = (
        f" occurring within {chart_start_date} to {chart_end_date}"
        if chart_start_date and chart_end_date
        else ""
    )
    range_part = f" {range_phrase}" if range_phrase else ""

    return (
        f"Find the most important positive price catalysts for US stock ticker {ticker}{range_part}. "
        f"{priority_sentence}"
        f"Focus on official company press releases, SEC filings (8-K, 10-Q, 10-K), quarterly earnings "
        f"releases, product/contract/FDA announcements, and major analyst or financial media reports{window_scope}. "
        f"Exclude lawsuits, executive resignations, regulatory probes, and dilution events. "
        f"List each distinct event separately with its exact original announcement date in US Eastern Time (YYYY-MM-DD)."
        f"{subwindow_clause}{exclusion_clause}"
    )


async def run_catalyst_pass1_grounding(
    *,
    ticker: str,
    peak_date: str | None,
    settings: Settings,
    chart_start_date: str | None = None,
    chart_end_date: str | None = None,
    inflection_dates: Sequence[str] | None = None,
    reinvestigation_question: str | None = None,
    excluded_events: Sequence[str] | None = None,
    is_subwindow_focus: bool = False,
) -> GroundingResult:
    """Pass 1: GEMINI_FLASH_MODEL로 Google Search Grounding을 비동기 격리·429 백오프 실행한다."""
    query = build_catalyst_grounding_query(
        ticker=ticker,
        peak_date=peak_date,
        chart_start_date=chart_start_date,
        chart_end_date=chart_end_date,
        inflection_dates=inflection_dates,
        reinvestigation_question=reinvestigation_question,
        excluded_events=excluded_events,
        is_subwindow_focus=is_subwindow_focus,
    )
    op_name = (
        "catalyst_reinvestigation_grounding"
        if reinvestigation_question
        else "catalyst_grounding"
    )
    return await run_with_rate_limit_backoff(
        search_with_grounding,
        query,
        model=settings.gemini_flash_model,
        settings=settings,
        module="catalyst",
        op_name=op_name,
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
    chart_start_date: str | None = None,
    chart_end_date: str | None = None,
    inflection_dates: Sequence[str] | None = None,
    reinvestigation_question: str | None = None,
    excluded_events: Sequence[str] | None = None,
    is_subwindow_focus: bool = False,
) -> StructuredCallResult[CatalystLLMOutput]:
    """Pass 2: 수집된 근거 목록(evidence_id)과 축약된 검색 요약을 기반으로 Structured Output을 생성한다."""
    quant_json = json.dumps(quant_snapshot.to_prompt_dict(), ensure_ascii=False)
    trimmed_summaries = [
        truncate_text(s, max_chars=2200) for s in grounding_summaries if s and s.strip()
    ]
    summaries_text = "\n\n---\n\n".join(trimmed_summaries) or "(검색 요약 없음)"
    reinvestigation_block = (
        f"\n[재조사 지시 질문]\n{reinvestigation_question}\n"
        if reinvestigation_question
        else ""
    )
    cleaned_inflections = [d.strip() for d in (inflection_dates or []) if d and d.strip()]
    window_lines: list[str] = []
    if chart_start_date and chart_end_date:
        label = "세부 집중 탐색 구간(ET)" if is_subwindow_focus else "차트 기간(ET)"
        window_lines.append(f"- {label}: {chart_start_date} ~ {chart_end_date}")
    if cleaned_inflections:
        window_lines.append(f"- 주요 가격·거래량 변곡점 날짜(ET): {', '.join(cleaned_inflections)}")
    window_block = (
        "\n[차트 분석 기간 및 변곡점]\n" + "\n".join(window_lines) + "\n"
        if window_lines
        else ""
    )
    cleaned_excluded = [e.strip() for e in (excluded_events or []) if e and e.strip()][:15]
    exclusion_block = (
        "\n[이미 확보된 기존 이벤트 제외 목록 (Negative Context — 동일 사건 중복 추출 금지)]\n"
        + "\n".join(f"- {item}" for item in cleaned_excluded)
        + "\n위 기존 사건과 날짜·내용이 겹치는 항목은 반복 추출하지 말고, 누락된 다른 날짜·공시·재료만 우선 추출하세요.\n"
        if cleaned_excluded
        else ""
    )

    prompt = (
        f"[분석 대상 티커]\n{ticker}\n"
        f"{window_block}\n"
        f"[정량 스냅샷 (결측 항목은 '데이터 확인 불가')]\n{quant_json}\n"
        f"{reinvestigation_block}"
        f"{exclusion_block}\n"
        f"[Pass 1 웹 검색 요약]\n{summaries_text}\n\n"
        f"[수집된 근거 목록 — 아래 evidence_id(G-* / N-*)만 인용 가능]\n"
        f"{catalog.format_for_prompt(max_items=25)}\n\n"
        "위 근거 목록과 검색 요약만을 바탕으로 CatalystLLMOutput JSON을 생성하세요. "
        "original_date는 후속 보도일이 아닌 최초 공시·발표일(ET, YYYY-MM-DD) 기준으로 기입하세요. "
        "차트 분석 기간 내 날짜가 확인되는 OFFICIAL 및 ANALYST_MEDIA 이벤트는 과도하게 2~3건으로 합치지 말고 "
        "개별 날짜(original_date)와 출처(evidence_id)별로 분리해 추출하세요(최대 8건). "
        "summary_lines(최대 3줄, 중복 금지), label, summary는 모두 반드시 한국어로만 작성하고, "
        "CEO 사임·소송·규제 조사·유상증자 등 악재성 공시는 제외하세요. "
        "확인된 상승 재료가 없으면 catalysts를 빈 배열로 반환하세요."
    )

    agent_name = (
        "catalyst_reinvestigation"
        if reinvestigation_question
        else "catalyst_investigator"
    )
    return await agent_client.invoke_structured_output(
        agent_name=agent_name,
        model=settings.gemini_flash_model,
        prompt=prompt,
        response_schema=CatalystLLMOutput,
        analysis_id=analysis_id,
        ticker=ticker,
        system_instruction=CATALYST_SYSTEM_INSTRUCTION,
        max_retries=1,
        thinking_budget=CATALYST_THINKING_BUDGET,
        temperature=0.0,
    )
