"""2단계 멀티 에이전트 분석 SSE 스트리밍 라우터 (GET /api/v1/analyze/stream)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse

from backend.app.agents.orchestrator import analyze_ticker_stream, format_sse_frame
from backend.app.exceptions import InvalidTickerError, VettixError, format_log_error

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["analysis"])

SSE_RESPONSE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


@router.get("/analyze/stream")
async def stream_analysis(
    ticker: str = Query(
        default="",
        description="분석 대상 미국 상장 주식 티커 (NYSE/NASDAQ)",
    ),
    mode: str = Query(
        default="default",
        description="분석 실행 모드 (default: 24시간 캐시 우선 | append: 누적 심화 탐색 | refresh: 캐시 무시 재분석)",
    ),
    start_date: str | None = Query(
        default=None,
        description="구간 집중 탐색 시작일 (YYYY-MM-DD, 최근 60거래일 범위 내)",
    ),
    end_date: str | None = Query(
        default=None,
        description="구간 집중 탐색 종료일 (YYYY-MM-DD, 최근 60거래일 범위 내)",
    ),
) -> StreamingResponse:
    """브라우저 EventSource 호환 SSE 스트리밍으로 멀티 에이전트 분석을 실시간 전송한다.

    InvalidTickerError 및 파라미터 오류를 포함한 모든 예외 시 HTTP 200 스트림 내에서
    event: error({"code", "message"})를 전송한 뒤 안전 종료한다.
    """

    async def event_generator() -> AsyncGenerator[str, None]:
        try:
            async for event_obj in analyze_ticker_stream(
                ticker,
                mode=mode,
                start_date=start_date,
                end_date=end_date,
            ):
                event_name = str(event_obj.get("event", "progress"))
                raw_data = event_obj.get("data")
                payload = raw_data if isinstance(raw_data, dict) else {"message": str(raw_data)}
                yield format_sse_frame(event_name, payload)
        except asyncio.CancelledError:
            logger.info(
                format_log_error(
                    "analysis",
                    "CancelledError",
                    f"SSE 클라이언트 연결 종료로 분석 스트림 중단 (ticker={ticker})",
                )
            )
            raise
        except InvalidTickerError as exc:
            logger.warning(format_log_error("analysis", exc, f"ticker={ticker} {exc.message}"))
            yield format_sse_frame("error", exc.to_error_payload())
        except VettixError as exc:
            logger.error(format_log_error("analysis", exc, f"ticker={ticker} {exc.message}"))
            yield format_sse_frame("error", exc.to_error_payload())
        except Exception as exc:
            logger.exception(
                format_log_error(
                    "analysis",
                    exc,
                    f"ticker={ticker} SSE 스트림 전송 중 예기치 못한 오류: {exc}",
                )
            )
            yield format_sse_frame(
                "error",
                {
                    "code": "STREAM_ERROR",
                    "message": f"실시간 분석 스트림 전송 중 오류가 발생했습니다: {type(exc).__name__}: {exc}",
                },
            )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers=SSE_RESPONSE_HEADERS,
    )
