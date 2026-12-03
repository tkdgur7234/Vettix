# Vettix Agent Operations & Governance Guide (`AGENTS.md`)

> **단일 기준 문서(SSOT):** 본 문서는 루트의 `PRD.md`, `ARCHITECTURE.md`, `RULES.md`를 단일 기준으로 통합 정리한 에이전트 작업 지침이다.  
> **중복 문서 금지:** 별도의 `docs/project_brief.md` 등 요약 문서를 중복 생성하지 않는다. 세부 요구사항·스키마 충돌 시 `PRD.md` / `ARCHITECTURE.md` / `RULES.md` 원문과 `contracts/system_contract.json`을 우선 대조하고 사용자에게 보고한다.

---

## 1. 프로젝트 목표 및 범위

- **프로젝트 목표:** 미국 주식(NYSE/NASDAQ) 급등·이상 거래량 종목의 재료를 팩트체크하고 재무·오버행 리스크를 감사하는 멀티 에이전트 웹 서비스(**Vettix**)를 구축한다.
- **핵심 사용자 흐름 (2단계 렌더링):**
  1. **1단계(즉시 응답):** 사용자가 미국 주식 티커를 입력하면 `yfinance` 기반 일간 캔들스틱·거래량 차트와 핵심 정량 지표(등락률, 거래량 배수, 시총, 현금/부채 등)를 즉시 출력한다.
  2. **2단계(SSE 스트리밍 → 마커 오버레이):** 브라우저 `EventSource`로 멀티 에이전트 분석(재료 탐색 → 재무/오버행 감사 → 조건부 최대 1회 재조사) 진행 상황을 실시간 표시하고, 완료 시 날짜가 확인된 이벤트를 차트 마커로 합성하며 하단에 팩트체크 리포트 및 검증된 출처 URL 카드를 출력한다.
- **명시적 제외 범위 (Out-of-Scope — 구현 금지):**
  - 실시간 장전/장후(Pre/After-market) 틱 데이터·호가창 연동 및 SEC EDGAR API 직접 연동
  - 한국 주식(코스피/코스닥) 및 암호화폐 지원
  - 매수/매도 투자 자문 및 목표주가 제시 (재료 확인 여부·리스크 등급만 제공하며, 화면 하단에 투자 책임 면책 문구 고정)

---

## 2. 확정 기술 스택 및 배포 아키텍처

| 영역 | 확정 기술 스택 및 제약 |
| :--- | :--- |
| **Runtime** | Python 3.12 |
| **Backend & Serving** | FastAPI (API `/api/v1/*` + 정적 웹 UI `frontend/index.html` 통합 서빙, Node 빌드 및 별도 프론트 서버 미사용) |
| **Frontend** | Vanilla JS + Tailwind Play CDN + TradingView `lightweight-charts@4.2.1` (CDN v4.2.1 명시적 고정) |
| **Quantitative Data** | `yfinance`, `pandas` |
| **AI & Grounding** | `google-genai` (Developer API Key 인증, 구버전 `google-generativeai` 설치 금지), Google Search Grounding, Pydantic `response_schema` 기반 Structured Output 강제<br>- Flash: `GEMINI_FLASH_MODEL=gemini-3.5-flash-lite` (Catalyst Investigator)<br>- Pro: `GEMINI_PRO_MODEL=gemini-4-neon` (Risk & Fact Auditor) |
| **Database** | Google BigQuery (`asia-northeast3`, Append-Only `INSERT` 전용, `stock_audits` / `agent_logs`, 파라미터화 쿼리 필수) |
| **Deployment** | 단일 Cloud Run 서비스(`vettix`, `asia-northeast3`), 루트 `Dockerfile` (`FROM python:3.12-slim`) |
| **의존성 금지** | `opentelemetry` 관련 패키지 임의 고정 금지, 구버전 `google-generativeai` 금지 |

---

## 3. 4대 역할 및 단방향 의존성

모든 설계 검토와 구현 계층은 순환 없는 단방향 의존성을 엄격히 따른다:

```text
data-quant  →  backend-agents  →  frontend-chart  →  sentinel
```

