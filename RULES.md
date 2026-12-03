# Vettix Vibe Coding & Agent Governance Rules

## 1. 에이전트 작업 통제 및 거버넌스 규칙 (최우선)
- **신규 구현 원칙:** 이전 타 프로젝트(TrueBuy 등)의 코드·서버·프롬프트를 임의로 복사하거나 재사용하지 않고, Vettix 문서 기준으로 신규 작성한다.
- **합성(가짜) 데이터 출력 금지:** 테스트나 실행 시 실제 `yfinance`, Gemini API, BigQuery 응답 대신 더미(Mock) 또는 하드코딩된 데이터를 실제 결과처럼 출력·보고하지 않는다. 호출이 실패하면 에러 원인을 그대로 보고한다.
- **미확인 상태 단정 금지:** 에이전트가 직접 확인할 수 없는 UI 상태(예: Antigravity `Customizations → Installed → Custom Agents` 인식 여부)나 호출하지 않은 서브에이전트·외부 API 결과를 '성공' 또는 '완료'로 단정하지 않는다.
- **실제 실행 vs 모의 분석 엄격 구분:** 서브에이전트 활용 시 실제 하위 세션(`invoke_subagent`)으로 실행된 결과만 `실행`으로 보고하고, 메인 에이전트가 직접 작성한 내용은 반드시 `모의 역할 분석`으로 구분한다.
- **단계별 범위 및 수정 잠금:** 각 단계에서 지시받은 파일만 생성·수정한다. 이전 단계에서 검증과 커밋이 완료된 파일은 명시적 요청 없이 수정하지 않는다.
- **저장 전 승인 + 저장 후 재읽기 검증 게이트:** 설계 문서, 서브에이전트 `.md`, 계약 JSON, 분기가 복잡한 모듈(`orchestrator.py`, `auditor.py`, `frontend/index.html`)은 저장 전 초안 또는 함수 시그니처를 채팅으로 먼저 제시해 승인을 받은 뒤 저장하고, 저장 후 파일을 다시 읽어 누락 여부를 확인한다.
- **단계별 금지 작업 준수:** 설계·검토 단계에서는 패키지 설치, 외부 API 호출, Docker 빌드, Cloud Run 배포, BigQuery 실테이블 조작을 금지한다.
- **가정 및 미정 사항 분리 보고:** 문서에 명시되지 않아 임의로 가정하거나 보완한 로직은 작업 완료 보고 시 `가정 사항`으로 별도 명시한다.
- **Sentinel 3단계 판정:** 보안·출처·규칙·요구사항 충돌 검토 결과는 반드시 `PASS` / `BLOCKED` / `미검증` 중 하나로 분류한다.

---

## 2. SDK, 비동기 및 데이터 처리 원칙
- **Gemini SDK:** 반드시 `from google import genai`(Developer API Key 인증)만 사용한다. 모든 에이전트 호출은 Pydantic 모델을 `response_schema`로 전달해 JSON 출력을 강제한다. Google Search Grounding과 `response_schema`의 결합은 Phase 1 `test_tools.py` 실검증 게이트를 두며, 단일 호출 비호환이 확인되면 2-Pass(`services/grounding.py` 검색 수집 → `agents/*` Structured Output 구조화)로 분리한다.
- **블로킹 방지:** `yfinance`와 `google-cloud-bigquery`는 동기(Sync) 라이브러리이므로 FastAPI `async def` 내부에서는 반드시 `await asyncio.to_thread(...)`로 감싼다. `google-genai` 호출 역시 `async def` 내부에서 이벤트 루프 블로킹을 막기 위해 반드시 `client.aio` 비동기 클라이언트 또는 `await asyncio.to_thread(...)`를 사용한다.
- **결측치 처리:** `yfinance` 재무제표의 누락 필드는 절대 `0`으로 치환하지 않고 `None`으로 유지하며, 에이전트 프롬프트에 `"데이터 확인 불가"`로 전달한다.
- **비거래일 날짜 보정:** 주말·공휴일 이벤트는 차트의 직후 거래일로 보정하되 `is_non_trading_day=True`와 원래 발생일(`original_date`)을 반드시 유지한다. 직후 거래일이 아직 존재하지 않는 최신 비거래일 이벤트(`FUTURE_NON_TRADING_DAY`), 차트 시작일 이전 과거 이벤트(`original_date < ohlcv[0].time`, 첫 거래일 스냅 금지, `OUT_OF_CHART_RANGE`), 날짜 미확인 자료(`UNDATED`)는 차트에 억지 매핑하지 않고 `unmapped_evidences`로 분리한다.
- **SQL 인젝션 방지:** BigQuery 조회 시 반드시 `bigquery.QueryJobConfig(query_parameters=[...])` 파라미터화 쿼리를 사용한다.

---

