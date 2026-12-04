# Vettix Architecture & Contracts (macOS Python 3.12 / BigQuery / Cloud Run)

## 1. 배포 아키텍처 (단일 Cloud Run 서비스)
- **단일 컨테이너 서빙:** 별도 프론트엔드 서버나 Node 빌드 과정 없이, **FastAPI가 API(`/api/v1/*`)와 정적 웹 UI(`frontend/index.html`)를 함께 서빙**한다.
- **이점:** Cloud Run 서비스 1개(`vettix`)로 통합 배포하며, CORS 복잡도와 WebSocket 세션 끊김 문제를 원천 제거한다.

---

## 2. 폴더 구조 (단일 책임 모듈화)
```text
Vettix/
├── PRD.md
├── ARCHITECTURE.md
├── RULES.md
├── AGENTS.md                      # 4대 역할 및 프로젝트 공통 규칙
├── .env.example
├── .gitignore
├── .dockerignore
├── Dockerfile                     # FROM python:3.12-slim (FastAPI + 정적 프론트 통합 배포)
├── requirements.txt               # Python 3.12 의존성
├── .agents/
│   └── agents/                    # Antigravity 사용자 정의 서브에이전트 (4개, 설계·검토 전용)
│       ├── data-quant.md
│       ├── backend-agents.md
│       ├── frontend-chart.md
│       └── sentinel.md
├── contracts/
│   └── system_contract.json       # 역할 간 입출력·API·차트 이벤트 계약 JSON
├── docs/
│   └── outputs/
│       └── design_review.md       # 서브에이전트 설계 검토 결과 리포트
├── backend/
│   ├── app/
│   │   ├── main.py                # FastAPI 앱 초기화, StaticFiles 마운트, 전역 예외 핸들러, 라우터 등록
│   │   ├── config.py              # .env 환경 변수 로드 및 필수 키 검증
│   │   ├── exceptions.py          # 커스텀 예외 클래스 정의 (InvalidTickerError, AgentExecutionError 등)
│   │   ├── schemas.py             # Pydantic v2 입출력 및 차트 이벤트 스키마
│   │   ├── db/
│   │   │   ├── bq_client.py       # BigQuery 클라이언트 초기화 및 테이블 자동 생성(DDL)
│   │   │   └── repository.py      # BigQuery 파라미터화 쿼리 조회 및 적재(Append-Only)
│   │   ├── services/
│   │   │   ├── yfinance_tool.py   # 주가/거래량/재무/뉴스 조회, 차트 기간·변곡점 추출 및 비거래일 날짜 보정(Snap) 도구
│   │   │   └── grounding.py       # Gemini Google Search Grounding 수집 함수
│   │   ├── agents/
│   │   │   ├── base.py            # google-genai 클라이언트, Structured Output, 재시도/로깅 래퍼
│   │   │   ├── catalyst.py        # Catalyst Investigator (Flash)
│   │   │   ├── auditor.py         # Risk & Fact Auditor (Pro) + Python URL 교차 검증
│   │   │   └── orchestrator.py    # 파이프라인 제어, 최대 1회 재조사 루프, SSE 제너레이터, CLI 진입점
│   │   └── routers/
│   │       ├── chart.py           # GET /api/v1/chart/trending (Top 10) & GET /api/v1/chart/{ticker} (1단계 렌더링용 즉시 응답)
│   │       ├── analysis.py        # GET /api/v1/analyze/stream?ticker=... (SSE 2단계 분석 스트림)
│   │       └── metrics.py         # GET /api/v1/metrics (에이전트 성능 로그 집계)
│   └── scripts/
│       └── test_tools.py          # 1단계 Python 도구(yfinance + Grounding) 단독 검증 CLI
└── frontend/
    └── index.html                 # Vanilla JS + Tailwind CDN + TradingView lightweight-charts@4.2.1
```

---

## 3. 역할 분담 및 단방향 의존성 (`contracts/system_contract.json` 기준)
서브에이전트 및 구현 계층은 순환 없는 단방향 의존성을 따른다:
`data-quant` → `backend-agents` → `frontend-chart` → `sentinel`

- **`data-quant`:** `yfinance` 정량·뉴스 수집, `None` 결측 방어, 비거래일 직후 거래일 보정(Snap) 및 `unmapped_evidences` 분리, BigQuery Append-Only 스키마·파라미터화 쿼리.
- **`backend-agents`:** FastAPI 라우터, `google-genai` Structured Output 및 Developer API Key 경계, Flash/Pro 분업 및 최대 1회 재조사 루프, Python URL 교차 검증, `asyncio.to_thread` 블로킹 방지, SSE 예외 처리, 단일 Cloud Run 구성.
- **`frontend-chart`:** 단일 `frontend/index.html`, `lightweight-charts@4.2.1` 2단계 렌더링, 시간 오름차순 마커 오버레이, 비거래일 라벨 표시, 마커 클릭 시 하단 카드 하이라이트, 상태별 UI 처리.
- **`sentinel`:** 문서·계약 충돌 검토, 보안(`.env`/`*.json` 차단), 합성 데이터·URL 환각 방지, 투자 자문 오인 표현 및 면책 문구 검증 (`PASS` / `BLOCKED` / `미검증` 판정).
- **계약 JSON 필수 최상위 키:** `project`, `phase`, `runtime`, `roles`, `invariants`, `api_contract`, `chart_event_schema` (미배포 `cloud_run_service_url`은 반드시 `null` 유지).

---

