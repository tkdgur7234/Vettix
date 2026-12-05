"""BigQuery 에이전트 성능 및 재조사 지표 집계 라우터 (GET /api/v1/metrics)."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse
from google.auth.exceptions import DefaultCredentialsError, RefreshError

from backend.app.db.repository import (
    BQ_AUTH_EXPIRED_CODE,
    BQ_AUTH_EXPIRED_MESSAGE,
    BigQueryRepository,
    is_bq_auth_error,
)
from backend.app.exceptions import MetricsQueryError, VettixError, format_log_error
from backend.app.schemas import ErrorResponse, MetricsResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["metrics"])


def _fetch_metrics_sync(days_window: int) -> MetricsResponse:
    """요청 시점에 BigQueryRepository를 지연 초기화하고 동기 집계 쿼리를 실행한다."""
    repo = BigQueryRepository()
    return repo.get_metrics(days_window=days_window)


@router.get(
    "/metrics",
    response_model=MetricsResponse,
    responses={
        500: {"model": ErrorResponse, "description": "BigQuery 메트릭 집계 조회 실패"},
        503: {"model": ErrorResponse, "description": "BigQuery 인증 토큰 만료 (BQ_AUTH_EXPIRED)"},
    },
)
async def get_metrics(
    days_window: int = Query(
        default=30,
        ge=1,
        le=365,
        description="최근 집계 기간(일)",
    ),
) -> MetricsResponse | JSONResponse:
    """BigQuery agent_logs 및 stock_audits 집계 지표를 비동기 격리 조회한다."""
    try:
        return await asyncio.to_thread(_fetch_metrics_sync, days_window)
    except (RefreshError, DefaultCredentialsError) as exc:
        err_label = "RefreshError" if isinstance(exc, RefreshError) else type(exc).__name__
        logger.error(format_log_error("repository", err_label, f"메트릭 라우터 인증 오류: {exc}"))
        return JSONResponse(
            status_code=503,
            content={"code": BQ_AUTH_EXPIRED_CODE, "message": BQ_AUTH_EXPIRED_MESSAGE},
        )
    except VettixError as exc:
        logger.error(format_log_error("metrics", exc.code, exc.message))
        return JSONResponse(status_code=exc.http_status, content=exc.to_error_payload())
    except Exception as exc:
        if is_bq_auth_error(exc):
            logger.error(format_log_error("repository", "RefreshError", f"메트릭 라우터 인증 오류: {exc}"))
            return JSONResponse(
                status_code=503,
                content={"code": BQ_AUTH_EXPIRED_CODE, "message": BQ_AUTH_EXPIRED_MESSAGE},
            )
        logger.exception(
            format_log_error(
                "metrics",
                "MetricsQueryError",
                f"메트릭 조회 중 예기치 못한 오류: {type(exc).__name__}: {exc}",
            )
        )
        err = MetricsQueryError(f"메트릭 조회 중 예기치 못한 오류가 발생했습니다: {type(exc).__name__}: {exc}")
        return JSONResponse(status_code=err.http_status, content=err.to_error_payload())
