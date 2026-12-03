"""Phase 1 Python 도구(yfinance + 비거래일 보정 + Google Search Grounding) 단독 실검증 CLI.

실행 방법:
    python -m backend.scripts.test_tools

규칙:
- 실제 .env, yfinance, google-genai 응답만 사용하며 더미(Mock) 데이터로 대체하지 않는다.
- 실패 시 에러 원인을 그대로 출력하고 non-zero 종료 코드를 반환한다.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any

from backend.app.config import Settings, load_settings
from backend.app.exceptions import ConfigurationError, GroundingError, InvalidTickerError, VettixError
from backend.app.schemas import (
    CatalystReport,
    ChartResponse,
    OHLCVBar,
    RawEventInput,
    SnapEventsResult,
)
from backend.app.services.grounding import (
    probe_grounding_with_structured_output,
    search_with_grounding,
)
from backend.app.services.yfinance_tool import (
    fetch_chart_data,
    snap_events_to_trading_days,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)


def run_gatekeeper_checks() -> bool:
    """무효 티커(005930.KS, BTC-USD, INVALID999)가 모두 InvalidTickerError로 차단되는지 검증한다."""
    print("\n[2/6] Step 0 Gatekeeper 무효 티커 차단 검증")
    invalid_cases = ("005930.KS", "BTC-USD", "INVALID999")
    all_blocked = True

    for raw_ticker in invalid_cases:
        try:
            fetch_chart_data(raw_ticker)
            print(f"  FAIL: {raw_ticker} -> 차단되지 않고 정상 응답됨")
            all_blocked = False
        except InvalidTickerError as exc:
            print(f"  PASS: {raw_ticker} -> {exc.code} ({exc.message})")
        except VettixError as exc:
            print(f"  FAIL: {raw_ticker} -> 예상 외 에러 {exc.code}: {exc.message}")
            all_blocked = False

    return all_blocked


def run_valid_ticker_check(ticker: str = "NVDA") -> ChartResponse:
    """실제 미국 상장 주식 티커(NVDA)로 OHLCV·QuantSnapshot·ticker_news 수집을 검증한다."""
    print(f"\n[3/6] Step 1 유효 미국 티커({ticker}) 정량·뉴스 수집 검증")
    chart = fetch_chart_data(ticker)
    snap = chart.quant_snapshot
    print(f"  ticker       : {chart.ticker}")
    print(f"  ohlcv count  : {len(chart.ohlcv)} trading days ({chart.ohlcv[0].time} ~ {chart.ohlcv[-1].time})")
    print(f"  quant        : {snap.model_dump()}")
    print(f"  prompt dict  : {snap.to_prompt_dict()}")
    print(f"  ticker_news  : {len(chart.ticker_news)} items")
    for idx, item in enumerate(chart.ticker_news[:3], start=1):
        print(f"    [{idx}] ({item.published_at_et}) {item.title[:80]} -> {item.url}")
    return chart


def _find_weekend_in_range(start_iso: str, end_iso: str) -> str:
    """[start_iso, end_iso] 범위 내의 첫 토요일 날짜를 찾는다."""
    cur = date.fromisoformat(start_iso)
    end = date.fromisoformat(end_iso)
    while cur <= end:
        if cur.weekday() == 5:  # Saturday
            return cur.isoformat()
        cur += timedelta(days=1)
    return start_iso


def run_date_snapper_checks(ohlcv: Sequence[OHLCVBar]) -> SnapEventsResult:
    """실제 OHLCV 거래일 인덱스를 기반으로 비거래일 보정 및 3종 unmapped_evidences 분리를 검증한다."""
    print("\n[4/6] 순수 Python 비거래일 날짜 보정기(ET) 검증")
    first_day = ohlcv[0].time
    last_day = ohlcv[-1].time
    mid_trading_day = ohlcv[len(ohlcv) // 2].time
    weekend_in_range = _find_weekend_in_range(first_day, last_day)
    past_out_of_range = (date.fromisoformat(first_day) - timedelta(days=10)).isoformat()
    future_after_last = (date.fromisoformat(last_day) + timedelta(days=3)).isoformat()

    sample_events = [
        RawEventInput(
            original_date=mid_trading_day,
            event_type="OFFICIAL",
            label="거래일 공식 발표 테스트",
            url="https://example.com/trading-day",
        ),
        RawEventInput(
            original_date=weekend_in_range,
            event_type="ANALYST_MEDIA",
            label="주말 비거래일 보도 테스트",
            url="https://example.com/weekend-news",
        ),
        RawEventInput(
            original_date=past_out_of_range,
            event_type="OFFICIAL_RISK",
            label="차트 시작일 이전 과거 이벤트 테스트",
            url="https://example.com/past-event",
        ),
        RawEventInput(
            original_date=future_after_last,
            event_type="RUMOR_THEME",
            label="차트 마지막 거래일 이후 미도래 이벤트 테스트",
            url="https://example.com/future-event",
        ),
        RawEventInput(
            original_date=None,
            event_type="RUMOR_THEME",
            label="날짜 미확인 자료 테스트",
            url="https://example.com/undated-event",
        ),
    ]

    result = snap_events_to_trading_days(sample_events, ohlcv)

    snapped_dates = [ev.snapped_date for ev in result.chart_events]
    assert snapped_dates == sorted(snapped_dates), "chart_events가 snapped_date 오름차순이 아닙니다."
    assert len(result.chart_events) == 2, f"기대 chart_events=2, 실제={len(result.chart_events)}"
    assert any(
        ev.is_non_trading_day and ev.original_date == weekend_in_range and ev.non_trading_note
        for ev in result.chart_events
    ), "주말 비거래일 보정 메타데이터(is_non_trading_day, original_date, non_trading_note) 검증 실패"

    unmapped_reasons = {u.reason for u in result.unmapped_evidences}
    expected_reasons = {"OUT_OF_CHART_RANGE", "FUTURE_NON_TRADING_DAY", "UNDATED"}
    assert unmapped_reasons == expected_reasons, (
        f"unmapped_evidences 사유 불일치: expected={expected_reasons}, actual={unmapped_reasons}"
    )

    print(f"  chart_events ({len(result.chart_events)}건, snapped_date 오름차순 확인):")
    for ev in result.chart_events:
        print(
            f"    - [{ev.event_id}] snapped={ev.snapped_date} orig={ev.original_date} "
            f"non_trading={ev.is_non_trading_day} note={ev.non_trading_note}"
        )
    print(f"  unmapped_evidences ({len(result.unmapped_evidences)}건):")
    for u in result.unmapped_evidences:
        print(f"    - [{u.event_id}] reason={u.reason} orig={u.original_date} note={u.note}")
    return result


def run_grounding_check(
    ticker: str = "NVDA",
    settings: Settings | None = None,
) -> Any:
    """실제 Gemini Google Search Grounding 호출 및 grounding_chunks URL 추출을 검증한다."""
    print(f"\n[5/6] Google Search Grounding 실호출 검증 ({ticker})")
    query = (
        f"Summarize the most significant recent official news or earnings catalyst "
        f"for US stock {ticker} (NVIDIA) with publication dates."
    )
    res = search_with_grounding(query, settings=settings)
    print(f"  model         : {res.model}")
    print(f"  latency_ms    : {res.latency_ms} ms")
    print(f"  token_count   : {res.token_count}")
    print(f"  search_queries: {res.search_queries}")
    print(f"  chunk_count   : {len(res.chunks)}")
    for chunk in res.chunks[:5]:
        print(f"    - [{chunk.evidence_id}] {chunk.title} | {chunk.url}")
    print(f"  summary_head  : {res.summary_text[:180].replace(chr(10), ' ')}")
    return res


def run_structured_grounding_compatibility_gate(
    ticker: str = "NVDA",
    settings: Settings | None = None,
) -> list[dict[str, Any]]:
    """Flash/Pro 모델별 Grounding + Pydantic response_schema 단일 호출 호환성 실검증 게이트."""
    print(f"\n[6/6] Grounding + Pydantic response_schema 단일 호출 호환성 실검증 게이트 ({ticker})")
    cfg = settings or load_settings()
    query = (
        f"Find 1 to 3 recent catalysts for US stock ticker {ticker} using Google Search. "
        f"Return a valid JSON matching CatalystReport with ticker='{ticker}', concise Korean summary_lines, "
        f"and catalysts using ONLY real URLs found in search results. Do not give buy/sell advice."
    )

    reports: list[dict[str, Any]] = []
    for label, model_name in (
        ("FLASH", cfg.gemini_flash_model),
        ("PRO", cfg.gemini_pro_model),
    ):
        probe = probe_grounding_with_structured_output(
            query=query,
            response_schema=CatalystReport,
            model=model_name,
            settings=cfg,
        )
        reports.append(probe)
        print(f"  [{label}] model={probe['model']}")
        print(f"    compatible     : {probe['compatible']}")
        print(f"    parsed_valid   : {probe['parsed_valid']}")
        print(f"    chunk_count    : {probe['chunk_count']}")
        print(f"    latency_ms     : {probe['latency_ms']} ms")
        print(f"    recommendation : {probe['recommendation']}")
        if probe["error_type"]:
            print(f"    error          : {probe['error_type']}: {probe['error_message']}")

    return reports


def main() -> int:
    print("=== Vettix Phase 1 Tools Verification CLI ===")
    exit_code = 0

    print("\n[1/6] .env 필수 환경 변수 로드 및 검증")
    try:
        settings = load_settings()
        print(
            "  PASS: 6개 필수 키 확인 완료 "
            f"(GCP_PROJECT_ID={settings.gcp_project_id}, BQ_DATASET={settings.bq_dataset}, "
            f"BQ_LOCATION={settings.bq_location}, FLASH={settings.gemini_flash_model}, "
            f"PRO={settings.gemini_pro_model}, GEMINI_API_KEY=***MASKED***)"
        )
    except ConfigurationError as exc:
        print(f"  FAIL: {exc.code} - {exc.message}")
        settings = None
        exit_code = 1

    try:
        if not run_gatekeeper_checks():
            exit_code = 1
    except Exception as exc:
        print(f"  FAIL: Gatekeeper 실행 중 예외: {type(exc).__name__}: {exc}")
        exit_code = 1

    chart: ChartResponse | None = None
    try:
        chart = run_valid_ticker_check("NVDA")
    except Exception as exc:
        print(f"  FAIL: NVDA 정량 수집 실패: {type(exc).__name__}: {exc}")
        exit_code = 1

    if chart is not None:
        try:
            run_date_snapper_checks(chart.ohlcv)
        except Exception as exc:
            print(f"  FAIL: 날짜 보정기 검증 실패: {type(exc).__name__}: {exc}")
            exit_code = 1

    if settings is not None:
        try:
            run_grounding_check("NVDA", settings=settings)
        except GroundingError as exc:
            print(f"  FAIL: {exc.code} - {exc.message}")
            exit_code = 1
        except Exception as exc:
            print(f"  FAIL: Grounding 예상 외 오류: {type(exc).__name__}: {exc}")
            exit_code = 1

        try:
            gate_reports = run_structured_grounding_compatibility_gate("NVDA", settings=settings)
            needs_two_pass = any(r["recommendation"] == "USE_TWO_PASS" for r in gate_reports)
            print("\n=== Phase 2 아키텍처 권고 ===")
            if needs_two_pass:
                print(
                    "  결과: 일부 또는 전체 모델에서 Grounding + response_schema 단일 호출 비호환/불안정 확인 -> "
                    "Phase 2에서 2-Pass(Pass 1 Grounding 검색 -> Pass 2 Structured Output 구조화) 분리 필수"
                )
            else:
                print(
                    "  결과: Flash/Pro 모두 Grounding + response_schema 단일 호출 호환 확인 "
                    "(SINGLE_CALL_OK)"
                )
        except Exception as exc:
            print(f"  FAIL: 호환성 게이트 실행 중 예외: {type(exc).__name__}: {exc}")
            exit_code = 1
    else:
        print("\n[5/6 ~ 6/6] SKIP: .env 필수 키 미충족으로 Gemini API 실검증을 실행하지 못했습니다.")

    print(f"\n=== 완료 (exit_code={exit_code}) ===")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