## 4. 핵심 API 및 데이터 계약
1. **`GET /` (정적 웹 UI):** `frontend/index.html` 반환.
2. **`GET /api/v1/chart/trending` (홈 거래량 상위 Top 10):**
   - `yf.screen("most_actives")`에서 미국 상장 개별 주식(`quoteType == "EQUITY"`, NYSE/NASDAQ)을 필터링해 최근 5거래일(`period="5d"`) 거래량 합산 상위 10개(`symbol`, `name`, `weekly_volume`, `change_pct`)를 반환한다(1시간 서버 인메모리 캐시). 실패 시 `[yfinance_tool] [TrendingFetchError]` 로깅 후 `source: "fallback"`과 기본 티커 목록을 반환한다.
3. **`GET /api/v1/chart/{ticker}` (1단계 즉시 응답):**
   - 성공(200): `{ "ticker", "ohlcv": [{"time": "YYYY-MM-DD", "open", "high", "low", "close", "volume"}], "quant_snapshot": {...}, "ticker_news": [...] }`
   - 실패(400): `{ "code": "INVALID_TICKER", "message": "..." }`
4. **`GET /api/v1/analyze/stream?ticker={ticker}&mode={default|append|refresh}&start_date={YYYY-MM-DD}&end_date={YYYY-MM-DD}` (2단계 SSE — 브라우저 `EventSource` 호환):**
   - `mode`: `default`(24시간 BigQuery 캐시 우선), `append`(기존 결과 제외 목록 기반 누적 추가 탐색 및 URL 비의존 병합), `refresh`(캐시 무시 재분석). `start_date`/`end_date`는 60거래일 범위 내 세부 구간 집중 탐색용 선택 파라미터(`append`와 함께 동작).
   - `event: progress` → `{"step": "...", "message": "..."}`
   - `event: result` → `{"ticker", "risk_level": "LOW|MODERATE|HIGH_RISK|SPECULATIVE", "summary_lines": [...], "catalysts": [...], "risks": [...], "chart_events": [...], "unmapped_evidences": [...], "reinvestigated": bool, "cached": bool, "analyzed_at": "ISO-8601 | null"}` (`unmapped_evidences` 항목은 `reason`: `FUTURE_NON_TRADING_DAY` | `OUT_OF_CHART_RANGE` | `UNDATED`로 분리)
   - `event: error` → `{"code": "...", "message": "..."}` (`INVALID_TICKER`, `INVALID_PARAMETERS` 발생 시에도 브라우저 `EventSource` 호환을 위해 HTTP 200 SSE `event: error` 전송 후 스트림 종료)
5. **`chart_events` 항목 필수 필드 (시간 오름차순 정렬 필수):**
   - `event_id` (`str`, 마커↔우측/하단 상세 카드 1:1 매칭용 고유 식별자), `snapped_date` (`"YYYY-MM-DD"`), `original_date` (`"YYYY-MM-DD"`), `is_non_trading_day` (`bool`), `non_trading_note` (`str | null`, 예: `"주말/비거래일 발생 → 직후 거래일 표기"`), `event_type` (`OFFICIAL` | `ANALYST_MEDIA` | `RUMOR_THEME` | `OFFICIAL_RISK`), `label` (`str`), `url` (`str`).
   - 마커 색상·크기 매핑 (기본 `size: 1`, 카드 역추적 강조 시 `size: 2` + `★` 접두, 저채도 캔들과 분리된 고대비 색상): `OFFICIAL`=진한 파랑(`deep_blue`), `ANALYST_MEDIA`=청록(`teal`), `RUMOR_THEME`=진한 황토(`ochre`), `OFFICIAL_RISK`=진한 자주/마젠타(`magenta`).
6. **`GET /api/v1/metrics`:** `agent_logs`에서 모델별 평균 지연 시간·JSON 파싱 성공률을 집계하고, 재조사 비율(`reinvestigation_rate`)은 `stock_audits.reinvestigated`에서 별도 집계하여 반환.

---

## 5. 의존성 버전 정책 (Python 3.12 & Frontend CDN)
- `opentelemetry` 관련 패키지 임의 고정 금지. 구버전 `google-generativeai` 설치 금지.

### Backend (`requirements.txt`, Python 3.12)
```text
fastapi>=0.115,<1
uvicorn>=0.30,<1
pydantic>=2.9,<3
python-dotenv>=1.0,<2
google-genai>=2.34,<3
google-cloud-bigquery>=3.26,<4
google-auth>=2,<3
httpx[socks]>=0.27,<1
yfinance>=1.8.0
pandas>=2.2,<3
tzdata
```

### Frontend (`frontend/index.html` CDN 고정)
- **TradingView Lightweight Charts:** `https://unpkg.com/lightweight-charts@4.2.1/dist/lightweight-charts.standalone.production.js` (v4.2.1 명시적 고정)
- **Tailwind CSS:** Play CDN 사용 (Node 빌드 미사용)

---

## 6. BigQuery 테이블 명세 (Location: `asia-northeast3`)
데이터셋: `${BQ_DATASET}` (Append-Only `INSERT` 전용)
1. `stock_audits`: `analysis_id` (STRING), `ticker` (STRING), `peak_date` (STRING), `risk_level` (STRING), `reinvestigated` (BOOL), `report_json` (STRING), `created_at` (TIMESTAMP)
2. `agent_logs`: `analysis_id` (STRING), `ticker` (STRING), `agent_name` (STRING), `model_version` (STRING), `latency_ms` (INT64), `token_count` (INT64), `retry_count` (INT64), `json_valid` (BOOL), `error_message` (STRING), `created_at` (TIMESTAMP)

---

## 7. 환경 변수 (`.env.example`)
```env
GCP_PROJECT_ID=YOUR_PROJECT_ID
BQ_DATASET=vettix_dataset
BQ_LOCATION=asia-northeast3
GEMINI_API_KEY=YOUR_ACTUAL_API_KEY
GEMINI_FLASH_MODEL=gemini-3.5-flash-lite
GEMINI_PRO_MODEL=gemini-4-neon
```