| 역할 | 책임 범위 | 주요 산출물 / 대상 모듈 |
| :--- | :--- | :--- |
| **`data-quant`** | `yfinance` 일봉(60거래일)·재무·뉴스 수집, 최근 20거래일 미존재 시 Gatekeeper 차단, 결측치 `None` 유지, 비거래일(미국 동부시간 ET 기준) 직후 거래일 보정(`snapped_date`) 및 `unmapped_evidences` 분리, BigQuery Append-Only 스키마·파라미터화 쿼리 | `.agents/agents/data-quant.md`<br>`backend/app/services/yfinance_tool.py`<br>`backend/app/db/{bq_client,repository}.py` |
| **`backend-agents`** | FastAPI 라우터(`/`, `/api/v1/chart/{ticker}`, `/api/v1/analyze/stream`, `/api/v1/metrics`), `google-genai` Structured Output 및 Developer API Key 경계, Flash/Pro 분업, 최대 1회 조건부 재조사 루프, Python URL 교차 검증, `asyncio.to_thread` 블로킹 방지, SSE 예외 처리, 단일 Cloud Run(`vettix`) 구성 | `.agents/agents/backend-agents.md`<br>`backend/app/{main,config,exceptions,schemas}.py`<br>`backend/app/services/grounding.py`<br>`backend/app/agents/{base,catalyst,auditor,orchestrator}.py`<br>`backend/app/routers/{chart,analysis,metrics}.py`<br>`Dockerfile`, `requirements.txt` |
| **`frontend-chart`** | 단일 `frontend/index.html`, `lightweight-charts@4.2.1` 2단계 렌더링, 마커 `time` 오름차순 정렬 후 `setMarkers` 오버레이, 비거래일 라벨 및 원래 발생일 표기, 마커 클릭 시 하단 카드 스크롤·하이라이트, 7가지 UI 상태 명시적 렌더링, 상대 경로 API 호출 | `.agents/agents/frontend-chart.md`<br>`frontend/index.html` |
| **`sentinel`** | 문서·계약 충돌 검토, 인증/시크릿 보안(`.env`, `.venv/`, `*.json` 차단 및 `!contracts/*.json` 예외), 합성 데이터·URL 환각 방지, 투자 자문 오인 표현 및 면책 문구 검증. 모든 검토는 `PASS` / `BLOCKED` / `미검증` 중 하나로 판정 | `.agents/agents/sentinel.md`<br>`docs/outputs/design_review.md` |

- **역할 간 계약 JSON (`contracts/system_contract.json`):**
  - 필수 최상위 키: `project`, `phase`, `runtime`, `roles`, `invariants`, `api_contract`, `chart_event_schema`
  - 미배포 상태의 `cloud_run_service_url`은 반드시 `null`로 유지한다.

---

## 4. 멀티 에이전트 파이프라인 요약

1. **Step 0 (Python Gatekeeper):** 티커 대문자 정규화. 최근 20거래일 데이터 미존재 시 LLM 호출 없이 즉시 `InvalidTickerError`(`INVALID_TICKER`) 반환.
2. **Step 1 (`yfinance_tool.py`):** 60거래일 `ohlcv`, `quant_snapshot`(등락률, 거래량 배수, 시총, 현금, 부채, 순이익, `peak_date`), `ticker_news` 수집. 결측 필드는 `None` 유지.
3. **Step 2 (`catalyst.py` — Flash + Grounding):** `CatalystReport` 생성(`OFFICIAL` / `ANALYST_MEDIA` / `RUMOR_THEME` + 출처 URL). JSON 파싱 실패 시 `agent_logs` 기록 후 최대 1회 재호출.
4. **Step 3 (`auditor.py` — Pro + Grounding + Python):** 모순·오버행 리스크 감사 및 인용 URL이 `ticker_news` 또는 Grounding `grounding_chunks`에 실존하는지 Python 코드로 교차 검증(미존재 URL 제거 후 재조사 트리거).
5. **Step 4 (`orchestrator.py` — Gate):** `OFFICIAL` 근거 부재 또는 핵심 호재 URL 검증 실패 시 구체적 후속 질문으로 **최대 1회** 재조사 지시. 재실패 시 `"확인된 공식 재료 없음 (투기적 수급 가능성)"` 확정.
6. **Step 5 (날짜 보정기 + BigQuery 적재):** `chart_events`(시간 오름차순)와 `unmapped_evidences` 분리 후 BigQuery Append-Only `INSERT` 수행. 적재 실패 시 서버 로그만 남기고 최종 리포트 JSON은 정상 반환.

---

## 5. 핵심 불변 규칙 (Invariants)

