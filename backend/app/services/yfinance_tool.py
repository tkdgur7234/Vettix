"""yfinance 정량·뉴스 수집, Step 0 Gatekeeper 및 ET 비거래일 날짜 보정 도구.

모든 함수는 순수 동기 함수로 작성되어 FastAPI async def 내부에서
await asyncio.to_thread(...)로 격리 호출할 수 있다.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from bisect import bisect_left
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

from backend.app.exceptions import DataFetchError, InvalidTickerError, format_log_error
from backend.app.schemas import (
    ChartEvent,
    ChartResponse,
    OHLCVBar,
    QuantSnapshot,
    RawEventInput,
    SnapEventsResult,
    TickerNewsItem,
    TrendingResponse,
    TrendingTickerItem,
    UnmappedEvidence,
)

logger = logging.getLogger(__name__)

ET_ZONE = ZoneInfo("America/New_York")
MIN_TRADING_DAYS = 20
TARGET_TRADING_DAYS = 60
CHART_HISTORY_PERIOD = "2y"
CHART_CACHE_TTL_SEC = 60.0
CHART_CACHE_MAX_SIZE = 64
TRENDING_CACHE_TTL_SEC = 3600.0
TRENDING_SCREENER_COUNT = 50
TRENDING_MAX_CANDIDATES = 25
NON_TRADING_NOTE = "주말/비거래일 발생 → 직후 거래일 표기"

_CHART_CACHE_LOCK = threading.Lock()
_CHART_CACHE: dict[str, tuple[float, ChartResponse]] = {}
_TRENDING_CACHE_LOCK = threading.Lock()
_TRENDING_CACHE: tuple[float, TrendingResponse] | None = None

FALLBACK_TRENDING_TICKERS: tuple[tuple[str, str], ...] = (
    ("NVDA", "NVIDIA Corporation"),
    ("TSLA", "Tesla, Inc."),
    ("AAPL", "Apple Inc."),
    ("PLTR", "Palantir Technologies Inc."),
    ("AMD", "Advanced Micro Devices, Inc."),
    ("MSFT", "Microsoft Corporation"),
    ("AMZN", "Amazon.com, Inc."),
    ("META", "Meta Platforms, Inc."),
    ("GOOGL", "Alphabet Inc."),
    ("AVGO", "Broadcom Inc."),
)

INFLECTION_MIN_ABS_RETURN_PCT = 3.5
INFLECTION_MIN_VOLUME_RATIO = 1.8
INFLECTION_MAX_DATES = 3
INFLECTION_MIN_PRIOR_DAYS_FOR_VOLUME = 5


@dataclass(frozen=True)
class ChartWindowContext:
    """60거래일 차트 기간 및 주요 변곡점 날짜 컨텍스트 (내부 파이프라인 전용)."""

    chart_start_date: str | None
    chart_end_date: str | None
    inflection_dates: list[str]

ALLOWED_QUOTE_TYPES: frozenset[str] = frozenset({"EQUITY"})
ALLOWED_US_EXCHANGES: frozenset[str] = frozenset(
    {"NYQ", "NMS", "NGM", "NCM", "NYSE", "NASDAQ", "NAS", "NYS"}
)

BLOCKED_CRYPTO_SUFFIXES: tuple[str, ...] = (
    "-USD",
    "-USDT",
    "-USDC",
    "-KRW",
    "-EUR",
    "-GBP",
    "-JPY",
    "-BTC",
    "-ETH",
    "-CAD",
    "-AUD",
)
BLOCKED_NON_US_EXCHANGE_SUFFIX_RE = re.compile(r"\.[A-Z]{1,4}$")
VALID_TICKER_CHARS_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,14}$")
ISO_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
LEADING_DATE_RE = re.compile(r"^(\d{4})[-/.](\d{2})[-/.](\d{2})(?:$|[T\s(\[,.])")
EXPLICIT_TZ_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T\s](\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})$",
    re.IGNORECASE,
)
INVALID_DATE_TOKENS: frozenset[str] = frozenset(
    {"", "null", "none", "n/a", "na", "unknown", "undated", "미확인", "날짜미확인", "날짜 미확인", "-"}
)


def normalize_and_prevalidate_ticker(raw_ticker: str) -> str:
    """Step 0 사전 검증: 티커 대문자 정규화 및 비미국(.KS/.KQ 등)·암호화폐(-USD) 차단."""
    if not isinstance(raw_ticker, str):
        msg = "티커는 문자열이어야 합니다."
        logger.warning(format_log_error("yfinance_tool", "InvalidTickerError", msg))
        raise InvalidTickerError(msg)

    ticker = raw_ticker.strip().upper()
    if not ticker:
        msg = "티커가 비어 있습니다."
        logger.warning(format_log_error("yfinance_tool", "InvalidTickerError", msg))
        raise InvalidTickerError(msg, ticker=ticker)

    if ticker.startswith("^") or "=" in ticker:
        msg = f"지원하지 않는 지수·선물·환율 티커 형식입니다: {ticker}"
        logger.warning(format_log_error("yfinance_tool", "InvalidTickerError", msg))
        raise InvalidTickerError(msg, ticker=ticker)

    if not VALID_TICKER_CHARS_RE.match(ticker):
        msg = f"유효하지 않은 티커 문자 형식입니다: {ticker}"
        logger.warning(format_log_error("yfinance_tool", "InvalidTickerError", msg))
        raise InvalidTickerError(msg, ticker=ticker)

    if ticker.endswith((".KS", ".KQ")) or BLOCKED_NON_US_EXCHANGE_SUFFIX_RE.search(ticker):
        msg = f"미국 상장 주식(NYSE/NASDAQ) 외 비미국 거래소 접미사 티커는 지원하지 않습니다: {ticker}"
        logger.warning(format_log_error("yfinance_tool", "InvalidTickerError", msg))
        raise InvalidTickerError(msg, ticker=ticker)

    if ticker.endswith(BLOCKED_CRYPTO_SUFFIXES):
        msg = f"암호화폐 티커는 지원하지 않습니다: {ticker}"
        logger.warning(format_log_error("yfinance_tool", "InvalidTickerError", msg))
        raise InvalidTickerError(msg, ticker=ticker)

    return ticker


def _safe_float(value: Any) -> float | None:
    """숫자 값을 float로 안전 변환한다. 결측치·NaN·Inf는 절대 0으로 치환하지 않고 None을 유지한다."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if pd.isna(value):
            return None
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    return numeric


