"""2-Pass Structured Output 전용 Gemini 에이전트 호출 래퍼, 429 백오프 및 EvidenceCatalog.

- Phase 1 실검증 게이트 결과에 따라 검색 도구(GoogleSearch)와 Pydantic response_schema를
  단일 호출에 결합하지 않는다.
- async def 경계에서 asyncio.to_thread(...)로 동기 SDK 및 BigQuery 로깅을 비동기 격리한다.
- 429 RESOURCE_EXHAUSTED / 503 일시 오류 시 지수 백오프 + 지터로 비동기 재시도한다.
- ThinkingConfig(thinking_budget=...) 적용 시 모델 비호환 오류가 발생하면 기본 설정으로 폴백한다.
- ValidationError / JSONDecodeError 발생 시 agent_logs(json_valid=False) 기록 후 최대 1회 재호출한다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Generic, Literal, TypeVar
from urllib.parse import urlparse

from google import genai
from google.genai import types
from pydantic import BaseModel, ValidationError

from backend.app.config import Settings, get_settings
from backend.app.db.repository import AgentLogRecord, BigQueryRepository
from backend.app.exceptions import AgentExecutionError, format_log_error
from backend.app.schemas import GroundingChunk, GroundingResult, TickerNewsItem

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)
R = TypeVar("R")

DEFAULT_RATE_LIMIT_MAX_RETRIES = 3
DEFAULT_RATE_LIMIT_BASE_DELAY_SEC = 2.0


def truncate_text(text: str, max_chars: int = 2200) -> str:
    """장문 컨텍스트를 지정 글자 수 이내로 안전하게 축약한다."""
    cleaned = (text or "").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars].rstrip() + " ... (이하 축약)"


def _extract_http_status(exc: Exception) -> int | None:
    """google-genai 예외 또는 원인 예외에서 HTTP 상태 코드를 추출한다."""
    for candidate in (exc, getattr(exc, "__cause__", None)):
        if candidate is None:
            continue
        for attr in ("code", "status_code"):
            val = getattr(candidate, attr, None)
            if isinstance(val, int):
                return val
    return None


def is_rate_limit_or_transient_error(exc: Exception) -> bool:
    """429(RESOURCE_EXHAUSTED) 또는 503 일시 과부하 오류 여부를 판별한다."""
    status = _extract_http_status(exc)
    if status in (429, 503):
        return True
    msg = f"{type(exc).__name__} {exc}".lower()
    return any(
        token in msg
        for token in (
            "429",
            "resource_exhausted",
            "resource exhausted",
            "too many requests",
            "rate limit",
            "503",
            "service unavailable",
            "overloaded",
        )
    )


def is_thinking_config_unsupported_error(exc: Exception) -> bool:
    """ThinkingConfig / thinking_budget 비호환 오류 여부를 판별한다."""
    if is_rate_limit_or_transient_error(exc):
        return False
    status = _extract_http_status(exc)
    if status in (401, 403):
        return False
    msg = f"{type(exc).__name__} {exc}".lower()
    if any(
        token in msg
        for token in (
            "thinking",
            "thinking_budget",
            "thinkingbudget",
            "thinking_config",
            "thinkingconfig",
            "include_thoughts",
            "budget",
        )
    ):
        return True
    return status == 400 and ("invalid_argument" in msg or "invalid argument" in msg)


async def run_with_rate_limit_backoff(
    func: Callable[..., R],
    *args: Any,
    module: str = "base",
    op_name: str = "gemini_call",
    max_retries: int = DEFAULT_RATE_LIMIT_MAX_RETRIES,
    base_delay_sec: float = DEFAULT_RATE_LIMIT_BASE_DELAY_SEC,
    **kwargs: Any,
) -> R:
    """동기 SDK 호출을 asyncio.to_thread로 격리 실행하며 429/503 시 지수 백오프 재시도한다."""
    for attempt in range(max_retries + 1):
        try:
            return await asyncio.to_thread(func, *args, **kwargs)
        except Exception as exc:
            if attempt < max_retries and is_rate_limit_or_transient_error(exc):
                delay = base_delay_sec * (2**attempt) + random.uniform(0.15, 0.65)
                logger.warning(
                    format_log_error(
                        module,
                        "RateLimitBackoff",
                        f"op={op_name} attempt={attempt + 1}/{max_retries} "
                        f"delay={delay:.2f}s ({type(exc).__name__}: {exc})",
                    )
                )
                await asyncio.sleep(delay)
                continue
            raise
    raise RuntimeError("unreachable")


@dataclass(frozen=True)
class EvidenceEntry:
    """검증 가능한 단일 근거 자료 엔트리 (N-* 또는 G-*)."""

    evidence_id: str
    source_type: Literal["TICKER_NEWS", "GROUNDING"]
    title: str
    url: str
    published_at_et: str | None = None
    domain: str | None = None


class EvidenceCatalog:
    """ticker_news(N-*) 및 다중 Pass 1 grounding_chunks(G-*)의 전역 evidence_id 매핑 테이블."""

    def __init__(self) -> None:
        self._entries: dict[str, EvidenceEntry] = {}
        self._url_to_id: dict[str, str] = {}
        self._news_counter = 0
        self._grounding_counter = 0

    def add_ticker_news(self, items: Sequence[TickerNewsItem]) -> list[EvidenceEntry]:
        """yfinance ticker_news 항목을 N-1, N-2, ... ID로 등록한다."""
        added: list[EvidenceEntry] = []
        for item in items:
            url = item.url.strip()
            if not url.startswith(("http://", "https://")) or url in self._url_to_id:
                continue
            self._news_counter += 1
            eid = f"N-{self._news_counter}"
            entry = EvidenceEntry(
                evidence_id=eid,
                source_type="TICKER_NEWS",
                title=item.title.strip(),
                url=url,
                published_at_et=item.published_at_et,
                domain=urlparse(url).netloc or None,
            )
            self._entries[eid] = entry
            self._url_to_id[url] = eid
            added.append(entry)
        return added

    def add_grounding_chunks(self, chunks: Sequence[GroundingChunk]) -> list[EvidenceEntry]:
        """Pass 1 Google Search Grounding 청크를 전역 G-1, G-2, ... ID로 등록한다(URL 중복 제거)."""
        added: list[EvidenceEntry] = []
        for chunk in chunks:
            url = chunk.url.strip()
            if not url.startswith(("http://", "https://")) or url in self._url_to_id:
                continue
            self._grounding_counter += 1
            eid = f"G-{self._grounding_counter}"
            entry = EvidenceEntry(
                evidence_id=eid,
                source_type="GROUNDING",
                title=(chunk.title or chunk.domain or "웹 검색 출처").strip(),
                url=url,
                published_at_et=None,
                domain=chunk.domain or urlparse(url).netloc or None,
            )
            self._entries[eid] = entry
            self._url_to_id[url] = eid
            added.append(entry)
        return added

    def as_map(self) -> dict[str, EvidenceEntry]:
        """읽기용 evidence_id -> EvidenceEntry 매핑 사본을 반환한다."""
        return dict(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def format_for_prompt(self, *, max_items: int = 20) -> str:
        """Pass 2 LLM 프롬프트용 근거 목록 문자열(최대 max_items건으로 축약, 검증 맵은 전수 유지)."""
        if not self._entries:
            return "(수집된 외부 근거 자료 없음)"

        grounding_entries = [e for e in self._entries.values() if e.source_type == "GROUNDING"]
        news_entries = [e for e in self._entries.values() if e.source_type == "TICKER_NEWS"]

        if max_items <= 0 or len(self._entries) <= max_items:
            selected = [*grounding_entries, *news_entries]
        else:
            news_quota = min(len(news_entries), max(4, max_items // 3))
            grounding_quota = min(len(grounding_entries), max_items - news_quota)
            remaining = max_items - (grounding_quota + news_quota)
            if remaining > 0:
                extra_news = min(len(news_entries) - news_quota, remaining)
                news_quota += extra_news
                remaining -= extra_news
            if remaining > 0:
                extra_grounding = min(len(grounding_entries) - grounding_quota, remaining)
                grounding_quota += extra_grounding
            selected = [*grounding_entries[:grounding_quota], *news_entries[:news_quota]]

        lines: list[str] = []
        for entry in selected:
            date_part = f" | 발행일(ET): {entry.published_at_et}" if entry.published_at_et else ""
            domain_part = f" | 출처: {entry.domain}" if entry.domain else ""
            lines.append(
                f"- [{entry.evidence_id}] ({entry.source_type}) {entry.title}{domain_part}{date_part}"
            )
        return "\n".join(lines)


@dataclass(frozen=True)
class StructuredCallResult(Generic[T]):
    """Pass 2 Structured Output 호출 결과 및 메타데이터."""

    parsed: T
    model: str
    latency_ms: int
    token_count: int | None
    retry_count: int
    json_valid: bool


def _extract_token_count(response: Any) -> int | None:
    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        return None
    total = getattr(usage, "total_token_count", None)
    return int(total) if isinstance(total, int) else None


def _extract_thoughts_token_count(response: Any) -> int | None:
    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        return None
    thoughts = getattr(usage, "thoughts_token_count", None)
    return int(thoughts) if isinstance(thoughts, int) else None


def _build_thinking_config(
    *,
    thinking_budget: int | None,
    thinking_level: str | None,
) -> Any | None:
    """SDK 지원 여부에 따라 ThinkingConfig(thinking_level 우선, 없으면 thinking_budget)를 생성한다."""
    if not hasattr(types, "ThinkingConfig"):
        return None
    if thinking_level is not None and hasattr(types, "ThinkingLevel"):
        level_enum = getattr(types.ThinkingLevel, thinking_level.strip().upper(), None)
        if level_enum is not None:
            return types.ThinkingConfig(
                thinking_level=level_enum,
                include_thoughts=False,
            )
    if thinking_budget is not None:
        return types.ThinkingConfig(
            thinking_budget=thinking_budget,
            include_thoughts=False,
        )
    return None


class GeminiAgentClient:
    """google-genai Developer API Key 기반 2-Pass Structured Output 래퍼."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        repository: BigQueryRepository | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._repository = repository
        self._client = genai.Client(api_key=self._settings.gemini_api_key)

    async def _log_agent_record(self, record: AgentLogRecord) -> None:
        """agent_logs 비동기 적재(BigQuery 장애가 에이전트 실행을 중단시키지 않도록 격리)."""
        if self._repository is None:
            return
        try:
            await asyncio.to_thread(self._repository.insert_agent_log, record)
        except Exception as exc:
            logger.error(
                format_log_error(
                    "base",
                    exc,
                    f"agent_logs 비동기 적재 중 예외(격리됨): {exc}",
                )
            )

    async def record_grounding_log(
        self,
        *,
        agent_name: str,
        analysis_id: str,
        ticker: str,
        grounding: GroundingResult,
    ) -> None:
        """Pass 1 Grounding 실행 메트릭을 agent_logs에 기록한다."""
        await self._log_agent_record(
            AgentLogRecord(
                analysis_id=analysis_id,
                ticker=ticker,
                agent_name=agent_name,
                model_version=grounding.model,
                latency_ms=grounding.latency_ms,
                token_count=grounding.token_count,
                retry_count=0,
                json_valid=True,
                error_message=None,
            )
        )

    async def invoke_structured_output(
        self,
        *,
        agent_name: str,
        model: str,
        prompt: str,
        response_schema: type[T],
        analysis_id: str,
        ticker: str,
        system_instruction: str | None = None,
        max_retries: int = 1,
        thinking_budget: int | None = None,
        thinking_level: str | None = None,
        temperature: float = 0.0,
    ) -> StructuredCallResult[T]:
        """검색 도구 없이 response_schema 기반 Structured Output을 비동기 호출한다.

        - thinking_level 또는 thinking_budget이 지정되면 ThinkingConfig를 적용하고,
          모델 비호환 시 기본 설정으로 폴백한다.
        - 429/503 일시 오류 시 지수 백오프 재시도를 수행한다.
        - ValidationError 또는 JSONDecodeError 발생 시 agent_logs에 json_valid=False를 기록하고
          최대 max_retries(기본 1회) 재호출한다.
        """
        current_prompt = prompt
        last_error: Exception | None = None
        thinking_cfg = _build_thinking_config(
            thinking_budget=thinking_budget,
            thinking_level=thinking_level,
        )
        use_thinking_config = thinking_cfg is not None

        for attempt in range(max_retries + 1):
            config_kwargs: dict[str, Any] = {
                "response_mime_type": "application/json",
                "response_schema": response_schema,
                "temperature": temperature,
            }
            if system_instruction:
                config_kwargs["system_instruction"] = system_instruction
            if use_thinking_config and thinking_cfg is not None:
                config_kwargs["thinking_config"] = thinking_cfg

            started = time.perf_counter()
            try:
                response = await run_with_rate_limit_backoff(
                    self._client.models.generate_content,
                    model=model,
                    contents=current_prompt,
                    config=types.GenerateContentConfig(**config_kwargs),
                    module="base",
                    op_name=f"{agent_name}:{model}",
                )
            except Exception as exc:
                if use_thinking_config and is_thinking_config_unsupported_error(exc):
                    logger.warning(
                        format_log_error(
                            "base",
                            "ThinkingConfigFallback",
                            f"agent={agent_name} model={model} thinking_level={thinking_level} "
                            f"thinking_budget={thinking_budget} "
                            f"비호환 감지 — 기본 설정으로 폴백 ({type(exc).__name__}: {exc})",
                        )
                    )
                    use_thinking_config = False
                    config_kwargs.pop("thinking_config", None)
                    try:
                        response = await run_with_rate_limit_backoff(
                            self._client.models.generate_content,
                            model=model,
                            contents=current_prompt,
                            config=types.GenerateContentConfig(**config_kwargs),
                            module="base",
                            op_name=f"{agent_name}:{model}:fallback",
                        )
                    except Exception as fallback_exc:
                        latency_ms = int((time.perf_counter() - started) * 1000)
                        detail = f"agent={agent_name} model={model} 폴백 API 호출 실패: {fallback_exc}"
                        logger.error(format_log_error("base", fallback_exc, detail))
                        await self._log_agent_record(
                            AgentLogRecord(
                                analysis_id=analysis_id,
                                ticker=ticker,
                                agent_name=agent_name,
                                model_version=model,
                                latency_ms=latency_ms,
                                token_count=None,
                                retry_count=attempt,
                                json_valid=False,
                                error_message=f"{type(fallback_exc).__name__}: {fallback_exc}"[:500],
                            )
                        )
                        raise AgentExecutionError(
                            f"[{agent_name}] 모델({model}) 호출 실패: {type(fallback_exc).__name__}: {fallback_exc}"
                        ) from fallback_exc
                else:
                    latency_ms = int((time.perf_counter() - started) * 1000)
                    detail = f"agent={agent_name} model={model} API 호출 실패: {exc}"
                    logger.error(format_log_error("base", exc, detail))
                    await self._log_agent_record(
                        AgentLogRecord(
                            analysis_id=analysis_id,
                            ticker=ticker,
                            agent_name=agent_name,
                            model_version=model,
                            latency_ms=latency_ms,
                            token_count=None,
                            retry_count=attempt,
                            json_valid=False,
                            error_message=f"{type(exc).__name__}: {exc}"[:500],
                        )
                    )
                    raise AgentExecutionError(
                        f"[{agent_name}] 모델({model}) 호출 실패: {type(exc).__name__}: {exc}"
                    ) from exc

            latency_ms = int((time.perf_counter() - started) * 1000)
            token_count = _extract_token_count(response)
            thoughts_tokens = _extract_thoughts_token_count(response)
            logger.info(
                "[base] [Metrics] [agent=%s model=%s latency_ms=%d total_tokens=%s thoughts_tokens=%s]",
                agent_name,
                model,
                latency_ms,
                token_count,
                thoughts_tokens,
            )
            raw_text = (getattr(response, "text", None) or "").strip()

            try:
                if not raw_text:
                    raise json.JSONDecodeError("빈 JSON 응답", "", 0)
                json.loads(raw_text)
                parsed = response_schema.model_validate_json(raw_text)
                await self._log_agent_record(
                    AgentLogRecord(
                        analysis_id=analysis_id,
                        ticker=ticker,
                        agent_name=agent_name,
                        model_version=model,
                        latency_ms=latency_ms,
                        token_count=token_count,
                        retry_count=attempt,
                        json_valid=True,
                        error_message=None,
                    )
                )
                return StructuredCallResult(
                    parsed=parsed,
                    model=model,
                    latency_ms=latency_ms,
                    token_count=token_count,
                    retry_count=attempt,
                    json_valid=True,
                )
            except (ValidationError, json.JSONDecodeError, ValueError, TypeError) as exc:
                last_error = exc
                detail = (
                    f"agent={agent_name} model={model} attempt={attempt} "
                    f"JSON 스키마 검증 실패: {exc}"
                )
                logger.warning(format_log_error("base", exc, detail))
                await self._log_agent_record(
                    AgentLogRecord(
                        analysis_id=analysis_id,
                        ticker=ticker,
                        agent_name=agent_name,
                        model_version=model,
                        latency_ms=latency_ms,
                        token_count=token_count,
                        retry_count=attempt,
                        json_valid=False,
                        error_message=f"{type(exc).__name__}: {exc}"[:500],
                    )
                )
                if attempt < max_retries:
                    current_prompt = (
                        f"{prompt}\n\n"
                        "[이전 응답 JSON 스키마 검증 오류 — 반드시 수정하여 유효한 JSON만 출력하세요]\n"
                        f"{type(exc).__name__}: {exc}"
                    )

        raise AgentExecutionError(
            f"[{agent_name}] 모델({model}) JSON 구조화 출력 검증 최종 실패: "
            f"{type(last_error).__name__}: {last_error}"
        ) from last_error
