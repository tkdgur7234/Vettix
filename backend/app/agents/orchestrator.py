"""Vettix 멀티 에이전트 2-Pass 오케스트레이터, 최대 1회 재조사 게이트, SSE 제너레이터 및 CLI 진입점.

실행 예시:
    python -m backend.app.agents.orchestrator "NVDA"
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
import uuid
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass
from typing import Any

from backend.app.agents.auditor import (
    AuditLLMOutput,
    EvidenceVerificationSummary,
    run_auditor_pass1_grounding,
    run_auditor_pass2_structure,
    verify_and_inject_evidence_urls,
)
from backend.app.agents.base import EvidenceCatalog, EvidenceEntry, GeminiAgentClient
from backend.app.agents.catalyst import (
    run_catalyst_pass1_grounding,
    run_catalyst_pass2_structure,
)
from backend.app.config import Settings, get_settings
from backend.app.db.repository import BigQueryRepository
from backend.app.exceptions import (
    InvalidTickerError,
    VettixError,
    format_log_error,
)
from backend.app.schemas import (
    AnalysisResult,
    RawEventInput,
    RiskLevel,
)
from backend.app.services.yfinance_tool import (
    fetch_chart_data,
    snap_events_to_trading_days,
)

logger = logging.getLogger(__name__)

NO_OFFICIAL_CATALYST_VERDICT = "확인된 공식 재료 없음 (투기적 수급 가능성)"
MAX_REINVESTIGATIONS = 1


@dataclass(frozen=True)
class AnalysisRunSummary:
    """단독 CLI 및 호출자용 실행 결과 요약."""

    analysis_id: str
    result: AnalysisResult
    elapsed_ms: int
    evidence_map: dict[str, EvidenceEntry]
    rejected_evidence_ids: list[str]
    bq_saved: bool


def format_sse_frame(event: str, data: dict[str, Any]) -> str:
    """브라우저 EventSource 호환 SSE 프레임 문자열을 포맷한다."""
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


def _should_trigger_reinvestigation(
    audit_output: AuditLLMOutput,
    verification: EvidenceVerificationSummary,
) -> bool:
    """Step 4 Gate: 공식 근거 부재, 핵심 호재 URL 검증 실패 또는 Auditor 재조사 요청 시 True."""
    return (
        (not verification.has_verified_official_catalyst)
        or verification.core_catalyst_url_failed
        or audit_output.needs_reinvestigation
    )


def _build_default_reinvestigation_question(ticker: str, peak_date: str | None) -> str:
    date_part = f"around {peak_date}" if peak_date else "recently"
    return (
        f"Check official SEC filings (Form 8-K, 10-Q, 10-K, S-3), official company IR press releases, "
        f"and verified contract or FDA announcements for {ticker} {date_part} to confirm whether "
        f"any verified official catalyst exists."
    )


def _build_raw_events_from_verified(
    verification: EvidenceVerificationSummary,
    evidence_map: Mapping[str, EvidenceEntry],
) -> list[RawEventInput]:
    """검증 통과된 catalysts 및 (URL 존재하는) risks만 차트 날짜 보정기 입력으로 변환한다."""
    allowed_urls = {entry.url for entry in evidence_map.values()}
    raw_events: list[RawEventInput] = []

    for cat in verification.verified_catalysts:
        if cat.url not in allowed_urls:
            logger.warning(
                format_log_error(
                    "orchestrator",
                    "UnverifiedUrlBlocked",
                    f"Catalyst 미검증 URL 차단: {cat.url}",
                )
            )
            continue
        raw_events.append(
            RawEventInput(
                original_date=cat.original_date,
                event_type=cat.event_type,
                label=cat.label,
                url=cat.url,
                summary=cat.summary,
            )
        )

    for risk in verification.verified_risks:
        if not risk.url:
            continue
        if risk.url not in allowed_urls:
            logger.warning(
                format_log_error(
                    "orchestrator",
                    "UnverifiedUrlBlocked",
                    f"Risk 미검증 URL 차단: {risk.url}",
                )
            )
            continue
        raw_events.append(
            RawEventInput(
                original_date=risk.original_date,
                event_type="OFFICIAL_RISK",
                label=risk.label,
                url=risk.url,
                summary=risk.summary,
            )
        )

    return raw_events


def _merge_summary_lines(
    *,
    audit_lines: list[str],
    catalyst_lines: list[str],
    has_official: bool,
) -> list[str]:
    """최종 summary_lines를 조합한다. 공식 재료 부재 시 표준 확정 문구를 선두에 고정한다."""
    merged: list[str] = []
    if not has_official:
        merged.append(NO_OFFICIAL_CATALYST_VERDICT)

    for line in [*audit_lines, *catalyst_lines]:
        cleaned = line.strip()
        if cleaned and cleaned not in merged:
            merged.append(cleaned)
        if len(merged) >= 5:
            break

    return merged


def _resolve_final_risk_level(
    raw_risk_level: RiskLevel,
    *,
    has_official: bool,
) -> RiskLevel:
    if not has_official and raw_risk_level == "LOW":
        return "SPECULATIVE"
    return raw_risk_level


async def analyze_ticker_stream(
    raw_ticker: str,
    *,
    settings: Settings | None = None,
    repository: BigQueryRepository | None = None,
    meta_out: dict[str, Any] | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """2-Pass 멀티 에이전트 파이프라인을 실행하며 SSE 이벤트(progress/result/error)를 생성한다.

    전체 제너레이터를 try ... except Exception으로 감싸 InvalidTickerError를 포함한
    모든 예외에서 event: error를 전송한 뒤 안전 종료한다.
    """
    started = time.perf_counter()
    analysis_id = str(uuid.uuid4())
    rejected_ids_all: list[str] = []
    catalog = EvidenceCatalog()
    bq_saved = False

    try:
        cfg = settings or get_settings()
        repo = repository if repository is not None else BigQueryRepository(cfg)
        agent_client = GeminiAgentClient(settings=cfg, repository=repo)

        # Step 0 & Step 1: Gatekeeper + yfinance 정량/뉴스 수집
        yield {
            "event": "progress",
            "data": {
                "step": "quant_gatekeeper",
                "message": f"{raw_ticker.strip().upper()} 미국 상장 주식 검증 및 정량 데이터 수집 중...",
            },
        }
        chart = await asyncio.to_thread(fetch_chart_data, raw_ticker)
        ticker = chart.ticker
        peak_date = chart.quant_snapshot.peak_date

        # ticker_news가 빈 리스트([])여도 중단 없이 Grounding만으로 진행
        if chart.ticker_news:
            catalog.add_ticker_news(chart.ticker_news)
        else:
            logger.info(
                "[orchestrator] [Info] [%s ticker_news 0건 — Google Search Grounding 중심으로 분석 진행]",
                ticker,
            )

        # Step 2: Catalyst Investigator (Pass 1 Grounding -> Pass 2 Flash Structured Output)
        yield {
            "event": "progress",
            "data": {
                "step": "catalyst_search",
                "message": f"{ticker} 상승 재료 및 공시 검색(Pass 1 Grounding) 진행 중...",
            },
        }
        catalyst_grounding = await run_catalyst_pass1_grounding(
            ticker=ticker,
            peak_date=peak_date,
            settings=cfg,
        )
        await agent_client.record_grounding_log(
            agent_name="catalyst_grounding",
            analysis_id=analysis_id,
            ticker=ticker,
            grounding=catalyst_grounding,
        )
        catalog.add_grounding_chunks(catalyst_grounding.chunks)
        catalyst_summaries: list[str] = [catalyst_grounding.summary_text]

        yield {
            "event": "progress",
            "data": {
                "step": "catalyst_structure",
                "message": f"{ticker} 수집 근거({len(catalog)}건) 기반 재료 분류(Pass 2 Flash) 중...",
            },
        }
        catalyst_call = await run_catalyst_pass2_structure(
            agent_client=agent_client,
            settings=cfg,
            analysis_id=analysis_id,
            ticker=ticker,
            quant_snapshot=chart.quant_snapshot,
            catalog=catalog,
            grounding_summaries=catalyst_summaries,
        )
        catalyst_output = catalyst_call.parsed

        # Step 3: Risk & Fact Auditor (Pass 1 악재 검색 -> Pass 2 Pro 감사 + Python evidence_id 교차 검증)
        yield {
            "event": "progress",
            "data": {
                "step": "auditor_search",
                "message": f"{ticker} 유상증자·S-3·전환사채 등 오버행/악재 전용 검색 중...",
            },
        }
        risk_grounding = await run_auditor_pass1_grounding(
            ticker=ticker,
            peak_date=peak_date,
            settings=cfg,
        )
        await agent_client.record_grounding_log(
            agent_name="auditor_grounding",
            analysis_id=analysis_id,
            ticker=ticker,
            grounding=risk_grounding,
        )
        catalog.add_grounding_chunks(risk_grounding.chunks)

        yield {
            "event": "progress",
            "data": {
                "step": "auditor_review",
                "message": f"{ticker} 재무·오버행 리스크 감사(Pass 2 Pro) 및 evidence_id 검증 중...",
            },
        }
        audit_call = await run_auditor_pass2_structure(
            agent_client=agent_client,
            settings=cfg,
            analysis_id=analysis_id,
            ticker=ticker,
            quant_snapshot=chart.quant_snapshot,
            catalyst_output=catalyst_output,
            catalog=catalog,
            risk_grounding_summary=risk_grounding.summary_text,
            is_reinvestigation_audit=False,
        )
        audit_output = audit_call.parsed

        verification = verify_and_inject_evidence_urls(
            catalyst_output=catalyst_output,
            audit_output=audit_output,
            evidence_map=catalog.as_map(),
        )
        rejected_ids_all.extend(verification.rejected_catalyst_ids)
        rejected_ids_all.extend(verification.rejected_risk_ids)

        # Step 4: Orchestrator Gate (최대 1회 동적 재조사 루프)
        reinvestigated = False
        reinvestigation_count = 0
        if (
            reinvestigation_count < MAX_REINVESTIGATIONS
            and _should_trigger_reinvestigation(audit_output, verification)
        ):
            reinvestigated = True
            reinvestigation_count += 1
            followup_question = (
                audit_output.reinvestigation_question.strip()
                if audit_output.reinvestigation_question
                and audit_output.reinvestigation_question.strip()
                else _build_default_reinvestigation_question(ticker, peak_date)
            )
            yield {
                "event": "progress",
                "data": {
                    "step": "reinvestigation",
                    "message": f"{ticker} 공식 근거 보강을 위한 추가 재조사(1/1회) 진행 중...",
                },
            }

            re_grounding = await run_catalyst_pass1_grounding(
                ticker=ticker,
                peak_date=peak_date,
                settings=cfg,
                reinvestigation_question=followup_question,
            )
            await agent_client.record_grounding_log(
                agent_name="catalyst_reinvestigation_grounding",
                analysis_id=analysis_id,
                ticker=ticker,
                grounding=re_grounding,
            )
            catalog.add_grounding_chunks(re_grounding.chunks)
            catalyst_summaries.append(re_grounding.summary_text)

            re_catalyst_call = await run_catalyst_pass2_structure(
                agent_client=agent_client,
                settings=cfg,
                analysis_id=analysis_id,
                ticker=ticker,
                quant_snapshot=chart.quant_snapshot,
                catalog=catalog,
                grounding_summaries=catalyst_summaries,
                reinvestigation_question=followup_question,
            )
            catalyst_output = re_catalyst_call.parsed

            re_audit_call = await run_auditor_pass2_structure(
                agent_client=agent_client,
                settings=cfg,
                analysis_id=analysis_id,
                ticker=ticker,
                quant_snapshot=chart.quant_snapshot,
                catalyst_output=catalyst_output,
                catalog=catalog,
                risk_grounding_summary=risk_grounding.summary_text,
                is_reinvestigation_audit=True,
            )
            audit_output = re_audit_call.parsed

            verification = verify_and_inject_evidence_urls(
                catalyst_output=catalyst_output,
                audit_output=audit_output,
                evidence_map=catalog.as_map(),
            )
            rejected_ids_all.extend(verification.rejected_catalyst_ids)
            rejected_ids_all.extend(verification.rejected_risk_ids)

        # Step 5: ET 비거래일 날짜 보정 + BigQuery Append-Only 적재
        yield {
            "event": "progress",
            "data": {
                "step": "finalize",
                "message": f"{ticker} 비거래일 날짜 보정 및 최종 리포트 생성 중...",
            },
        }
        evidence_map = catalog.as_map()
        raw_events = _build_raw_events_from_verified(verification, evidence_map)
        snapped = snap_events_to_trading_days(raw_events, chart.ohlcv)

        final_risk_level = _resolve_final_risk_level(
            audit_output.risk_level,
            has_official=verification.has_verified_official_catalyst,
        )
        final_summary_lines = _merge_summary_lines(
            audit_lines=audit_output.summary_lines,
            catalyst_lines=catalyst_output.summary_lines,
            has_official=verification.has_verified_official_catalyst,
        )

        result = AnalysisResult(
            ticker=ticker,
            risk_level=final_risk_level,
            summary_lines=final_summary_lines,
            catalysts=verification.verified_catalysts,
            risks=verification.verified_risks,
            chart_events=snapped.chart_events,
            unmapped_evidences=snapped.unmapped_evidences,
            reinvestigated=reinvestigated,
        )

        # BigQuery 적재 실패 시 로그만 남기고 최종 리포트 정상 반환
        bq_saved = await asyncio.to_thread(
            repo.insert_stock_audit,
            analysis_id=analysis_id,
            ticker=ticker,
            peak_date=peak_date,
            risk_level=result.risk_level,
            reinvestigated=result.reinvestigated,
            report_json=result.model_dump_json(),
        )

        if meta_out is not None:
            meta_out["analysis_id"] = analysis_id
            meta_out["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
            meta_out["evidence_map"] = evidence_map
            meta_out["rejected_evidence_ids"] = rejected_ids_all
            meta_out["bq_saved"] = bq_saved

        yield {
            "event": "result",
            "data": result.model_dump(),
        }

    except InvalidTickerError as exc:
        logger.warning(format_log_error("orchestrator", exc, f"ticker={raw_ticker} {exc.message}"))
        yield {
            "event": "error",
            "data": exc.to_error_payload(),
        }
    except VettixError as exc:
        logger.error(format_log_error("orchestrator", exc, f"ticker={raw_ticker} {exc.message}"))
        yield {
            "event": "error",
            "data": exc.to_error_payload(),
        }
    except Exception as exc:
        logger.exception(
            format_log_error(
                "orchestrator",
                exc,
                f"ticker={raw_ticker} 예기치 못한 파이프라인 오류: {exc}",
            )
        )
        yield {
            "event": "error",
            "data": {
                "code": "STREAM_ERROR",
                "message": f"분석 파이프라인 실행 중 오류가 발생했습니다: {type(exc).__name__}: {exc}",
            },
        }


async def run_analysis(
    raw_ticker: str,
    *,
    settings: Settings | None = None,
    repository: BigQueryRepository | None = None,
    verbose: bool = False,
) -> AnalysisRunSummary:
    """analyze_ticker_stream을 소비하여 최종 AnalysisRunSummary를 반환한다(CLI·테스트용)."""
    meta: dict[str, Any] = {}
    final_result: AnalysisResult | None = None
    stream_error: dict[str, Any] | None = None

    async for event_obj in analyze_ticker_stream(
        raw_ticker,
        settings=settings,
        repository=repository,
        meta_out=meta,
    ):
        ev_type = event_obj["event"]
        ev_data = event_obj["data"]
        if ev_type == "progress" and verbose:
            print(f"[progress:{ev_data.get('step')}] {ev_data.get('message')}")
        elif ev_type == "result":
            final_result = AnalysisResult.model_validate(ev_data)
        elif ev_type == "error":
            stream_error = ev_data

    if stream_error is not None:
        raise VettixError(
            str(stream_error.get("message", "Unknown stream error")),
            code=str(stream_error.get("code", "STREAM_ERROR")),
        )
    if final_result is None:
        raise VettixError("스트림이 result 이벤트 없이 종료되었습니다.", code="STREAM_ERROR")

    return AnalysisRunSummary(
        analysis_id=str(meta.get("analysis_id", "")),
        result=final_result,
        elapsed_ms=int(meta.get("elapsed_ms", 0)),
        evidence_map=meta.get("evidence_map", {}),
        rejected_evidence_ids=meta.get("rejected_evidence_ids", []),
        bq_saved=bool(meta.get("bq_saved", False)),
    )


def _cli_main(argv: list[str]) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    ticker = argv[1] if len(argv) > 1 else "NVDA"
    print(f"=== Vettix Phase 2 Orchestrator Standalone CLI ({ticker}) ===")

    try:
        summary = asyncio.run(run_analysis(ticker, verbose=True))
    except VettixError as exc:
        print(f"\n[ERROR] {exc.code}: {exc.message}")
        return 1
    except Exception as exc:
        print(f"\n[ERROR] {type(exc).__name__}: {exc}")
        return 1

    res = summary.result
    print("\n=== 실행 요약 ===")
    print(f"  analysis_id           : {summary.analysis_id}")
    print(f"  ticker                : {res.ticker}")
    print(f"  elapsed_ms            : {summary.elapsed_ms} ms ({summary.elapsed_ms / 1000:.2f}s)")
    print(f"  risk_level            : {res.risk_level}")
    print(f"  reinvestigated        : {res.reinvestigated}")
    print(f"  bq_saved              : {summary.bq_saved}")
    print(f"  evidence_map count    : {len(summary.evidence_map)}")
    print(f"  rejected_evidence_ids : {summary.rejected_evidence_ids}")
    print(f"  catalysts count       : {len(res.catalysts)}")
    print(f"  risks count           : {len(res.risks)}")
    print(f"  chart_events count    : {len(res.chart_events)}")
    print(f"  unmapped_evidences    : {len(res.unmapped_evidences)}")

    print("\n=== evidence_id 매핑 테이블 ===")
    for eid, entry in summary.evidence_map.items():
        print(f"  [{eid}] ({entry.source_type}) {entry.title[:70]} | {entry.url[:90]}")

    print("\n=== 최종 AnalysisResult JSON ===")
    print(json.dumps(res.model_dump(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main(sys.argv))
