"""Google BigQuery 클라이언트 초기화 및 Append-Only 테이블 DDL 생성 모듈."""

from __future__ import annotations

import logging
import re

from google.cloud import bigquery

from backend.app.config import Settings, get_settings
from backend.app.exceptions import ConfigurationError, format_log_error

logger = logging.getLogger(__name__)

PROJECT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9\-:]{1,127}$")
DATASET_ID_RE = re.compile(r"^[a-zA-Z0-9_]{1,1024}$")

STOCK_AUDITS_TABLE = "stock_audits"
AGENT_LOGS_TABLE = "agent_logs"

STOCK_AUDITS_SCHEMA: list[bigquery.SchemaField] = [
    bigquery.SchemaField("analysis_id", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("ticker", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("peak_date", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("risk_level", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("reinvestigated", "BOOL", mode="REQUIRED"),
    bigquery.SchemaField("report_json", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("created_at", "TIMESTAMP", mode="REQUIRED"),
]

AGENT_LOGS_SCHEMA: list[bigquery.SchemaField] = [
    bigquery.SchemaField("analysis_id", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("ticker", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("agent_name", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("model_version", "STRING", mode="REQUIRED"),
    bigquery.SchemaField("latency_ms", "INT64", mode="REQUIRED"),
    bigquery.SchemaField("token_count", "INT64", mode="NULLABLE"),
    bigquery.SchemaField("retry_count", "INT64", mode="REQUIRED"),
    bigquery.SchemaField("json_valid", "BOOL", mode="REQUIRED"),
    bigquery.SchemaField("error_message", "STRING", mode="NULLABLE"),
    bigquery.SchemaField("created_at", "TIMESTAMP", mode="REQUIRED"),
]


def validate_bq_identifiers(project_id: str, dataset_id: str) -> None:
    """BigQuery 프로젝트·데이터셋 식별자 형식을 검증해 SQL 식별자 인젝션을 차단한다."""
    if not PROJECT_ID_RE.match(project_id):
        msg = f"유효하지 않은 GCP_PROJECT_ID 형식입니다: {project_id}"
        logger.error(format_log_error("bq_client", "ConfigurationError", msg))
        raise ConfigurationError(msg)
    if not DATASET_ID_RE.match(dataset_id):
        msg = f"유효하지 않은 BQ_DATASET 형식입니다: {dataset_id}"
        logger.error(format_log_error("bq_client", "ConfigurationError", msg))
        raise ConfigurationError(msg)


def create_bq_client(settings: Settings | None = None) -> bigquery.Client:
    """설정된 프로젝트·리전(asia-northeast3) 기준 BigQuery 클라이언트를 생성한다."""
    cfg = settings or get_settings()
    validate_bq_identifiers(cfg.gcp_project_id, cfg.bq_dataset)
    return bigquery.Client(project=cfg.gcp_project_id, location=cfg.bq_location)


def ensure_dataset_and_tables(
    client: bigquery.Client,
    settings: Settings,
) -> tuple[str, str]:
    """데이터셋과 Append-Only 테이블(stock_audits, agent_logs)을 자동 생성(exists_ok=True)한다."""
    validate_bq_identifiers(settings.gcp_project_id, settings.bq_dataset)

    dataset_ref = f"{settings.gcp_project_id}.{settings.bq_dataset}"
    dataset = bigquery.Dataset(dataset_ref)
    dataset.location = settings.bq_location
    client.create_dataset(dataset, exists_ok=True)

    stock_audits_id = f"{dataset_ref}.{STOCK_AUDITS_TABLE}"
    agent_logs_id = f"{dataset_ref}.{AGENT_LOGS_TABLE}"

    stock_audits_table = bigquery.Table(stock_audits_id, schema=STOCK_AUDITS_SCHEMA)
    client.create_table(stock_audits_table, exists_ok=True)

    agent_logs_table = bigquery.Table(agent_logs_id, schema=AGENT_LOGS_SCHEMA)
    client.create_table(agent_logs_table, exists_ok=True)

    return stock_audits_id, agent_logs_id
