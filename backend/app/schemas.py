"""Vettix Pydantic v2 입출력 및 차트 이벤트 계약 스키마."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

EventType = Literal["OFFICIAL", "ANALYST_MEDIA", "RUMOR_THEME", "OFFICIAL_RISK"]
CatalystCategory = Literal["OFFICIAL", "ANALYST_MEDIA", "RUMOR_THEME"]
RiskLevel = Literal["LOW", "MODERATE", "HIGH_RISK", "SPECULATIVE"]
RiskSourceType = Literal["EXTERNAL", "QUANT_SNAPSHOT"]
UnmappedReason = Literal["FUTURE_NON_TRADING_DAY", "OUT_OF_CHART_RANGE", "UNDATED"]
AnalysisMode = Literal["default", "append", "refresh"]
TrendingSource = Literal["screener", "fallback"]

MISSING_VALUE_PROMPT_LABEL = "데이터 확인 불가"


class ErrorResponse(BaseModel):
    """표준 API 및 SSE event: error 페이로드."""

    code: str
    message: str


class OHLCVBar(BaseModel):
    """일간 OHLCV 캔들스틱·거래량 단일 바."""

    time: str = Field(..., description="미국 동부시간(ET) 거래일 YYYY-MM-DD")
    open: float
    high: float
    low: float
    close: float
    volume: int


class QuantSnapshot(BaseModel):
    """핵심 정량 스냅샷 (결측 필드는 절대 0으로 치환하지 않고 None 유지)."""

    price_change_pct: float | None = None
    volume_ratio: float | None = None
    market_cap: float | None = None
    cash: float | None = None
    debt: float | None = None
    net_income: float | None = None
    peak_date: str | None = None

    def to_prompt_dict(self) -> dict[str, str | float]:
        """LLM 프롬프트 전달용 딕셔너리 변환 (None만 '데이터 확인 불가'로 치환, 0은 보존)."""
        raw = self.model_dump()
        return {
            key: (MISSING_VALUE_PROMPT_LABEL if value is None else value)
            for key, value in raw.items()
        }


class TickerNewsItem(BaseModel):
    """yfinance에서 수집한 티커 관련 뉴스 항목."""

    title: str
    url: str
    publisher: str | None = None
    published_at_et: str | None = None
    published_timestamp: str | None = None


class ChartResponse(BaseModel):
    """GET /api/v1/chart/{ticker} 1단계 즉시 응답 계약."""

    ticker: str
    ohlcv: list[OHLCVBar]
    quant_snapshot: QuantSnapshot
    ticker_news: list[TickerNewsItem]


class TrendingTickerItem(BaseModel):
    """GET /api/v1/chart/trending 주간 거래량 상위 개별 종목 항목."""

    symbol: str
    name: str
    weekly_volume: int | None = None
    change_pct: float | None = None


class TrendingResponse(BaseModel):
    """GET /api/v1/chart/trending 홈 롤링 배너 응답 계약."""

    source: TrendingSource
    items: list[TrendingTickerItem]
    cached_at: str | None = None


class RawEventInput(BaseModel):
    """비거래일 날짜 보정기(snap_events_to_trading_days) 입력 이벤트."""

    original_date: str | None = None
    event_type: EventType
    label: str
    url: str | None = None
    source: str | None = None
    summary: str | None = None


class ChartEvent(BaseModel):
    """contracts/system_contract.json 필수 8개 필드를 충족하는 차트 마커 이벤트."""

    event_id: str
    snapped_date: str
    original_date: str
    is_non_trading_day: bool
    non_trading_note: str | None = None
    event_type: EventType
    label: str
    url: str


class UnmappedEvidence(BaseModel):
    """차트 마커로 매핑할 수 없는 근거 자료 분리 스키마."""

    event_id: str | None = None
    reason: UnmappedReason
    original_date: str | None = None
    event_type: EventType
    label: str
    url: str | None = None
    note: str | None = None


class SnapEventsResult(BaseModel):
    """날짜 보정기 출력 (chart_events는 snapped_date 오름차순 정렬 보장)."""

    chart_events: list[ChartEvent]
    unmapped_evidences: list[UnmappedEvidence]


class GroundingChunk(BaseModel):
    """Google Search Grounding에서 실제 반환된 출처 청크."""

    evidence_id: str
    title: str | None = None
    url: str
    domain: str | None = None


class GroundingResult(BaseModel):
    """grounding.py 검색 수집 결과."""

    query: str
    model: str
    summary_text: str
    search_queries: list[str] = Field(default_factory=list)
    chunks: list[GroundingChunk] = Field(default_factory=list)
    latency_ms: int
    token_count: int | None = None


class CatalystEvidenceItem(BaseModel):
    """Catalyst Investigator가 분류한 개별 재료 항목."""

    event_type: CatalystCategory
    original_date: str | None = None
    label: str
    summary: str
    url: str
    event_id: str | None = None
    unmapped_reason: UnmappedReason | None = None


CatalystItem = CatalystEvidenceItem


class CatalystReport(BaseModel):
    """Step 2 Catalyst Investigator Structured Output 계약."""

    ticker: str
    summary_lines: list[str]
    catalysts: list[CatalystEvidenceItem]


class RiskItem(BaseModel):
    """Risk & Fact Auditor가 식별한 개별 리스크 항목."""

    category: str
    severity: Literal["LOW", "MODERATE", "HIGH"]
    original_date: str | None = None
    label: str
    summary: str
    url: str | None = None
    source_type: RiskSourceType = "EXTERNAL"
    event_id: str | None = None
    unmapped_reason: UnmappedReason | None = None


class AuditReport(BaseModel):
    """Step 3 Risk & Fact Auditor Structured Output 계약."""

    ticker: str
    risk_level: RiskLevel
    has_official_catalyst: bool
    needs_reinvestigation: bool
    reinvestigation_question: str | None = None
    summary_lines: list[str]
    risks: list[RiskItem]
    verified_urls: list[str]


class AnalysisResult(BaseModel):
    """GET /api/v1/analyze/stream event: result 최종 페이로드 계약."""

    ticker: str
    risk_level: RiskLevel
    summary_lines: list[str]
    catalysts: list[CatalystEvidenceItem]
    risks: list[RiskItem]
    chart_events: list[ChartEvent]
    unmapped_evidences: list[UnmappedEvidence]
    reinvestigated: bool
    cached: bool = False
    analyzed_at: str | None = None


class MetricsResponse(BaseModel):
    """GET /api/v1/metrics 응답 계약."""

    avg_latency_ms_by_model: dict[str, float]
    json_valid_rate: float
    reinvestigation_rate: float