### 5.1 에이전트 거버넌스 및 정직성 규칙
1. **합성(Mock) 데이터 출력 금지:** `yfinance`, Gemini API, BigQuery의 실제 응답 대신 더미·하드코딩 데이터를 실제 결과처럼 출력하거나 보고하지 않는다. 호출 실패 시 에러 원인을 그대로 보고한다.
2. **미확인 UI·API 상태 성공 단정 금지:** 직접 확인할 수 없는 UI 상태(예: Antigravity `Customizations → Installed → Custom Agents` 인식 여부)나 호출하지 않은 서브에이전트·외부 API·배포 상태를 `성공` 또는 `완료`로 단정하지 않는다.
3. **실제 실행 vs 모의 역할 분석 엄격 구분:** 서브에이전트를 실제 하위 세션(`invoke_subagent`)으로 실행한 결과만 `실행`으로 보고하고, 메인 에이전트가 역할 관점으로 직접 작성한 내용은 반드시 `모의 역할 분석`으로 구분 표기한다.
4. **기존 타 프로젝트 코드 복사 금지:** 이전 타 프로젝트(TrueBuy 등)의 코드·서버·프롬프트를 임의로 복사하거나 재사용하지 않고 Vettix SSOT 문서 기준으로 신규 작성한다.
5. **가정·미정 사항 분리 보고 및 Sentinel 3단계 판정:** 문서에 없는 보완·가정 내용은 작업 보고 시 `가정/미정 사항`으로 분리 표기하며, Sentinel 검증 결과는 반드시 `PASS` / `BLOCKED` / `미검증` 중 하나로 판정한다.
6. **단계별 범위 및 수정 잠금:** 현재 단계에서 지시받은 파일만 생성·수정한다. 이전 단계에서 검증·커밋된 파일은 명시적 요청 없이 수정하지 않는다.

### 5.2 데이터·SDK·비동기·보안 규칙
7. **`yfinance` 결측치 `None` 유지:** 재무제표 누락 필드는 절대 `0`으로 치환하지 않고 `None`으로 유지하며, LLM 프롬프트에는 `"데이터 확인 불가"`로 전달한다.
8. **비거래일 날짜 보정(`snapped_date`) 및 원래 발생일(`original_date`) 표기:**
   - 이벤트 발생일(미국 동부시간 ET 기준)이 주말·공휴일이면 차트의 **직후 거래일**(`snapped_date`)로 보정하되, `is_non_trading_day: true`, `original_date`, `non_trading_note`를 JSON과 UI 카드에 반드시 유지·표기한다.
   - 차트 마지막 거래일보다 미래인 비거래일 최신 뉴스(직후 거래일 미도래)나 날짜를 확인하지 못한 자료는 차트 마커로 억지 매핑하지 않고 `unmapped_evidences`로 분리한다.
9. **SDK 및 비동기 경계:** `from google import genai`(Developer API Key)만 사용하며, 동기 라이브러리(`yfinance`, `google-cloud-bigquery`)는 FastAPI `async def` 내부에서 반드시 `await asyncio.to_thread(...)`로 감싼다.
10. **SQL 인젝션 및 시크릿 차단:** BigQuery 조회 시 `bigquery.QueryJobConfig(query_parameters=[...])` 파라미터화 쿼리를 강제한다. `.gitignore`와 `.dockerignore`에서 `.env`, `.venv/`, `*.json`(단, `!contracts/*.json` 예외)을 차단한다.

### 5.3 프론트엔드 및 예외 처리 규칙
11. **차트 및 프론트 방어 규칙:** `lightweight-charts@4.2.1` 고정, `setMarkers` 호출 전 `time` 오름차순 정렬 필수, API 호출은 상대 경로(`/api/v1/...`)만 사용, 마커 클릭 시 좌표 팝업 대신 하단 이벤트 상세 카드 스크롤·하이라이트, 7가지 UI 상태(초기 / 차트 로딩 / SSE 분석 중 / 분석 완료 / `INVALID_TICKER` / 네트워크·SSE 오류 / 빈 근거·`unmapped`) 명시적 처리.
12. **예외 로깅 및 SSE 안전 종료:** 모든 예외는 조용히 삼키지 않고 `[모듈명] [에러유형] [상세내용]` 형식으로 로깅한다. SSE 제너레이터 전체는 `try ... except Exception`으로 감싸 예외 시 `event: error` 전송 후 안전 종료한다.

---

## 6. 단계별 작업 통제 및 승인·검증 게이트

- **설계 및 서브에이전트 구성 단계 금지 작업:**
  - 패키지 설치(`pip install` 등), `yfinance`/Gemini/BigQuery 외부 호출, BigQuery 실테이블 조작, Docker 빌드, Cloud Run 배포, 무단 터미널 실행을 금지한다.
- **저장 전 승인 + 저장 후 파일 재읽기 검증 게이트:**
  - 설계 문서(`AGENTS.md` 등), 서브에이전트 정의 파일(`.agents/agents/*.md`), 계약 JSON(`contracts/system_contract.json`), 분기가 복잡한 모듈(`orchestrator.py`, `auditor.py`, `frontend/index.html`)은 **반드시 저장 전 전체 초안 또는 함수 시그니처를 채팅으로 제시해 사용자 승인을 받은 뒤 저장**한다.
  - 파일 저장 직후 반드시 해당 파일을 **다시 읽어(`read_file`)** 내용 누락·손상 여부를 확인하고 보고한다.
- **단독 CLI 검증 규칙 (구현 단계):**
  - 프론트엔드 연동 전 `python -m backend.app.agents.orchestrator "NVDA"`로 전체 파이프라인을 단독 검증할 수 있도록 구현한다.