def _extract_statement_value(
    df: pd.DataFrame | None,
    candidate_rows: Sequence[str],
) -> float | None:
    """yfinance 재무제표 DataFrame에서 후보 행 중 최신 유효 수치를 추출한다(결측 시 None)."""
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return None
    for row_name in candidate_rows:
        if row_name in df.index:
            series = df.loc[row_name]
            if isinstance(series, pd.DataFrame):
                series = series.iloc[0]
            for val in series.values:
                parsed = _safe_float(val)
                if parsed is not None:
                    return parsed
    return None


def _is_network_exception(exc: Exception) -> bool:
    """네트워크 연결·DNS·타임아웃 오류 여부를 판별한다(HTTP 404 등 무효 티커 응답과 구분)."""
    name = type(exc).__name__.lower()
    message = str(exc).lower()
    if any(token in name for token in ("connectionerror", "timeout", "dns", "proxyerror")):
        return True
    return any(
        token in message
        for token in (
            "failed to resolve",
            "name resolution",
            "nodename nor servname",
            "timed out",
            "connection refused",
            "network is unreachable",
            "max retries exceeded",
        )
    )


def validate_us_equity_and_fetch_history(
    ticker: str,
    *,
    min_trading_days: int = MIN_TRADING_DAYS,
    target_trading_days: int = TARGET_TRADING_DAYS,
) -> tuple[yf.Ticker, pd.DataFrame, dict[str, Any]]:
    """Step 0 Gatekeeper + Step 1 히스토리 조회.

    미국 상장 주식(NYSE/NASDAQ) quoteType/exchange 검증 및 최근 20거래일 이상 데이터 존재 여부를 확인한다.
    미충족 시 LLM 호출 전 즉시 InvalidTickerError를 발생시킨다.
    """
    ticker_obj = yf.Ticker(ticker)

    info: dict[str, Any] = {}
    info_error: Exception | None = None
    try:
        raw_info = ticker_obj.info
        if isinstance(raw_info, dict):
            info = raw_info
    except Exception as exc:
        info_error = exc
        logger.warning(format_log_error("yfinance_tool", exc, f"{ticker} info 조회 예외: {exc}"))
        if _is_network_exception(exc):
            raise DataFetchError(f"yfinance 네트워크 조회 실패({ticker}): {exc}") from exc

    quote_type = str(info.get("quoteType") or "").strip().upper()
    exchange = str(info.get("exchange") or "").strip().upper()

    if not exchange:
        try:
            fast_info = ticker_obj.fast_info
            if fast_info is not None:
                fast_exchange = fast_info.get("exchange")
                if fast_exchange:
                    exchange = str(fast_exchange).strip().upper()
        except Exception as exc:
            logger.warning(
                format_log_error("yfinance_tool", exc, f"{ticker} fast_info 조회 예외: {exc}")
            )
            if _is_network_exception(exc):
                raise DataFetchError(f"yfinance 네트워크 조회 실패({ticker}): {exc}") from exc

    try:
        history_df = ticker_obj.history(period=CHART_HISTORY_PERIOD, interval="1d", auto_adjust=False)
    except Exception as exc:
        logger.error(format_log_error("yfinance_tool", exc, f"{ticker} 일봉 history 조회 실패: {exc}"))
        if _is_network_exception(exc):
            raise DataFetchError(f"yfinance 일봉 데이터 네트워크 조회 실패({ticker}): {exc}") from exc
        raise InvalidTickerError(
            f"유효하지 않은 미국 주식 티커이거나 일봉 데이터를 조회할 수 없습니다: {ticker}",
            ticker=ticker,
        ) from exc

    if history_df is None or history_df.empty:
        detail = f"{ticker} 일봉 데이터 없음"
        if info_error is not None:
            detail = f"{detail} (info 예외: {type(info_error).__name__})"
        logger.warning(format_log_error("yfinance_tool", "InvalidTickerError", detail))
        raise InvalidTickerError(
            f"최근 {min_trading_days}거래일 주가 데이터가 존재하지 않습니다: {ticker}",
            ticker=ticker,
        )

    required_cols = [col for col in ("Open", "High", "Low", "Close") if col in history_df.columns]
    if len(required_cols) < 4:
        msg = f"OHLC 필수 컬럼이 누락되었습니다: {ticker}"
        logger.warning(format_log_error("yfinance_tool", "InvalidTickerError", msg))
        raise InvalidTickerError(msg, ticker=ticker)

    clean_df = history_df.dropna(subset=["Open", "High", "Low", "Close"]).copy()
    if len(clean_df) < min_trading_days:
        msg = (
            f"최근 {min_trading_days}거래일 이상 데이터가 필요합니다 "
            f"(현재 {len(clean_df)}거래일): {ticker}"
        )
        logger.warning(format_log_error("yfinance_tool", "InvalidTickerError", msg))
        raise InvalidTickerError(msg, ticker=ticker)

    if quote_type not in ALLOWED_QUOTE_TYPES:
        msg = (
            f"미국 상장 일반 주식(EQUITY)만 지원합니다 "
            f"(감지된 quoteType={quote_type or 'UNKNOWN'}): {ticker}"
        )
        logger.warning(format_log_error("yfinance_tool", "InvalidTickerError", msg))
        raise InvalidTickerError(msg, ticker=ticker)

    if exchange not in ALLOWED_US_EXCHANGES:
        msg = (
            f"NYSE/NASDAQ 상장 종목만 지원합니다 "
            f"(감지된 exchange={exchange or 'UNKNOWN'}): {ticker}"
        )
        logger.warning(format_log_error("yfinance_tool", "InvalidTickerError", msg))
        raise InvalidTickerError(msg, ticker=ticker)

    # 차트 축소(zoom-out) 시 이전 날짜까지 탐색할 수 있도록 수집된 전체 일봉(최대 2년)을 반환한다.
    return ticker_obj, clean_df, info


