"""환경 변수(.env) 로드 및 필수 설정 키 검증 모듈."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

from backend.app.exceptions import ConfigurationError, format_log_error

logger = logging.getLogger(__name__)

REQUIRED_ENV_VARS: tuple[str, ...] = (
    "GCP_PROJECT_ID",
    "BQ_DATASET",
    "BQ_LOCATION",
    "GEMINI_API_KEY",
    "GEMINI_FLASH_MODEL",
    "GEMINI_PRO_MODEL",
)

PLACEHOLDER_VALUES: frozenset[str] = frozenset(
    {
        "YOUR_PROJECT_ID",
        "YOUR_ACTUAL_API_KEY",
    }
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    """Vettix 런타임 설정 (시크릿 값은 repr 출력에서 제외)."""

    gcp_project_id: str
    bq_dataset: str
    bq_location: str
    gemini_api_key: str = field(repr=False)
    gemini_flash_model: str
    gemini_pro_model: str


def load_settings(
    env_path: str | Path | None = None,
    *,
    strict_placeholders: bool = True,
) -> Settings:
    """.env 파일을 로드하고 필수 환경 변수 6종의 존재 및 유효성을 검증한다."""
    target_env = Path(env_path) if env_path is not None else PROJECT_ROOT / ".env"
    if target_env.exists():
        load_dotenv(dotenv_path=target_env, override=False)
    else:
        load_dotenv(override=False)

    missing_keys: list[str] = []
    placeholder_keys: list[str] = []
    resolved: dict[str, str] = {}

    for key in REQUIRED_ENV_VARS:
        raw_value = os.getenv(key)
        cleaned = raw_value.strip() if raw_value is not None else ""
        if not cleaned:
            missing_keys.append(key)
            continue
        if strict_placeholders and cleaned in PLACEHOLDER_VALUES:
            placeholder_keys.append(key)
            continue
        resolved[key] = cleaned

    if missing_keys or placeholder_keys:
        details: list[str] = []
        if missing_keys:
            details.append(f"누락된 필수 환경 변수: {', '.join(missing_keys)}")
        if placeholder_keys:
            details.append(f"자리표시자 그대로인 환경 변수: {', '.join(placeholder_keys)}")
        message = "; ".join(details)
        logger.error(format_log_error("config", "ConfigurationError", message))
        raise ConfigurationError(message)

    return Settings(
        gcp_project_id=resolved["GCP_PROJECT_ID"],
        bq_dataset=resolved["BQ_DATASET"],
        bq_location=resolved["BQ_LOCATION"],
        gemini_api_key=resolved["GEMINI_API_KEY"],
        gemini_flash_model=resolved["GEMINI_FLASH_MODEL"],
        gemini_pro_model=resolved["GEMINI_PRO_MODEL"],
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """캐시된 Settings 싱글턴을 반환한다."""
    return load_settings()
