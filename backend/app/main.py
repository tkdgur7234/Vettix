"""Vettix FastAPI 단일 서비스 진입점 (API + frontend/index.html 정적 서빙 통합)."""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from backend.app.config import PROJECT_ROOT
from backend.app.exceptions import VettixError, format_log_error
from backend.app.routers import analysis, chart, metrics

if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

logger = logging.getLogger(__name__)

FRONTEND_INDEX_PATH: Path = PROJECT_ROOT / "frontend" / "index.html"

app = FastAPI(
    title="Vettix",
    description="미국 주식(NYSE/NASDAQ) 급등·이상 거래량 종목 재료 팩트체크 및 리스크 감사 멀티 에이전트 웹 서비스",
    version="1.0.0",
)


@app.exception_handler(VettixError)
async def vettix_error_handler(_request: Request, exc: VettixError) -> JSONResponse:
    """Vettix 커스텀 예외 전역 핸들러."""
    log_msg = format_log_error("main", exc, exc.message)
    if exc.http_status >= 500:
        logger.error(log_msg)
    else:
        logger.warning(log_msg)
    return JSONResponse(status_code=exc.http_status, content=exc.to_error_payload())


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, exc: Exception) -> JSONResponse:
    """미처리 예외 전역 핸들러 (표준 에러 JSON 반환 및 로깅)."""
    logger.exception(
        format_log_error("main", exc, f"처리되지 않은 서버 예외: {type(exc).__name__}: {exc}")
    )
    return JSONResponse(
        status_code=500,
        content={
            "code": "INTERNAL_SERVER_ERROR",
            "message": "서버 내부 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
        },
    )


app.include_router(chart.router)
app.include_router(analysis.router)
app.include_router(metrics.router)


@app.get("/", include_in_schema=False, response_model=None)
async def serve_frontend_index() -> Response:
    """단일 정적 웹 UI(frontend/index.html)를 서빙한다."""
    if not FRONTEND_INDEX_PATH.is_file():
        detail = f"정적 프론트엔드 파일을 찾을 수 없습니다: {FRONTEND_INDEX_PATH}"
        logger.error(format_log_error("main", "FileNotFoundError", detail))
        return JSONResponse(
            status_code=500,
            content={
                "code": "FRONTEND_NOT_FOUND",
                "message": "프론트엔드 UI 파일을 찾을 수 없습니다.",
            },
        )
    return FileResponse(
        path=FRONTEND_INDEX_PATH,
        media_type="text/html; charset=utf-8",
    )