def _extract_ohlcv(history_df: pd.DataFrame) -> list[OHLCVBar]:
    """DataFrame에서 ET 거래일 오름차순 OHLCVBar 리스트를 추출한다."""
    bars_by_date: dict[str, OHLCVBar] = {}
    for idx, row in history_df.iterrows():
        ts = pd.Timestamp(idx)
        if ts.tzinfo is None:
            et_ts = ts.tz_localize(ET_ZONE)
        else:
            et_ts = ts.tz_convert(ET_ZONE)
        trading_day = et_ts.strftime("%Y-%m-%d")

        open_v = _safe_float(row.get("Open"))
        high_v = _safe_float(row.get("High"))
        low_v = _safe_float(row.get("Low"))
        close_v = _safe_float(row.get("Close"))
        if None in (open_v, high_v, low_v, close_v):
            continue

        raw_vol = _safe_float(row.get("Volume"))
        volume_v = int(round(raw_vol)) if raw_vol is not None and raw_vol >= 0 else 0

        bars_by_date[trading_day] = OHLCVBar(
            time=trading_day,
            open=round(open_v, 4),
            high=round(high_v, 4),
            low=round(low_v, 4),
            close=round(close_v, 4),
            volume=volume_v,
        )

    return [bars_by_date[d] for d in sorted(bars_by_date.keys())]