## 3. 프론트엔드 (TradingView `lightweight-charts`) 바이브 코딩 방어 규칙
- **버전 고정:** `frontend/index.html`에서 반드시 `lightweight-charts@4.2.1` CDN을 사용한다(v5 API 변경으로 인한 `setMarkers` 오류 방지).
- **마커 정렬 필수:** `candlestickSeries.setMarkers(markers)` 호출 전, 모든 마커 배열을 `time` 오름차순으로 정렬한다.
- **상대 경로 API 호출:** 프론트엔드 JS는 `http://localhost:8000`을 하드코딩하지 않고 상대 경로(`/api/v1/chart/...`, `/api/v1/analyze/stream?ticker=...`)만 호출한다.
- **인터랙션 단순화:** 차트 위 마커 클릭 시 복잡한 좌표 계산 팝업 대신 고유 식별자 `event_id` 기준으로 우측(모바일은 하단)의 해당 이벤트 상세 카드로 스크롤·하이라이트한다.
- **결측치 `null`→`0` 치환 금지:** JS에서 `val || 0`, `Number(null)` 등으로 결측치를 `0`으로 변환하지 않고, `null`/`undefined`를 명시적으로 분기해 `"데이터 확인 불가"`로 표시한다.
- **XSS 및 링크 보안:** API·LLM 텍스트의 DOM 삽입은 `textContent`만 사용(`innerHTML` 금지)하고, 모든 외부 출처 URL은 `https?://` 스킴 검증 및 `target="_blank" rel="noopener noreferrer"`를 강제한다.
- **SSE 수명주기 및 중복 요청 방지:** `event: result`·`event: error`·`onerror` 수신 및 신규 티커 재조회 시 즉시 `eventSource.close()`를 호출하고, `AbortController`와 요청 세대 ID로 연속 검색 경쟁 상태를 차단한다.
- **1·2단계 오류 상태 분리:** 1단계 차트 조회 실패(전체 오류 화면)와 2단계 SSE 분석 실패(1단계 차트·정량 지표 유지 + 분석 패널 오류·재시도)를 분리 처리한다.

---

## 4. 예외 처리 및 로깅 규칙
모든 예외는 조용히 넘기지 않고 `logging`으로 `[모듈명] [에러유형] [상세내용]`을 남긴다.
1. **유효하지 않은 티커:** Step 0 Gatekeeper에서 미국 상장 주식(NYSE/NASDAQ) 도메인 검증(`.KS`/`.KQ`/`-USD` 등 비미국·암호화폐 차단 및 `yfinance` `quoteType`/`exchange` 확인)을 수행하며, 도메인 미충족 또는 최근 20거래일 데이터가 비어 있으면 즉시 `InvalidTickerError`를 발생시켜 LLM 호출을 차단한다.
2. **Gemini JSON 파싱 실패:** `agents/base.py`에서 `ValidationError`, `JSONDecodeError`를 잡아 `agent_logs`에 `json_valid=False`로 기록하고 최대 1회 재호출한다.
3. **URL 교차 검증:** `auditor.py`에서 Catalyst(초기·재조사)·Auditor·`chart_events`·`unmapped_evidences`의 모든 인용 URL 전수가 실제 `yfinance` 뉴스 또는 Grounding `grounding_chunks`에 존재하는지 Python 코드로 대조한다. Grounding 리다이렉트 URL 차이를 방지하기 위해 수집 증거 목록 기반 원문/인덱스 매칭 전략을 적용하고, 미존재 URL은 제거하거나 재조사 트리거로 넘긴다.
4. **SSE 스트리밍 예외:** 제너레이터 전체를 `try ... except Exception`으로 감싸 예외 시 `event: error`를 전송하고 안전하게 종료한다. `/api/v1/analyze/stream`에서 `INVALID_TICKER` 발생 시에도 HTTP 200 SSE `event: error` (`{"code": "INVALID_TICKER", "message": "..."}`)를 전송한 뒤 스트림을 종료한다.
5. **BigQuery 적재 실패:** `repository.py`는 `insert_rows_json()` 호출 후 반환된 에러 리스트를 반드시 검사하고, 에러가 존재하면 `[repository] [BigQueryInsertError] [상세내용]` 형식으로 로깅한다. 적재 오류가 발생해도 완성된 리포트 JSON은 사용자에게 정상 반환한다.

---

## 5. Docker, Cloud Run 및 단독 CLI 검증 규칙
- **Dockerfile (단일 서비스 통합):** 루트 `Dockerfile`에서 `FROM python:3.12-slim` 사용. 레이어 캐시를 위해 `COPY requirements.txt .` → `RUN pip install --no-cache-dir -r requirements.txt` → `COPY . .` 순서를 지키고, `CMD ["sh", "-c", "uvicorn backend.app.main:app --host 0.0.0.0 --port ${PORT:-8080}"]`로 실행한다.
- **Cloud Run 배포 (Apple Silicon macOS 기준):** `gcloud run deploy vettix --source . --region asia-northeast3 --allow-unauthenticated`
- **인증 보안:** `.gitignore`와 `.dockerignore`에 `.env`, `.venv/`, `*.json`(단, `!contracts/*.json` 예외)을 설정해 인증 파일이 저장소나 이미지에 포함되지 않도록 차단한다.
- **단독 CLI 테스트:** 프론트엔드 연동 전 `python -m backend.app.agents.orchestrator "NVDA"`로 터미널에서 전체 파이프라인을 단독 검증할 수 있게 구현한다.