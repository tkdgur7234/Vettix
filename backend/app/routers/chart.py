"""1단계 즉시 응답 차트·정량 스냅샷 라우터 (GET /api/v1/chart/{ticker})."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from backend.app.exceptions import (
    DataFetchError,
    InvalidTickerError,
    VettixError,
    format_log_error,
)
from backend.app.schemas import ChartResponse, ErrorResponse, TrendingResponse
from backend.app.services.yfinance_tool import (
    _build_fallback_trending_response,
    fetch_chart_data,
    fetch_trending_tickers,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["chart"])


@router.get(
    "/chart/trending",
    response_model=TrendingResponse,
)
async def get_trending_tickers() -> TrendingResponse:
    """미국 상장 개별 주식(NYSE/NASDAQ) 최근 5거래일 거래량 상위 Top 10을 반환한다."""
    try:
        return await asyncio.to_thread(fetch_trending_tickers)
    except Exception as exc:
        logger.error(
            format_log_error(
                "chart",
                "TrendingFetchError",
                f"거래량 상위 티커 엔드포인트 예외: {type(exc).__name__}: {exc}",
            )
        )
        return _build_fallback_trending_response()


@router.get(
    "/chart/{ticker}",
    response_model=ChartResponse,
    responses={
        400: {"model": ErrorResponse, "description": "유효하지 않은 미국 주식 티커 (INVALID_TICKER)"},
        502: {"model": ErrorResponse, "description": "정량 데이터 외부 조회 실패 (DATA_FETCH_ERROR)"},
    },
)
async def get_chart_data(ticker: str) -> ChartResponse | JSONResponse:
    """동기 yfinance 수집을 asyncio.to_thread로 격리 실행하여 1단계 차트·정량 지표를 반환한다."""
    try:
        return await asyncio.to_thread(fetch_chart_data, ticker)
    except InvalidTickerError as exc:
        logger.warning(format_log_error("chart", exc, f"ticker={ticker} {exc.message}"))
        return JSONResponse(status_code=400, content=exc.to_error_payload())
    except VettixError as exc:
        logger.error(format_log_error("chart", exc, f"ticker={ticker} {exc.message}"))
        return JSONResponse(status_code=exc.http_status, content=exc.to_error_payload())
    except Exception as exc:
        logger.exception(
            format_log_error(
                "chart",
                exc,
                f"ticker={ticker} 차트 조회 중 예기치 못한 오류: {exc}",
            )
        )
        err = DataFetchError(f"주가 차트 조회 중 예기치 못한 오류가 발생했습니다: {type(exc).__name__}: {exc}")
        return JSONResponse(status_code=err.http_status, content=err.to_error_payload())