def _extract_quant_snapshot(
    ticker_obj: yf.Ticker,
    info: dict[str, Any],
    ohlcv: list[OHLCVBar],
) -> QuantSnapshot:
    """정량 스냅샷을 계산한다. 누락된 재무·지표 필드는 절대 0으로 치환하지 않고 None을 유지한다."""
    price_change_pct: float | None = None
    if len(ohlcv) >= 2 and ohlcv[-2].close != 0:
        price_change_pct = round(
            ((ohlcv[-1].close - ohlcv[-2].close) / ohlcv[-2].close) * 100.0,
            2,
        )

    volume_ratio: float | None = None
    if len(ohlcv) >= 2:
        prior_bars = ohlcv[:-1][-20:]
        prior_volumes = [bar.volume for bar in prior_bars if bar.volume >= 0]
        if prior_volumes:
            avg_vol = sum(prior_volumes) / len(prior_volumes)
            if avg_vol > 0:
                volume_ratio = round(ohlcv[-1].volume / avg_vol, 2)

    peak_date: str | None = None
    if ohlcv:
        recent_ohlcv = ohlcv[-TARGET_TRADING_DAYS:]
        peak_bar = max(recent_ohlcv, key=lambda b: b.close)
        peak_date = peak_bar.time

    market_cap = _safe_float(info.get("marketCap"))
    if market_cap is None:
        try:
            fast_info = ticker_obj.fast_info
            if fast_info is not None:
                market_cap = _safe_float(fast_info.get("marketCap"))
        except Exception as exc:
            logger.warning(
                format_log_error("yfinance_tool", exc, f"fast_info marketCap 보조 조회 실패: {exc}")
            )

    cash = _safe_float(info.get("totalCash"))
    debt = _safe_float(info.get("totalDebt"))
    net_income = _safe_float(info.get("netIncomeToCommon"))

    if cash is None or debt is None:
        try:
            bs = ticker_obj.balance_sheet
            if cash is None:
                cash = _extract_statement_value(
                    bs,
                    (
                        "Cash And Cash Equivalents",
                        "Cash Cash Equivalents And Short Term Investments",
                    ),
                )
            if debt is None:
                debt = _extract_statement_value(bs, ("Total Debt",))
        except Exception as exc:
            logger.warning(
                format_log_error("yfinance_tool", exc, f"balance_sheet 보조 조회 실패: {exc}")
            )

    if net_income is None:
        try:
            inc = ticker_obj.income_stmt
            net_income = _extract_statement_value(
                inc,
                ("Net Income", "Net Income Common Stockholders"),
            )
        except Exception as exc:
            logger.warning(
                format_log_error("yfinance_tool", exc, f"income_stmt 보조 조회 실패: {exc}")
            )

    return QuantSnapshot(
        price_change_pct=price_change_pct,
        volume_ratio=volume_ratio,
        market_cap=market_cap,
        cash=cash,
        debt=debt,
        net_income=net_income,
        peak_date=peak_date,
    )


def _extract_ticker_news(
    ticker_obj: yf.Ticker,
    max_items: int = 20,
) -> list[TickerNewsItem]:
    """yfinance 티커 뉴스 목록을 수집한다(yfinance>=0.2.50 중첩 구조 및 구버전 평면 구조 모두 지원)."""
    try:
        raw_news = ticker_obj.news
    except Exception as exc:
        logger.warning(format_log_error("yfinance_tool", exc, f"ticker.news 조회 실패: {exc}"))
        return []

    if not isinstance(raw_news, list):
        return []

    items: list[TickerNewsItem] = []
    seen_urls: set[str] = set()

    for entry in raw_news:
        if not isinstance(entry, dict):
            continue

        content = entry.get("content") if isinstance(entry.get("content"), dict) else None
        if content is not None:
            title = str(content.get("title") or "").strip()
            canonical = content.get("canonicalUrl")
            click_through = content.get("clickThroughUrl")
            url = ""
            if isinstance(canonical, dict) and canonical.get("url"):
                url = str(canonical["url"]).strip()
            elif isinstance(click_through, dict) and click_through.get("url"):
                url = str(click_through["url"]).strip()

            provider = content.get("provider")
            publisher = (
                str(provider.get("displayName")).strip()
                if isinstance(provider, dict) and provider.get("displayName")
                else None
            )
            raw_pub_time: Any = content.get("pubDate") or content.get("displayTime")
        else:
            title = str(entry.get("title") or "").strip()
            url = str(entry.get("link") or entry.get("url") or "").strip()
            publisher = str(entry.get("publisher") or "").strip() or None
            raw_pub_time = entry.get("providerPublishTime")

        if not title or not url.startswith(("http://", "https://")):
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)

        published_at_et = normalize_to_et_date(raw_pub_time)
        published_timestamp = _normalize_to_et_iso(raw_pub_time)

        items.append(
            TickerNewsItem(
                title=title,
                url=url,
                publisher=publisher,
                published_at_et=published_at_et,
                published_timestamp=published_timestamp,
            )
        )
        if len(items) >= max_items:
            break

    return items


def _get_cached_chart_response(ticker: str) -> ChartResponse | None:
    """60초 TTL 인메모리 캐시에서 최신 차트 응답을 조회한다(Stage 1 -> Stage 2 중복 호출 방지)."""
    now = time.monotonic()
    with _CHART_CACHE_LOCK:
        entry = _CHART_CACHE.get(ticker)
        if entry is None:
            return None
        cached_at, response = entry
        if (now - cached_at) > CHART_CACHE_TTL_SEC:
            _CHART_CACHE.pop(ticker, None)
            return None
        return response.model_copy(deep=True)


def _set_cached_chart_response(ticker: str, response: ChartResponse) -> None:
    """성공한 ChartResponse만 60초 TTL 캐시에 저장한다(에러는 캐싱하지 않음)."""
    now = time.monotonic()
    with _CHART_CACHE_LOCK:
        expired = [k for k, (ts, _) in _CHART_CACHE.items() if (now - ts) > CHART_CACHE_TTL_SEC]
        for k in expired:
            _CHART_CACHE.pop(k, None)
        if len(_CHART_CACHE) >= CHART_CACHE_MAX_SIZE and ticker not in _CHART_CACHE:
            oldest_key = min(_CHART_CACHE.items(), key=lambda item: item[1][0])[0]
            _CHART_CACHE.pop(oldest_key, None)
        _CHART_CACHE[ticker] = (now, response.model_copy(deep=True))


