"""BigQuery Append-Only 적재 및 파라미터화 쿼리 조회 저장소.

모든 함수는 순수 동기 함수이며, FastAPI async def 및 오케스트레이터 내부에서
await asyncio.to_thread(...)로 호출한다.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from google.auth.exceptions import DefaultCredentialsError, RefreshError
from google.cloud import bigquery

from backend.app.config import Settings, get_settings
from backend.app.db.bq_client import (
    AGENT_LOGS_TABLE,
    STOCK_AUDITS_TABLE,
    create_bq_client,
    ensure_dataset_and_tables,
    validate_bq_identifiers,
)
from backend.app.exceptions import MetricsQueryError, VettixError, format_log_error
from backend.app.schemas import MetricsResponse

logger = logging.getLogger(__name__)

BQ_AUTH_EXPIRED_CODE = "BQ_AUTH_EXPIRED"
BQ_AUTH_EXPIRED_MESSAGE = (
    "BigQuery 인증 토큰이 만료되었습니다. 로컬 환경에서는 'gcloud auth application-default login' 실행 후 서버를 재시작하세요."
)


def is_bq_auth_error(exc: BaseException) -> bool:
    """예외 또는 예외 체인에 google.auth RefreshError / DefaultCredentialsError가 포함되었는지 확인한다."""
    visited: set[int] = set()
    curr: BaseException | None = exc
    while curr is not None and id(curr) not in visited:
        visited.add(id(curr))
        if isinstance(curr, (RefreshError, DefaultCredentialsError)):
            return True
        curr = curr.__cause__ or curr.__context__
    return False


def _log_bq_auth_error(context: str, exc: BaseException) -> None:
    """BigQuery 인증 만료/누락 오류를 RULES.md 표준 형식 '[repository] [RefreshError] [...]'으로 로깅한다."""
    err_label = "RefreshError" if isinstance(exc, RefreshError) else type(exc).__name__
    logger.error(
        format_log_error(
            "repository",
            err_label,
            f"{context}: {type(exc).__name__}: {exc}",
        )
    )


@dataclass(frozen=True)
class AgentLogRecord:
    """agent_logs 테이블 Append-Only 적재 레코드."""

    analysis_id: str
    ticker: str
    agent_name: str
    model_version: str
    latency_ms: int
    token_count: int | None
    retry_count: int
    json_valid: bool
    error_message: str | None = None
    created_at: str | None = None


@dataclass(frozen=True)
class StoredAuditRecord:
    """stock_audits 테이블에서 조회한 저장 분석 레코드."""

    analysis_id: str
    ticker: str
    peak_date: str | None
    risk_level: str
    reinvestigated: bool
    report_json: str
    created_at_iso: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _format_bq_timestamp_iso(value: Any) -> str:
    """BigQuery TIMESTAMP/문자열 값을 UTC ISO-8601 문자열로 정규화한다."""
    if isinstance(value, datetime):
        dt = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
        return dt.isoformat()
    if value is not None:
        cleaned = str(value).strip()
        if cleaned:
            return cleaned
    return _utc_now_iso()


class BigQueryRepository:
    """BigQuery stock_audits / agent_logs Append-Only 저장소."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        validate_bq_identifiers(self._settings.gcp_project_id, self._settings.bq_dataset)
        self._client: bigquery.Client | None = None
        self._stock_audits_table_id = (
            f"{self._settings.gcp_project_id}.{self._settings.bq_dataset}.{STOCK_AUDITS_TABLE}"
        )
        self._agent_logs_table_id = (
            f"{self._settings.gcp_project_id}.{self._settings.bq_dataset}.{AGENT_LOGS_TABLE}"
        )
        self._initialized = False

    def _ensure_ready(self) -> bigquery.Client:
        """지연 초기화: BigQuery 클라이언트 생성 및 테이블 DDL 보장."""
        if self._client is None:
            self._client = create_bq_client(self._settings)
        if not self._initialized:
            ensure_dataset_and_tables(self._client, self._settings)
            self._initialized = True
        return self._client

    def insert_stock_audit(
        self,
        *,
        analysis_id: str,
        ticker: str,
        peak_date: str | None,
        risk_level: str,
        reinvestigated: bool,
        report_json: str,
        created_at: str | None = None,
    ) -> bool:
        """stock_audits 테이블에 분석 결과를 Append-Only INSERT한다.

        실패 시 '[repository] [BigQueryInsertError] [상세내용]' 로깅 후 False를 반환하며
        최종 리포트 반환 흐름을 중단하지 않는다.
        """
        row = {
            "analysis_id": analysis_id,
            "ticker": ticker,
            "peak_date": peak_date,
            "risk_level": risk_level,
            "reinvestigated": bool(reinvestigated),
            "report_json": report_json,
            "created_at": created_at or _utc_now_iso(),
        }
        try:
            client = self._ensure_ready()
            errors = client.insert_rows_json(self._stock_audits_table_id, [row])
            if errors:
                logger.error(
                    format_log_error(
                        "repository",
                        "BigQueryInsertError",
                        f"table={self._stock_audits_table_id} errors={errors}",
                    )
                )
                return False
            return True
        except (RefreshError, DefaultCredentialsError) as exc:
            _log_bq_auth_error(f"table={self._stock_audits_table_id} insert_stock_audit", exc)
            return False
        except Exception as exc:
            if is_bq_auth_error(exc):
                _log_bq_auth_error(f"table={self._stock_audits_table_id} insert_stock_audit", exc)
                return False
            logger.error(
                format_log_error(
                    "repository",
                    "BigQueryInsertError",
                    f"table={self._stock_audits_table_id} {type(exc).__name__}: {exc}",
                )
            )
            return False

    def insert_agent_log(self, record: AgentLogRecord) -> bool:
        """agent_logs 테이블에 에이전트 실행 로그를 Append-Only INSERT한다."""
        row = {
            "analysis_id": record.analysis_id,
            "ticker": record.ticker,
            "agent_name": record.agent_name,
            "model_version": record.model_version,
            "latency_ms": int(record.latency_ms),
            "token_count": int(record.token_count) if record.token_count is not None else None,
            "retry_count": int(record.retry_count),
            "json_valid": bool(record.json_valid),
            "error_message": record.error_message,
            "created_at": record.created_at or _utc_now_iso(),
        }
        try:
            client = self._ensure_ready()
            errors = client.insert_rows_json(self._agent_logs_table_id, [row])
            if errors:
                logger.error(
                    format_log_error(
                        "repository",
                        "BigQueryInsertError",
                        f"table={self._agent_logs_table_id} errors={errors}",
                    )
                )
                return False
            return True
        except (RefreshError, DefaultCredentialsError) as exc:
            _log_bq_auth_error(f"table={self._agent_logs_table_id} insert_agent_log", exc)
            return False
        except Exception as exc:
            if is_bq_auth_error(exc):
                _log_bq_auth_error(f"table={self._agent_logs_table_id} insert_agent_log", exc)
                return False
            logger.error(
                format_log_error(
                    "repository",
                    "BigQueryInsertError",
                    f"table={self._agent_logs_table_id} {type(exc).__name__}: {exc}",
                )
            )
            return False

    def fetch_recent_audits_by_ticker(
        self,
        ticker: str,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """파라미터화 쿼리로 특정 티커의 최근 감사 이력을 조회한다."""
        query = f"""
            SELECT analysis_id, ticker, peak_date, risk_level, reinvestigated, report_json, created_at
            FROM `{self._stock_audits_table_id}`
            WHERE ticker = @ticker
            ORDER BY created_at DESC
            LIMIT @limit
        """
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("ticker", "STRING", ticker.strip().upper()),
                bigquery.ScalarQueryParameter("limit", "INT64", int(limit)),
            ]
        )
        try:
            client = self._ensure_ready()
            rows = client.query(
                query,
                job_config=job_config,
                location=self._settings.bq_location,
            ).result()
            return [dict(row.items()) for row in rows]
        except (RefreshError, DefaultCredentialsError) as exc:
            _log_bq_auth_error(f"최근 감사 이력 조회(ticker={ticker})", exc)
            raise VettixError(
                BQ_AUTH_EXPIRED_MESSAGE,
                code=BQ_AUTH_EXPIRED_CODE,
                http_status=503,
            ) from exc
        except Exception as exc:
            if is_bq_auth_error(exc):
                _log_bq_auth_error(f"최근 감사 이력 조회(ticker={ticker})", exc)
                raise VettixError(
                    BQ_AUTH_EXPIRED_MESSAGE,
                    code=BQ_AUTH_EXPIRED_CODE,
                    http_status=503,
                ) from exc
            logger.error(
                format_log_error(
                    "repository",
                    exc,
                    f"최근 감사 이력 조회 실패(ticker={ticker}): {exc}",
                )
            )
            raise MetricsQueryError(f"최근 감사 이력 조회 실패: {type(exc).__name__}: {exc}") from exc

    def fetch_latest_cached_audit(
        self,
        ticker: str,
        *,
        ttl_hours: int = 24,
    ) -> StoredAuditRecord | None:
        """파라미터화 쿼리로 특정 티커의 최근 N시간(기본 24시간) 이내 최신 캐시 결과를 조회한다."""
        normalized_ticker = ticker.strip().upper()
        query = f"""
            SELECT
                analysis_id,
                ticker,
                peak_date,
                risk_level,
                reinvestigated,
                report_json,
                created_at
            FROM `{self._stock_audits_table_id}`
            WHERE ticker = @ticker
              AND created_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @ttl_hours HOUR)
            ORDER BY created_at DESC
            LIMIT 1
        """
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("ticker", "STRING", normalized_ticker),
                bigquery.ScalarQueryParameter("ttl_hours", "INT64", int(ttl_hours)),
            ]
        )
        try:
            client = self._ensure_ready()
            rows = client.query(
                query,
                job_config=job_config,
                location=self._settings.bq_location,
            ).result()
            for row in rows:
                return StoredAuditRecord(
                    analysis_id=str(row["analysis_id"]),
                    ticker=str(row["ticker"]),
                    peak_date=str(row["peak_date"]) if row["peak_date"] is not None else None,
                    risk_level=str(row["risk_level"]),
                    reinvestigated=bool(row["reinvestigated"]),
                    report_json=str(row["report_json"]),
                    created_at_iso=_format_bq_timestamp_iso(row["created_at"]),
                )
            return None
        except (RefreshError, DefaultCredentialsError) as exc:
            _log_bq_auth_error(f"24시간 캐시 조회(ticker={normalized_ticker}, ttl_hours={ttl_hours})", exc)
            return None
        except Exception as exc:
            if is_bq_auth_error(exc):
                _log_bq_auth_error(f"24시간 캐시 조회(ticker={normalized_ticker}, ttl_hours={ttl_hours})", exc)
                return None
            logger.error(
                format_log_error(
                    "repository",
                    "BigQueryCacheReadError",
                    f"24시간 캐시 조회 실패(ticker={normalized_ticker}, ttl_hours={ttl_hours}): {type(exc).__name__}: {exc}",
                )
            )
            return None

    def fetch_latest_audit_by_ticker(self, ticker: str) -> StoredAuditRecord | None:
        """파라미터화 쿼리로 특정 티커의 가장 최근 누적 기준 스냅샷을 조회한다."""
        normalized_ticker = ticker.strip().upper()
        query = f"""
            SELECT
                analysis_id,
                ticker,
                peak_date,
                risk_level,
                reinvestigated,
                report_json,
                created_at
            FROM `{self._stock_audits_table_id}`
            WHERE ticker = @ticker
            ORDER BY created_at DESC
            LIMIT 1
        """
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("ticker", "STRING", normalized_ticker),
            ]
        )
        try:
            client = self._ensure_ready()
            rows = client.query(
                query,
                job_config=job_config,
                location=self._settings.bq_location,
            ).result()
            for row in rows:
                return StoredAuditRecord(
                    analysis_id=str(row["analysis_id"]),
                    ticker=str(row["ticker"]),
                    peak_date=str(row["peak_date"]) if row["peak_date"] is not None else None,
                    risk_level=str(row["risk_level"]),
                    reinvestigated=bool(row["reinvestigated"]),
                    report_json=str(row["report_json"]),
                    created_at_iso=_format_bq_timestamp_iso(row["created_at"]),
                )
            return None
        except (RefreshError, DefaultCredentialsError) as exc:
            _log_bq_auth_error(f"최신 누적 이력 조회(ticker={normalized_ticker})", exc)
            return None
        except Exception as exc:
            if is_bq_auth_error(exc):
                _log_bq_auth_error(f"최신 누적 이력 조회(ticker={normalized_ticker})", exc)
                return None
            logger.error(
                format_log_error(
                    "repository",
                    "BigQueryCacheReadError",
                    f"최신 누적 이력 조회 실패(ticker={normalized_ticker}): {type(exc).__name__}: {exc}",
                )
            )
            return None

    def get_metrics(self, *, days_window: int = 30) -> MetricsResponse:
        """agent_logs(지연 시간·JSON 파싱 성공률)와 stock_audits.reinvestigated(재조사 비율)를 별도 집계한다."""
        latency_query = f"""
            SELECT
                model_version,
                AVG(CAST(latency_ms AS FLOAT64)) AS avg_latency_ms
            FROM `{self._agent_logs_table_id}`
            WHERE created_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days_window DAY)
            GROUP BY model_version
        """
        json_valid_query = f"""
            SELECT
                AVG(CASE WHEN json_valid THEN 1.0 ELSE 0.0 END) AS json_valid_rate
            FROM `{self._agent_logs_table_id}`
            WHERE created_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days_window DAY)
        """
        reinvestigation_query = f"""
            SELECT
                AVG(CASE WHEN reinvestigated THEN 1.0 ELSE 0.0 END) AS reinvestigation_rate
            FROM `{self._stock_audits_table_id}`
            WHERE created_at >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days_window DAY)
        """
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("days_window", "INT64", int(days_window)),
            ]
        )

        try:
            client = self._ensure_ready()

            avg_latency_ms_by_model: dict[str, float] = {}
            for row in client.query(
                latency_query,
                job_config=job_config,
                location=self._settings.bq_location,
            ).result():
                model_key = str(row["model_version"])
                avg_val = row["avg_latency_ms"]
                if avg_val is not None:
                    avg_latency_ms_by_model[model_key] = round(float(avg_val), 2)

            json_valid_rate = 0.0
            for row in client.query(
                json_valid_query,
                job_config=job_config,
                location=self._settings.bq_location,
            ).result():
                if row["json_valid_rate"] is not None:
                    json_valid_rate = round(float(row["json_valid_rate"]), 4)

            reinvestigation_rate = 0.0
            for row in client.query(
                reinvestigation_query,
                job_config=job_config,
                location=self._settings.bq_location,
            ).result():
                if row["reinvestigation_rate"] is not None:
                    reinvestigation_rate = round(float(row["reinvestigation_rate"]), 4)

            return MetricsResponse(
                avg_latency_ms_by_model=avg_latency_ms_by_model,
                json_valid_rate=json_valid_rate,
                reinvestigation_rate=reinvestigation_rate,
            )
        except (RefreshError, DefaultCredentialsError) as exc:
            _log_bq_auth_error("메트릭 집계 쿼리", exc)
            raise VettixError(
                BQ_AUTH_EXPIRED_MESSAGE,
                code=BQ_AUTH_EXPIRED_CODE,
                http_status=503,
            ) from exc
        except Exception as exc:
            if is_bq_auth_error(exc):
                _log_bq_auth_error("메트릭 집계 쿼리", exc)
                raise VettixError(
                    BQ_AUTH_EXPIRED_MESSAGE,
                    code=BQ_AUTH_EXPIRED_CODE,
                    http_status=503,
                ) from exc
            logger.error(
                format_log_error(
                    "repository",
                    "MetricsQueryError",
                    f"메트릭 집계 쿼리 실패: {type(exc).__name__}: {exc}",
                )
            )
            raise MetricsQueryError(
                f"BigQuery 메트릭 집계 쿼리 실패: {type(exc).__name__}: {exc}"
            ) from exc
