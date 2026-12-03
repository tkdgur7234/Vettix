"""Gemini Google Search Grounding 수집 및 호환성 검증 도구.

반드시 `from google import genai` (Developer API Key 인증)만 사용하며,
실제 `grounding_metadata.grounding_chunks`에 존재하는 출처 URL만 추출한다.
"""

from __future__ import annotations

import logging
import time
from typing import Any
from urllib.parse import urlparse

from google import genai
from google.genai import types
from pydantic import BaseModel, ValidationError

from backend.app.config import Settings, get_settings
from backend.app.exceptions import GroundingError, format_log_error
from backend.app.schemas import GroundingChunk, GroundingResult

logger = logging.getLogger(__name__)


def create_genai_client(api_key: str) -> genai.Client:
    """Developer API Key 기반 google-genai 클라이언트를 생성한다."""
    return genai.Client(api_key=api_key)


def extract_grounding_chunks(response: Any) -> tuple[list[GroundingChunk], list[str]]:
    """Gemini 응답에서 실제 grounding_chunks URL 목록과 검색 쿼리 목록을 추출한다."""
    chunks: list[GroundingChunk] = []
    search_queries: list[str] = []
    seen_urls: set[str] = set()
    seen_queries: set[str] = set()

    candidates = getattr(response, "candidates", None) or []
    for candidate in candidates:
        metadata = getattr(candidate, "grounding_metadata", None)
        if metadata is None:
            continue

        raw_queries = getattr(metadata, "web_search_queries", None) or []
        for q in raw_queries:
            if isinstance(q, str) and q.strip() and q not in seen_queries:
                seen_queries.add(q)
                search_queries.append(q)

        raw_chunks = getattr(metadata, "grounding_chunks", None) or []
        for raw_chunk in raw_chunks:
            web = getattr(raw_chunk, "web", None)
            if web is None:
                continue
            uri = getattr(web, "uri", None)
            if not isinstance(uri, str):
                continue
            url = uri.strip()
            if not url.startswith(("http://", "https://")) or url in seen_urls:
                continue
            seen_urls.add(url)

            title_raw = getattr(web, "title", None)
            title = str(title_raw).strip() if title_raw else None
            domain = urlparse(url).netloc or None

            chunks.append(
                GroundingChunk(
                    evidence_id=f"G-{len(chunks) + 1}",
                    title=title,
                    url=url,
                    domain=domain,
                )
            )

    return chunks, search_queries


def _extract_token_count(response: Any) -> int | None:
    """usage_metadata에서 총 토큰 수를 추출한다(미존재 시 None)."""
    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        return None
    total = getattr(usage, "total_token_count", None)
    return int(total) if isinstance(total, int) else None


def search_with_grounding(
    query: str,
    *,
    model: str | None = None,
    system_instruction: str | None = None,
    settings: Settings | None = None,
) -> GroundingResult:
    """Google Search Grounding을 실행하고 요약 텍스트와 실존 grounding_chunks URL을 반환한다."""
    cfg = settings or get_settings()
    target_model = model or cfg.gemini_flash_model
    client = create_genai_client(cfg.gemini_api_key)

    config_kwargs: dict[str, Any] = {
        "tools": [types.Tool(google_search=types.GoogleSearch())],
    }
    if system_instruction:
        config_kwargs["system_instruction"] = system_instruction

    started = time.perf_counter()
    try:
        response = client.models.generate_content(
            model=target_model,
            contents=query,
            config=types.GenerateContentConfig(**config_kwargs),
        )
    except Exception as exc:
        logger.error(
            format_log_error(
                "grounding",
                exc,
                f"model={target_model} Google Search Grounding 호출 실패: {exc}",
            )
        )
        raise GroundingError(
            f"Google Search Grounding 호출 실패(model={target_model}): {type(exc).__name__}: {exc}"
        ) from exc

    latency_ms = int((time.perf_counter() - started) * 1000)
    chunks, search_queries = extract_grounding_chunks(response)
    summary_text = (getattr(response, "text", None) or "").strip()
    token_count = _extract_token_count(response)

    return GroundingResult(
        query=query,
        model=target_model,
        summary_text=summary_text,
        search_queries=search_queries,
        chunks=chunks,
        latency_ms=latency_ms,
        token_count=token_count,
    )


def probe_grounding_with_structured_output(
    query: str,
    response_schema: type[BaseModel],
    *,
    model: str | None = None,
    settings: Settings | None = None,
) -> dict[str, Any]:
    """Phase 1 실검증 게이트: Google Search Grounding + Pydantic response_schema 단일 호출 호환성 프로브.

    단일 호출이 API 오류를 반환하거나 JSON 파싱/Grounding 청크 수집에 실패하면
    compatible=False 및 recommendation='USE_TWO_PASS'를 반환한다.
    """
    cfg = settings or get_settings()
    target_model = model or cfg.gemini_flash_model
    client = create_genai_client(cfg.gemini_api_key)

    started = time.perf_counter()
    try:
        response = client.models.generate_content(
            model=target_model,
            contents=query,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                response_mime_type="application/json",
                response_schema=response_schema,
            ),
        )
    except Exception as exc:
        latency_ms = int((time.perf_counter() - started) * 1000)
        logger.warning(
            format_log_error(
                "grounding",
                exc,
                f"model={target_model} Grounding+response_schema 단일 호출 비호환/실패: {exc}",
            )
        )
        return {
            "compatible": False,
            "model": target_model,
            "latency_ms": latency_ms,
            "parsed_valid": False,
            "chunk_count": 0,
            "chunks": [],
            "parsed_sample": None,
            "error_type": type(exc).__name__,
            "error_message": str(exc),
            "recommendation": "USE_TWO_PASS",
        }

    latency_ms = int((time.perf_counter() - started) * 1000)
    chunks, _ = extract_grounding_chunks(response)
    raw_text = (getattr(response, "text", None) or "").strip()

    parsed_valid = False
    parsed_sample: dict[str, Any] | None = None
    parse_error_type: str | None = None
    parse_error_msg: str | None = None

    try:
        validated = response_schema.model_validate_json(raw_text)
        parsed_valid = True
        parsed_sample = validated.model_dump()
    except (ValidationError, ValueError, TypeError) as exc:
        parse_error_type = type(exc).__name__
        parse_error_msg = str(exc)
        logger.warning(
            format_log_error(
                "grounding",
                exc,
                f"model={target_model} 단일 호출 JSON 스키마 검증 실패: {exc}",
            )
        )

    compatible = parsed_valid and len(chunks) > 0
    if parsed_valid and len(chunks) == 0:
        parse_error_type = "EmptyGroundingChunks"
        parse_error_msg = (
            "Structured Output JSON은 생성되었으나 grounding_chunks가 0건으로 반환됨 "
            "(2-Pass 분리 권고)"
        )

    return {
        "compatible": compatible,
        "model": target_model,
        "latency_ms": latency_ms,
        "parsed_valid": parsed_valid,
        "chunk_count": len(chunks),
        "chunks": chunks,
        "parsed_sample": parsed_sample,
        "error_type": parse_error_type,
        "error_message": parse_error_msg,
        "recommendation": "SINGLE_CALL_OK" if compatible else "USE_TWO_PASS",
    }