def fetch_chart_data(raw_ticker: str, *, use_cache: bool = True) -> ChartResponse:
    """Step 0 Gatekeeper 및 Step 1 정량·뉴스 수집 통합 진입점 (60초 TTL 캐시 지원)."""
    ticker = normalize_and_prevalidate_ticker(raw_ticker)
    if use_cache:
        cached = _get_cached_chart_response(ticker)
        if cached is not None:
            return cached

    ticker_obj, history_df, info = validate_us_equity_and_fetch_history(ticker)
    ohlcv = _extract_ohlcv(history_df)
    if len(ohlcv) < MIN_TRADING_DAYS:
        msg = f"유효한 일봉 거래일이 {MIN_TRADING_DAYS}일 미만입니다 ({len(ohlcv)}일): {ticker}"
        logger.warning(format_log_error("yfinance_tool", "InvalidTickerError", msg))
        raise InvalidTickerError(msg, ticker=ticker)

    quant_snapshot = _extract_quant_snapshot(ticker_obj, info, ohlcv)
    ticker_news = _extract_ticker_news(ticker_obj)
    response = ChartResponse(
        ticker=ticker,
        ohlcv=ohlcv,
        quant_snapshot=quant_snapshot,
        ticker_news=ticker_news,
    )
    if use_cache:
        _set_cached_chart_response(ticker, response)
    return response


def _build_fallback_trending_response(top_n: int = 10) -> TrendingResponse:
    """스크리너 조회 실패 시 합성 수치(0 등) 없이 기본 미국 주요 종목 목록만 반환한다."""
    limit = max(1, top_n)
    return TrendingResponse(
        source="fallback",
        items=[
            TrendingTickerItem(
                symbol=symbol,
                name=name,
                weekly_volume=None,
                change_pct=None,
            )
            for symbol, name in FALLBACK_TRENDING_TICKERS[:limit]
        ],
        cached_at=None,
    )


def _extract_download_slice(df: pd.DataFrame, symbol: str, multi_symbol: bool) -> pd.DataFrame | None:
    """yf.download 결과 DataFrame에서 단일 종목 슬라이스를 안전하게 추출한다."""
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        level0 = df.columns.get_level_values(0)
        if symbol in level0:
            sub = df[symbol]
            return sub if isinstance(sub, pd.DataFrame) else None
        level1 = df.columns.get_level_values(1) if df.columns.nlevels > 1 else []
        if symbol in level1:
            sub = df.xs(symbol, axis=1, level=1)
            return sub if isinstance(sub, pd.DataFrame) else None
        return None
    if not multi_symbol:
        return df
    return None


def fetch_trending_tickers(top_n: int = 10, *, use_cache: bool = True) -> TrendingResponse:
    """yf.screen('most_actives') + 최근 5거래일 거래량 합산 상위 Top N 미국 개별 주식을 반환한다(1시간 캐시)."""
    global _TRENDING_CACHE
    limit = max(1, min(int(top_n), 20))
    now_mono = time.monotonic()

    if use_cache:
        with _TRENDING_CACHE_LOCK:
            if _TRENDING_CACHE is not None:
                cached_at_mono, cached_resp = _TRENDING_CACHE
                if (now_mono - cached_at_mono) <= TRENDING_CACHE_TTL_SEC:
                    copied = cached_resp.model_copy(deep=True)
                    copied.items = copied.items[:limit]
                    return copied

    try:
        raw_screen = yf.screen("most_actives", count=TRENDING_SCREENER_COUNT)
        raw_quotes = raw_screen.get("quotes", []) if isinstance(raw_screen, dict) else []
        if not isinstance(raw_quotes, list) or not raw_quotes:
            raise DataFetchError("most_actives 스크리너 응답이 비어 있습니다.")

        candidates: list[tuple[str, dict[str, Any]]] = []
        seen_symbols: set[str] = set()
        now_ms = time.time() * 1000.0
        min_listing_age_ms = 32.0 * 86400.0 * 1000.0

        for quote in raw_quotes:
            if not isinstance(quote, dict):
                continue
            qtype = str(quote.get("quoteType") or "").strip().upper()
            exchange = str(quote.get("exchange") or "").strip().upper()
            if qtype not in ALLOWED_QUOTE_TYPES or exchange not in ALLOWED_US_EXCHANGES:
                continue

            raw_sym = str(quote.get("symbol") or "").strip().upper()
            if not raw_sym:
                continue
            try:
                sym = normalize_and_prevalidate_ticker(raw_sym)
            except InvalidTickerError:
                continue

            if sym in seen_symbols:
                continue

            first_trade_ms = _safe_float(quote.get("firstTradeDateMilliseconds"))
            if first_trade_ms is not None and (now_ms - first_trade_ms) < min_listing_age_ms:
                continue

            seen_symbols.add(sym)
            candidates.append((sym, quote))
            if len(candidates) >= TRENDING_MAX_CANDIDATES:
                break

        if not candidates:
            raise DataFetchError("most_actives 스크리너에서 조건을 충족하는 미국 상장 개별 주식이 없습니다.")

        symbols = [sym for sym, _ in candidates]
        history_df = yf.download(
            symbols,
            period="5d",
            interval="1d",
            auto_adjust=False,
            group_by="ticker",
            progress=False,
            threads=True,
        )
        if history_df is None or not isinstance(history_df, pd.DataFrame) or history_df.empty:
            raise DataFetchError("최근 5거래일 거래량 일봉 다운로드 결과가 비어 있습니다.")

        ranked: list[TrendingTickerItem] = []
        multi_symbol = len(symbols) > 1
        for sym, quote in candidates:
            sub = _extract_download_slice(history_df, sym, multi_symbol)
            if sub is None or sub.empty or "Volume" not in sub.columns:
                continue
            vols = pd.to_numeric(sub["Volume"], errors="coerce").dropna()
            if vols.empty:
                continue
            weekly_vol = int(round(float(vols.tail(5).sum())))
            if weekly_vol <= 0:
                continue

            chg = _safe_float(quote.get("regularMarketChangePercent"))
            if chg is None and "Close" in sub.columns:
                closes = pd.to_numeric(sub["Close"], errors="coerce").dropna()
                if len(closes) >= 2 and float(closes.iloc[-2]) != 0.0:
                    chg = ((float(closes.iloc[-1]) - float(closes.iloc[-2])) / float(closes.iloc[-2])) * 100.0
            change_pct = round(chg, 2) if chg is not None else None

            display_name = str(
                quote.get("shortName") or quote.get("longName") or quote.get("displayName") or sym
            ).strip()
            ranked.append(
                TrendingTickerItem(
                    symbol=sym,
                    name=display_name or sym,
                    weekly_volume=weekly_vol,
                    change_pct=change_pct,
                )
            )

        if not ranked:
            raise DataFetchError("최근 5거래일 거래량을 합산할 수 있는 유효 종목이 없습니다.")

        ranked.sort(key=lambda item: (item.weekly_volume or 0), reverse=True)
        resp = TrendingResponse(
            source="screener",
            items=ranked[:limit],
            cached_at=datetime.now(timezone.utc).isoformat(),
        )
        if use_cache:
            with _TRENDING_CACHE_LOCK:
                _TRENDING_CACHE = (time.monotonic(), resp.model_copy(deep=True))
        return resp
    except Exception as exc:
        logger.error(
            format_log_error(
                "yfinance_tool",
                "TrendingFetchError",
                f"거래량 상위 Top {limit} 조회 실패: {type(exc).__name__}: {exc}",
            )
        )
        return _build_fallback_trending_response(limit)


def extract_chart_window_context(
    ohlcv: Sequence[OHLCVBar],
    *,
    analysis_trading_days: int = TARGET_TRADING_DAYS,
    min_abs_return_pct: float = INFLECTION_MIN_ABS_RETURN_PCT,
    min_volume_ratio: float = INFLECTION_MIN_VOLUME_RATIO,
    max_dates: int = INFLECTION_MAX_DATES,
) -> ChartWindowContext:
    """최근 60거래일 OHLCV에서 AI 분석 시작/종료일 및 주요 변곡점 날짜(최대 3개)를 추출한다.

    - 차트 축소 표시를 위해 ohlcv에 2년치 일봉이 들어 있어도, AI 검색 기간과 변곡점은
      최근 analysis_trading_days(기본 60거래일) 구간을 기준으로 계산한다.
    - 일간 등락률 절대값(|%|) >= min_abs_return_pct (기본 3.5%) 또는
      직전 최대 20거래일(최소 5거래일 확보 시) 평균 대비 거래량 배수 >= min_volume_ratio (기본 1.8x)
      조건 중 하나 이상을 충족하는 거래일만 변곡점 후보로 선별한다.
    - 유의미한 변동이 없는 횡보 구간이면 inflection_dates는 빈 리스트([])를 반환한다.
    """
    if not ohlcv:
        return ChartWindowContext(chart_start_date=None, chart_end_date=None, inflection_dates=[])

    all_sorted = sorted(ohlcv, key=lambda b: b.time)
    sorted_bars = all_sorted[-analysis_trading_days:] if analysis_trading_days > 0 else all_sorted
    chart_start_date = sorted_bars[0].time
    chart_end_date = sorted_bars[-1].time

    if len(sorted_bars) < 2 or max_dates <= 0:
        return ChartWindowContext(
            chart_start_date=chart_start_date,
            chart_end_date=chart_end_date,
            inflection_dates=[],
        )

    candidates: list[tuple[float, str]] = []
    for idx in range(1, len(sorted_bars)):
        curr = sorted_bars[idx]
        prev = sorted_bars[idx - 1]

        abs_return_pct: float | None = None
        if prev.close > 0:
            abs_return_pct = abs((curr.close - prev.close) / prev.close) * 100.0

        vol_ratio: float | None = None
        if idx >= INFLECTION_MIN_PRIOR_DAYS_FOR_VOLUME:
            prior_bars = sorted_bars[max(0, idx - 20) : idx]
            prior_vols = [b.volume for b in prior_bars if b.volume >= 0]
            if prior_vols:
                avg_vol = sum(prior_vols) / len(prior_vols)
                if avg_vol > 0:
                    vol_ratio = curr.volume / avg_vol

        meets_return = abs_return_pct is not None and abs_return_pct >= min_abs_return_pct
        meets_volume = vol_ratio is not None and vol_ratio >= min_volume_ratio
        if not (meets_return or meets_volume):
            continue

        score = (
            (abs_return_pct / min_abs_return_pct) if abs_return_pct is not None and min_abs_return_pct > 0 else 0.0
        ) + (
            (vol_ratio / min_volume_ratio) if vol_ratio is not None and min_volume_ratio > 0 else 0.0
        )
        candidates.append((score, curr.time))

    if not candidates:
        return ChartWindowContext(
            chart_start_date=chart_start_date,
            chart_end_date=chart_end_date,
            inflection_dates=[],
        )

    top_dates = sorted(
        date_str
        for _score, date_str in sorted(candidates, key=lambda item: (-item[0], item[1]))[:max_dates]
    )
    return ChartWindowContext(
        chart_start_date=chart_start_date,
        chart_end_date=chart_end_date,
        inflection_dates=top_dates,
    )


def _normalize_to_et_iso(raw_date: str | datetime | int | float | None) -> str | None:
    """입력 타임스탬프를 America/New_York ISO-8601 문자열로 변환한다(날짜 전용/실패 시 None)."""
    if raw_date is None or isinstance(raw_date, bool):
        return None
    if isinstance(raw_date, (int, float)):
        if not math.isfinite(raw_date):
            return None
        try:
            dt = datetime.fromtimestamp(float(raw_date), tz=timezone.utc).astimezone(ET_ZONE)
            return dt.isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw_date, datetime):
        dt = raw_date.replace(tzinfo=ET_ZONE) if raw_date.tzinfo is None else raw_date.astimezone(ET_ZONE)
        return dt.isoformat()
    if isinstance(raw_date, str):
        cleaned = raw_date.strip()
        if not cleaned or ISO_DATE_ONLY_RE.match(cleaned):
            return None
        try:
            iso_str = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
            dt = datetime.fromisoformat(iso_str)
            dt_et = dt.replace(tzinfo=ET_ZONE) if dt.tzinfo is None else dt.astimezone(ET_ZONE)
            return dt_et.isoformat()
        except ValueError:
            return None
    return None


def normalize_to_et_date(raw_date: str | datetime | date | int | float | None) -> str | None:
    """날짜·타임스탬프를 미국 동부시간(ET, America/New_York) 기준 'YYYY-MM-DD'로 정규화한다.

    - 실제 비자정 타임스탬프(Z 또는 ±HH:MM 포함)는 ET 기준 날짜로 변환한다.
    - 자정 UTC('T00:00:00Z'), 타임존 없는 'YYYY-MM-DDTHH:MM:SS', 'YYYY-MM-DD (ET)',
      'YYYY.MM.DD', 'YYYY/MM/DD' 선두 패턴은 날짜 역전 없이 앞 10자리 날짜를 추출·검증한다.
    - 파싱 불가 문자열 또는 유효하지 않은 달력 날짜(예: 2026-02-30)는 None을 반환한다.
    """
    if raw_date is None or isinstance(raw_date, bool):
        return None

    if isinstance(raw_date, (int, float)):
        if not math.isfinite(raw_date):
            return None
        try:
            return datetime.fromtimestamp(float(raw_date), tz=timezone.utc).astimezone(ET_ZONE).strftime(
                "%Y-%m-%d"
            )
        except (OverflowError, OSError, ValueError):
            return None

    if isinstance(raw_date, datetime):
        dt = raw_date.replace(tzinfo=ET_ZONE) if raw_date.tzinfo is None else raw_date.astimezone(ET_ZONE)
        return dt.strftime("%Y-%m-%d")

    if isinstance(raw_date, date):
        return raw_date.strftime("%Y-%m-%d")

    if isinstance(raw_date, str):
        cleaned = raw_date.strip()
        if not cleaned or cleaned.lower() in INVALID_DATE_TOKENS:
            return None

        tz_match = EXPLICIT_TZ_TIMESTAMP_RE.match(cleaned)
        if tz_match is not None:
            hh, mm, ss = tz_match.group(1), tz_match.group(2), tz_match.group(3) or "00"
            if (hh, mm, ss) != ("00", "00", "00"):
                try:
                    iso_str = cleaned[:-1] + "+00:00" if cleaned.upper().endswith("Z") else cleaned
                    dt = datetime.fromisoformat(iso_str)
                    return dt.astimezone(ET_ZONE).strftime("%Y-%m-%d")
                except ValueError:
                    return None

        leading_match = LEADING_DATE_RE.match(cleaned)
        if leading_match is not None:
            candidate = f"{leading_match.group(1)}-{leading_match.group(2)}-{leading_match.group(3)}"
            try:
                return date.fromisoformat(candidate).strftime("%Y-%m-%d")
            except ValueError:
                return None

        try:
            iso_str = cleaned[:-1] + "+00:00" if cleaned.upper().endswith("Z") else cleaned
            dt = datetime.fromisoformat(iso_str)
            dt_et = dt.replace(tzinfo=ET_ZONE) if dt.tzinfo is None else dt.astimezone(ET_ZONE)
            return dt_et.strftime("%Y-%m-%d")
        except ValueError:
            return None

    return None


def snap_events_to_trading_days(
    events: Sequence[RawEventInput],
    ohlcv: Sequence[OHLCVBar],
) -> SnapEventsResult:
    """순수 Python 비거래일 날짜 보정기 (ZoneInfo('America/New_York') 기준).

    - 검증된 http(s) URL 미보유(정량/상시 리스크 등) -> 차트 마커 제외, unmapped_evidences (reason='UNDATED')
    - 날짜 미확인 -> unmapped_evidences (reason='UNDATED')
    - original_date < ohlcv[0].time -> 첫 거래일 억지 스냅 금지, unmapped_evidences (reason='OUT_OF_CHART_RANGE')
    - original_date > ohlcv[-1].time -> 직후 거래일 미도래, unmapped_evidences (reason='FUTURE_NON_TRADING_DAY')
    - 차트 범위 내 주말·공휴일 -> 직후 거래일(snapped_date)로 보정, is_non_trading_day=True, original_date·non_trading_note 유지
    - 반환 chart_events는 snapped_date 오름차순 정렬 및 고유 event_id 부여를 보장한다.
    """
    trading_dates = sorted({bar.time for bar in ohlcv})

    staged_chart: list[tuple[str, str, bool, str | None, RawEventInput, str]] = []
    unmapped: list[UnmappedEvidence] = []

    for event in events:
        et_date = normalize_to_et_date(event.original_date)
        clean_url = event.url.strip() if isinstance(event.url, str) else ""
        has_valid_http_url = clean_url.startswith(("http://", "https://"))

        if not has_valid_http_url:
            unmapped.append(
                UnmappedEvidence(
                    event_id=f"unm-{len(unmapped) + 1}",
                    reason="UNDATED",
                    original_date=et_date,
                    event_type=event.event_type,
                    label=event.label,
                    url=None,
                    note="특정 발생일 또는 외부 검증 출처 링크가 없는 정량·상시 점검 항목으로 차트 마커에서 제외되었습니다.",
                )
            )
            continue

        if et_date is None or not trading_dates:
            unmapped.append(
                UnmappedEvidence(
                    event_id=f"unm-{len(unmapped) + 1}",
                    reason="UNDATED",
                    original_date=et_date,
                    event_type=event.event_type,
                    label=event.label,
                    url=clean_url,
                    note="발생일 미확인으로 차트 마커 매핑 제외"
                    if et_date is None
                    else "차트 거래일 데이터 부재로 매핑 제외",
                )
            )
            continue

        if et_date < trading_dates[0]:
            unmapped.append(
                UnmappedEvidence(
                    event_id=f"unm-{len(unmapped) + 1}",
                    reason="OUT_OF_CHART_RANGE",
                    original_date=et_date,
                    event_type=event.event_type,
                    label=event.label,
                    url=clean_url,
                    note=f"차트 시작일({trading_dates[0]}) 이전 과거 이벤트 (첫 거래일 스냅 금지)",
                )
            )
            continue

        if et_date > trading_dates[-1]:
            unmapped.append(
                UnmappedEvidence(
                    event_id=f"unm-{len(unmapped) + 1}",
                    reason="FUTURE_NON_TRADING_DAY",
                    original_date=et_date,
                    event_type=event.event_type,
                    label=event.label,
                    url=clean_url,
                    note=f"차트 마지막 거래일({trading_dates[-1]}) 이후 발생 (직후 거래일 미도래)",
                )
            )
            continue

        idx = bisect_left(trading_dates, et_date)
        snapped = trading_dates[idx]
        if snapped == et_date:
            staged_chart.append((snapped, et_date, False, None, event, clean_url))
        else:
            staged_chart.append((snapped, et_date, True, NON_TRADING_NOTE, event, clean_url))

    staged_chart.sort(key=lambda item: (item[0], item[1], item[4].label, item[5]))

    chart_events = [
        ChartEvent(
            event_id=f"evt-{index}",
            snapped_date=snapped,
            original_date=orig,
            is_non_trading_day=is_non_trading,
            non_trading_note=note,
            event_type=ev.event_type,
            label=ev.label,
            url=clean_url,
        )
        for index, (snapped, orig, is_non_trading, note, ev, clean_url) in enumerate(staged_chart, start=1)
    ]

    return SnapEventsResult(
        chart_events=chart_events,
        unmapped_evidences=unmapped,
    )
