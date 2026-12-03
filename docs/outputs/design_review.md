# Vettix 설계 및 서브에이전트 검토 리포트 (`docs/outputs/design_review.md`)

> **문서 목적:** Vettix 설계·서브에이전트 구성 단계(`design_and_subagent_setup`)의 산출물, 4대 역할 서브에이전트 실제 호출 현황, 1차 검토 `BLOCKED` 4건(`A-3`, `A-4`, `C-2`, `D-2`) 개정 반영 이력 및 2차 Sentinel 최종 3단계(`PASS` / `BLOCKED` / `미검증`) 판정 결과를 단일 기록으로 정리한다.  
> **단계 제약 준수:** 본 리포트 작성 및 검토 전 과정에서 외부 API 호출, 패키지 설치, 소스코드 작성, 터미널 실행, 합성(Mock) 데이터 생성을 일절 수행하지 않았다.

---

## 1. 메타데이터

| 항목 | 값 |
| :--- | :--- |
| **프로젝트명** | Vettix (미국 주식 급등·이상 거래량 종목 재료 팩트체크 및 리스크 감사 멀티 에이전트 웹 서비스) |
| **실행 날짜** | `2026-12-03` (KST, 기준 시각 `2026-12-03 16:43 +09:00`) |
| **프로젝트 루트 경로** | `/Users/carpediem/Desktop/Vettix` |
| **Antigravity App 버전** | `확인 불가` (에이전트가 데스크톱 앱 버전을 직접 조회할 수 없음) |
| **대상 단계 (`phase`)** | `design_and_subagent_setup` (`contracts/system_contract.json` 기준) |
| **검토 방식** | 읽기 전용 정적 설계·보안·계약 검토 (4대 서브에이전트 단방향 의존성 순차 `invoke_subagent` 실행) |

---

## 2. 설계 산출물 목록

### 2.1 핵심 설계 산출물 (6건)

| 파일 경로 | 구분 | 역할 및 요약 | 현재 상태 |
| :--- | :--- | :--- | :--- |
| `AGENTS.md` | 운영·거버넌스 지침 | 4대 역할, 단방향 의존성, 파이프라인, 불변 규칙, 승인·검증 게이트 통합 가이드 | 존재 확인 (1차 4개 파일 개정 범위 외 — 후속 동기화 필요, `S-4`) |
| `.agents/agents/data-quant.md` | 커스텀 서브에이전트 정의 | `yfinance` 정량·뉴스 수집, Gatekeeper, `None` 결측 보존, ET 비거래일 보정·`unmapped_evidences`, BigQuery Append-Only·파라미터화 쿼리 검토용 (읽기 전용) | 존재 확인 (1차 4개 파일 개정 범위 외 — 후속 동기화 필요, `S-4`) |
| `.agents/agents/backend-agents.md` | 커스텀 서브에이전트 정의 | FastAPI 통합 서빙·라우터, `google-genai` Structured Output, Flash/Pro·최대 1회 재조사, URL 교차 검증, 비동기 격리, SSE 예외, Dockerfile/Cloud Run 검토용 (읽기 전용) | 존재 확인 (1차 4개 파일 개정 범위 외 — 후속 동기화 필요, `S-4`) |
| `.agents/agents/frontend-chart.md` | 커스텀 서브에이전트 정의 | 단일 `frontend/index.html`, `lightweight-charts@4.2.1` 고정, 2단계 렌더링·오름차순 마커, 비거래일 라벨, 하단 카드 인터랙션, 상대 경로 API, 7가지 UI 상태·면책 문구 검토용 (읽기 전용) | 존재 확인 (1차 4개 파일 개정 범위 외 — 후속 동기화 필요, `S-4`) |
| `.agents/agents/sentinel.md` | 커스텀 서브에이전트 정의 | 문서·계약 충돌, 시크릿·인증 차단, BigQuery SQL 인젝션 방지, 합성 데이터·환각·정직성, 투자 자문 오인 표현 차단 및 3단계(`PASS`/`BLOCKED`/`미검증`) 감사 전용 (읽기 전용) | 존재 확인 (1차 4개 파일 개정 범위 외 — 후속 동기화 필요, `S-4`) |
| `contracts/system_contract.json` | 역할 간 시스템 계약 JSON | 필수 7개 최상위 키(`project`, `phase`, `runtime`, `roles`, `invariants`, `api_contract`, `chart_event_schema`) 및 `cloud_run_service_url: null` 유지 | 존재 확인 (1차 `BLOCKED` 4건 해소 개정 반영 완료) |

### 2.2 함께 검토된 SSOT 기준 문서 및 기반 설정 파일

- **기준 문서 (SSOT — 1차 `BLOCKED` 4건 해소 개정 반영 완료):** `PRD.md`, `ARCHITECTURE.md`, `RULES.md`
- **기반 설정 파일 (존재 확인):** `.gitignore` (`.env`, `.venv/`, `*.json`, `!contracts/*.json` 차단 규칙 반영), `.env.example` (자리표시자 6개 키 전용, 실제 시크릿 미노출), `requirements.txt` (`ARCHITECTURE.md` 11개 패키지 및 `tzdata` 일치, 금지 패키지 미포함)
- **중복 문서 미생성 확인:** `docs/project_brief.md` 미존재 확인 (`AGENTS.md` 중복 문서 금지 원칙 준수)

---

## 3. 서브에이전트 호출 현황

단방향 의존성(`data-quant` → `backend-agents` → `frontend-chart` → `sentinel`) 순서대로 4개 커스텀 서브에이전트를 실제 하위 세션(`invoke_subagent`)으로 순차 호출하여 개정된 문서에 대한 2차 설계·보안 감사를 수행했다.

| 순서 | 역할 (`TypeName`) | 호출 상태 | 세션 ID (`conversationId`) | 실행 근거 |
| :---: | :--- | :---: | :--- | :--- |
| 1 | `data-quant` | **`실행`** | `287c8b47-1ec1-48dc-90db-e1d3aeb82d91` | `invoke_subagent` 읽기 전용 세션 실행 완료. `PRD.md`, `ARCHITECTURE.md`, `RULES.md`, `AGENTS.md`, `contracts/system_contract.json`, `.agents/agents/data-quant.md`, `requirements.txt` 직접 열람 후 `A-4`·`C-2`·`D-2` 반영 확인 및 잔여 동기화·리스크 리포트 반환. |
| 2 | `backend-agents` | **`실행`** | `36f1d667-af59-4400-a766-5706d9a642cb` | 상위 `data-quant` 리포트를 인계받아 `invoke_subagent` 읽기 전용 세션 실행 완료. SSOT 4종, `AGENTS.md`, `.agents/agents/backend-agents.md`, `requirements.txt`, `.env.example`, `.gitignore` 열람 및 `Dockerfile`/`.dockerignore` 미존재 확인 후 `A-3`·`A-4`·`D-2`·`C-2` 연계 검토 리포트 반환. |
| 3 | `frontend-chart` | **`실행`** | `e9d1a8bc-b991-47c2-8709-28dfe895df36` | 상위 `data-quant`·`backend-agents` 리포트를 인계받아 `invoke_subagent` 읽기 전용 세션 실행 완료. SSOT 4종, `AGENTS.md`, `.agents/agents/frontend-chart.md` 열람 및 `frontend/index.html` 미존재 확인 후 `A-3`·`D-2` 프론트엔드 방어·UI 계약 검토 리포트 반환. |
| 4 | `sentinel` | **`실행`** | `9d7bfb54-1308-4574-9929-2d2836274a14` | 상위 3개 역할 리포트 및 1차 `BLOCKED` 4건 개정 내역을 인계받아 `invoke_subagent` 읽기 전용 세션 실행 완료. 전체 문서·설정 파일 열람 및 미생성 파일 확인 후 `A-3`·`A-4`·`C-2`·`D-2` 재판정 및 총 13개 항목(`PASS` 8 / `BLOCKED` 1 / `미검증` 4) 최종 감사 리포트 반환. |

> **참고 (1차 검토 세션 이력 구분):** 이전 대화(8단계 1차 검토)의 개별 서브에이전트 세션 ID는 현재 대화 컨텍스트에 보관되어 있지 않아 임의로 추정·기재하지 않았다. 위 표의 세션 ID 4건은 1차 `BLOCKED` 4건 해소 개정 반영 후 **본 세션에서 실제 `invoke_subagent`로 실행된 2차 재검증 세션**의 실제 식별자이며, 모의 역할 분석이 아닌 실제 실행 결과이다.

### 사용자 육안 확인 항목 (에이전트 직접 조회 불가 — 사용자 확인 결과 기록)

- **Antigravity UI `Custom Agents` 패널 육안 확인 결과:** Antigravity App UI(`Customizations → Installed → Custom Agents`) 목록에 워크스페이스 커스텀 에이전트는 표시되지 않았음(**0건**, Global 에이전트만 표시). 다만 `invoke_subagent` 런타임 호출은 4개 역할(`data-quant`, `backend-agents`, `frontend-chart`, `sentinel`) 모두 정상 실행 확인됨.

---

## 4. 역할별 주요 검토 내용 및 충돌·개정 이력

### 4.1 1차 검토 `BLOCKED` 4건 (`A-3`, `A-4`, `C-2`, `D-2`) 및 개정 반영 이력

1차 검토에서 발견된 `BLOCKED` 4건을 해소하기 위해 사용자 승인 하에 **4개 기준 파일(`PRD.md`, `ARCHITECTURE.md`, `RULES.md`, `contracts/system_contract.json`)**이 개정되었으며(`requirements.txt`의 `tzdata` 포함), 2차 Sentinel 재감사 결과 **개정 4개 SSOT 기준으로 4건 모두 `PASS`로 해소 확인**되었다.

| 1차 ID | 주요 발견 충돌·누락 (개정 전) | 반영된 개정 사항 (개정 4개 SSOT + `requirements.txt`) | 2차 재판정 |
| :---: | :--- | :--- | :---: |
| **`A-3`** | - 마커 색상 3종만 명시 (`ANALYST_MEDIA` 미정)<br>- `chart_events`에 고유 식별자 부재(동일 날짜 복수 이벤트 1:1 매칭 불가)<br>- `/api/v1/analyze/stream`의 `INVALID_TICKER` 응답 규약 미명시<br>- `/api/v1/metrics`가 `agent_logs` 단일 집계로 재조사 비율까지 포함 서술 | - `PRD.md` L20·L48, `ARCHITECTURE.md` L83-84, `RULES.md` L29, `system_contract.json` L202·L413-423: **`ANALYST_MEDIA=파랑(blue)`** 4종 색상 확정 및 고유 **`event_id`** 필수 필드·1:1 매칭 추가<br>- `ARCHITECTURE.md` L81, `RULES.md` L42, `system_contract.json` L218·L309-317: SSE `INVALID_TICKER` 시 **HTTP 200 SSE `event: error` (`{"code":"INVALID_TICKER","message":"..."}`) 전송 후 스트림 종료** 확정<br>- `ARCHITECTURE.md` L85, `system_contract.json` L377-382: `/api/v1/metrics`를 `agent_logs`(지연 시간·JSON 파싱 성공률) + **`stock_audits.reinvestigated`(재조사 비율)** 별도 집계로 정합화 | **`PASS`** |
| **`A-4`** | - Step 0 Gatekeeper가 최근 20거래일 미존재만 차단(비미국·암호화폐 도메인 검증 미명시)<br>- `python:3.12-slim` 환경에서 `ZoneInfo("America/New_York")`용 `tzdata` 누락<br>- `google-genai` 호출의 `async def` 비동기 격리 및 Grounding + `response_schema` 결합 호환성 게이트 미명시 | - `PRD.md` L35, `RULES.md` L39, `system_contract.json` L185-186·L251·L324: 미국 상장 주식(NYSE/NASDAQ) 도메인 검증(`.KS`/`.KQ`/`-USD` 차단 및 `yfinance` `quoteType`/`exchange` 확인) 추가<br>- `ARCHITECTURE.md` L104, `requirements.txt` L11, `system_contract.json` L43-44: **`tzdata`** 패키지 및 `America/New_York` 기준 명시<br>- `RULES.md` L17-18, `system_contract.json` L21·L214: **`google-genai`의 `client.aio` 또는 `await asyncio.to_thread(...)`** 격리 강제, Grounding+`response_schema`의 **Phase 1 `test_tools.py` 실검증 게이트 및 비호환 시 2-Pass 분리** 규칙 추가 | **`PASS`** |
| **`C-2`** | - `stock_audits.report_json` 타입이 `JSON/STRING` 이중 표기<br>- `repository.py`의 `insert_rows_json()` 반환 에러 리스트 검사 및 표준 에러 로깅 형식 미명시 | - `ARCHITECTURE.md` L115, `system_contract.json` L35: `stock_audits.report_json`을 **`STRING` 단일 타입**으로 확정<br>- `RULES.md` L43, `system_contract.json` L36-37·L218: `insert_rows_json()` 반환 에러 리스트 필수 검사 및 에러 시 **`[repository] [BigQueryInsertError] [상세내용]`** 로깅 후 최종 리포트 정상 반환 명시 | **`PASS`** |
| **`D-2`** | - URL 교차 검증 대상이 `CatalystReport` 중심으로만 서술(리다이렉트 URL 대조 전략 미명시)<br>- `original_date < ohlcv[0].time` 과거 이벤트의 첫 거래일 억지 스냅 방지 및 분리 사유 코드 누락<br>- 프론트엔드 `null`→`0` 치환 금지, XSS/링크 보안, `EventSource` 수명주기·경쟁 상태 차단, 1·2단계 오류 상태 분리 미명시 | - `PRD.md` L38, `RULES.md` L41, `system_contract.json` L189-190: **Catalyst(초기·재조사)·Auditor·`chart_events`·`unmapped_evidences` 전수 URL** Python 교차 검증 및 Grounding 리다이렉트 URL 원문/인덱스 대조 전략 반영<br>- `PRD.md` L46, `ARCHITECTURE.md` L80, `RULES.md` L20, `system_contract.json` L210·L350-357·L411: **`OUT_OF_CHART_RANGE`**(`original_date < ohlcv[0].time`, 첫 거래일 스냅 금지) 포함 **3종 `unmapped_evidences` 사유(`FUTURE_NON_TRADING_DAY`, `OUT_OF_CHART_RANGE`, `UNDATED`)** 확정<br>- `PRD.md` L47, `RULES.md` L30-33, `system_contract.json` L205-207: JS `null`→`0` 금지(`"데이터 확인 불가"`), DOM `textContent` 전용(`innerHTML` 금지)·`https?://`·`rel="noopener noreferrer"`, `EventSource.close()`+`AbortController`/요청 세대 ID, **1단계 차트 실패(전체 오류) vs 2단계 SSE 실패(1단계 차트 유지 + 분석 패널 오류/재시도)** 분리 반영 | **`PASS`** |

### 4.2 역할별 2차 주요 검토 내용 요약

1. **`data-quant` (`287c8b47-1ec1-48dc-90db-e1d3aeb82d91`):**
   - 개정 4개 SSOT 및 `requirements.txt`에서 `A-4`, `C-2`, `D-2` 소관 항목 모두 충족 확인.
   - 모든 `yfinance`·BigQuery 함수는 순수 동기 함수로 정의해 하위 `async def`에서 `await asyncio.to_thread(...)`로 격리 호출하는 계약 확정.
   - 구현 전 확정 권고: `quoteType`/`exchange` allowlist 및 클래스 주식 하이픈(`BRK-B` vs `BTC-USD`) 구분, 상장 20~59거래일 종목 및 `volume_ratio` 0 나눗셈 방어, `price_change_pct`/`volume_ratio`/`peak_date` 산식, `ticker_news`·`unmapped_evidences` 하위 필드 스키마, `event_id` 발급 소유권.
2. **`backend-agents` (`36f1d667-af59-4400-a766-5706d9a642cb`):**
   - 개정 4개 SSOT, `requirements.txt`, `.env.example`, `.gitignore`에서 `A-3`, `A-4`, `D-2`, `C-2` 연계 항목 모두 충족 확인. `cloud_run_service_url: null`, `deployed: false` 유지 확인.
   - 구현 시 주의 리스크: 재조사(2차 Catalyst) 이후 URL 교차 검증 재실행(단 재조사 카운터 `<= 1` 엄격 고정), `evidence_id` 인덱스 기반 리다이렉트 URL 매칭 구체화, 2-Pass 전환 시 `agent_logs`·재시도 경계 정의, `base.py` 로그 적재 비동기 격리 및 예외 격리, SSE 프록시 버퍼링 방지 헤더(`Cache-Control: no-cache`, `X-Accel-Buffering: no`), `.dockerignore` 미생성 상태로 빌드 시도 금지.
3. **`frontend-chart` (`e9d1a8bc-b991-47c2-8709-28dfe895df36`):**
   - 개정 4개 SSOT에서 `A-3`·`D-2` 프론트엔드 계약 모두 충족 확인. `frontend/index.html` 미존재 확인(실코드·XSS·CDN·렌더링은 모두 `미검증`).
   - 구현 시 주의 리스크: `lightweight-charts@4.2.1` 마커 `id: ev.event_id` + `param.hoveredObjectId` 클릭 매칭(캔들 클릭 시 `param.time` 폴백 정의), `EventSource` `"error"` 이중 트리거(`MessageEvent` vs 네트워크 `Event`) 구분 및 즉시 `es.close()`(무한 재연결 차단), JS 결측치 검사 시 `!val` 오용 금지(`val === null || val === undefined || Number.isNaN(val)` 사용), 1단계 400 `INVALID_TICKER` 시 2단계 SSE 미호출 및 2단계 `INVALID_TICKER` 전용 상태 전이.
4. **`sentinel` (`9d7bfb54-1308-4574-9929-2d2836274a14`):**
   - 1차 `BLOCKED` 4건(`A-3`, `A-4`, `C-2`, `D-2`)은 개정 4개 SSOT 기준 모두 `PASS`로 해소 판정.
   - 단, 1차 개정 범위에서 제외되어 미수정된 5개 운영·에이전트 지침 파일(`AGENTS.md`, `.agents/agents/*.md`)에 구버전 직접 충돌 및 신규 불변 규칙 누락이 잔존하므로 **`S-4` (`BLOCKED`)** 판정.

### 4.3 미해소 사항 (`BLOCKED` 1건 — `S-4`) 및 잔여 가정·미정 사항

- **미해소 `BLOCKED` 1건 (`S-4` — Phase 1 구현 착수 전 시정 필수):**
  1차 개정 범위가 4개 파일(`PRD.md`, `ARCHITECTURE.md`, `RULES.md`, `contracts/system_contract.json`)로 한정되면서 미수정된 아래 5개 파일에 구버전 충돌 및 신규 불변 규칙 누락이 남아 있다. 해당 파일들은 구현 단계 에이전트 세션에 직접 주입되는 활성 규칙이므로 Phase 1 착수 전 동기화 개정(저장 전 초안 승인 + 저장 후 `read_file` 재읽기 검증)이 필요하다:
  - `AGENTS.md`: `tzdata`, Step 0 NYSE/NASDAQ 도메인 검증, `google-genai` 비동기 경계 및 Phase 1 2-Pass 게이트, 전수 URL 검증·리다이렉트 매칭, `OUT_OF_CHART_RANGE`, `event_id`·4종 마커 색상·프론트 XSS/중복요청/오류분리, SSE `INVALID_TICKER` HTTP 200 규약, `insert_rows_json()` 에러 검사 누락.
  - `.agents/agents/data-quant.md`: L96·L101 `report_json` `JSON` vs `STRING` 미확정 문구 잔존(직접 충돌), NYSE/NASDAQ 도메인 검증·`OUT_OF_CHART_RANGE`·`event_id`·`insert_rows_json()` 에러 검사 누락.
  - `.agents/agents/backend-agents.md`: L26 `/api/v1/metrics` `agent_logs` 단일 집계 문구(직접 충돌), L68 SSE `INVALID_TICKER` 미정 예시(직접 충돌), 2-Pass 게이트·`google-genai` 비동기 격리·전수 URL 검증 누락.
  - `.agents/agents/frontend-chart.md`: L28·L64·L98 `ANALYST_MEDIA` 색상 미정 문구 잔존(직접 충돌), `event_id` 1:1 매칭·XSS(`textContent`/`https?://`/`noopener noreferrer`)·`AbortController`/요청 세대 ID·1/2단계 오류 분리·`OUT_OF_CHART_RANGE` 누락.
  - `.agents/agents/sentinel.md`: L32 감사 요약 기준에 전수 URL 리다이렉트 대조, `OUT_OF_CHART_RANGE`, 프론트 XSS/링크 보안, `insert_rows_json()` 에러 검사 반영 필요.
  - *(비차단 경미 권고)* `contracts/system_contract.json` L75의 `data-quant` outputs 요약 문구에 NYSE/NASDAQ 도메인 검증 병기.

- **가정 및 미정 사항 (`Assumptions & TBD`):**
  - `[가정]` `yfinance`가 단기 개발·데모 환경에서 별도 유료 API 키 없이 일봉·재무·뉴스를 반환함(`PRD.md` L53).
  - `[미정]` BigQuery 24시간 캐시 재사용 정책 적용 여부 — Phase 2 단독 파이프라인 검증 후 결정(`PRD.md` L54).
  - `[미정 — 구현 전 합의 권장]` `yfinance` `exchange`/`quoteType` allowlist 및 `BRK-B` 등 하이픈 티커 규칙, 20~59거래일 경계·정량 지표 산식(`price_change_pct`, `volume_ratio`, `peak_date`), `ticker_news`/`catalysts`/`risks`/`unmapped_evidences` 하위 필드 스키마 및 `event_id` 포맷, `event: progress` `step` enum, `risk_level` 세부 산정 기준, 하단 고정 **투자 책임 면책 문구 표준 문안**, 1·2단계 간 `yfinance` 중복 조회 처리 및 로컬 BigQuery ADC 인증 절차.

---

## 5. Sentinel 최종 판정 (`PASS` / `BLOCKED` / `미검증`)

- **종합 집계 (총 13개 항목):** **`PASS` 8건** (`S-1`, `S-2`, `S-3`, `S-5`, `S-7`, `S-9`, `S-10`, `S-12`) / **`BLOCKED` 1건** (`S-4`) / **`미검증` 4건** (`S-6`, `S-8`, `S-11`, `S-13`)
- **1차 `BLOCKED` 4건 재판정:** `A-3` **`PASS`**, `A-4` **`PASS`**, `C-2` **`PASS`**, `D-2` **`PASS`** (개정 4개 SSOT 기준 해소 완료)
- **미생성 파일 판정 원칙:** 현 설계 단계(`design_and_subagent_setup`)에서 아직 구현·배포 범위 밖인 미생성 파일(`.dockerignore`, `Dockerfile`, `backend/**`, `frontend/index.html`)은 `PASS` 단정이나 오탐 `BLOCKED`를 피하고 일관되게 **`미검증`**으로 분류한다. 단, `.dockerignore` 미생성 상태로 Docker 빌드를 시도하면 즉시 `BLOCKED`로 전환된다.

| ID | 감사 영역 | 항목 및 점검 내용 | 판정 | 근거 파일 및 라인 | 조치 권고 |
| :---: | :--- | :--- | :---: | :--- | :--- |
| **S-1** | 문서·계약 정합성 | 개정 4개 SSOT(`PRD.md`, `ARCHITECTURE.md`, `RULES.md`, `contracts/system_contract.json`) 및 `requirements.txt` 간 스키마·API·모델명(`gemini-3.5-flash-lite`, `gemini-4-neon`)·의존성(`tzdata` 포함) 정합성 | **`PASS`** | `PRD.md` L20-48, `ARCHITECTURE.md` L73-128, `RULES.md` L16-51, `contracts/system_contract.json` L1-465, `requirements.txt` L1-11 | 유지 (`system_contract.json` L75 요약 보강은 비차단 선택 사항) |
| **S-2** | 문서·계약 정합성 | `contracts/system_contract.json` 필수 7개 최상위 키(`project`, `phase`, `runtime`, `roles`, `invariants`, `api_contract`, `chart_event_schema`) 및 미배포 상태(`cloud_run_service_url: null`, `deployed: false`) 유지 | **`PASS`** | `contracts/system_contract.json` L2-4, L53-54, L56, L167, L225, L401; `ARCHITECTURE.md` L69 | Cloud Run 배포 전까지 `cloud_run_service_url: null` 유지 |
| **S-3** | 문서·계약 정합성 | Out-of-Scope 배제(장전/장후 틱·호가창·SEC EDGAR·한국 주식·암호화폐), 중복 문서(`docs/project_brief.md`) 미생성, 금지 의존성(`google-generativeai`, `opentelemetry` 임의 고정) 및 타 프로젝트(TrueBuy 등) 코드 복사 배제 | **`PASS`** | `PRD.md` L24-27, `ARCHITECTURE.md` L90, `requirements.txt` L1-11, `RULES.md` L4, `contracts/system_contract.json` L26-29, L177-178; `docs/project_brief.md` 미존재 확인 | 유지 |
| **S-4** | 문서·계약 정합성 | 미수정 운영·서브에이전트 문서 5건(`AGENTS.md`, `.agents/agents/{data-quant,backend-agents,frontend-chart,sentinel}.md`)과 개정 4개 SSOT 간 동기화 및 직접 충돌 부재 | **`BLOCKED`** | `backend-agents.md` L26·L68, `data-quant.md` L96·L101, `frontend-chart.md` L28·L64·L98, `AGENTS.md` L28·L46·L59·L62·L82-83·L87-88, `sentinel.md` L32 | Phase 1 구현 착수 전 5개 파일 동기화 개정 (초안 승인 + 저장 후 `read_file` 재읽기 검증) |
| **S-5** | 시크릿·인증 차단 | `.gitignore` 차단 규칙(`.env`, `.venv/`, `*.json`, `!contracts/*.json`), `.env.example` 자리표시자 전용, 문서·계약 파일 내 실제 API 키·시크릿 미노출 | **`PASS`** | `.gitignore` L1-7, `.env.example` L1-6, `ARCHITECTURE.md` L120-128, `RULES.md` L50 | 유지 |
| **S-6** | 시크릿·인증 차단 | `.dockerignore` 시크릿 차단(`.env`, `.venv/`, `*.json`, `!contracts/*.json`) 및 루트 `Dockerfile`(`FROM python:3.12-slim`, 레이어 캐시 순서, `${PORT:-8080}`) 준수 | **`미검증`** | `.dockerignore`, `Dockerfile` 현 설계 단계 미생성 확인 (`RULES.md` L48, L50) | `Dockerfile` 작성과 동시 또는 선행하여 `.dockerignore` 생성 후 재감사 (미생성 빌드 시 즉시 `BLOCKED`) |
| **S-7** | BigQuery 보안 | BigQuery 설계 계약: Location `asia-northeast3`, Append-Only `INSERT`, `report_json`=`STRING`, `bigquery.QueryJobConfig(query_parameters=[...])` 파라미터화 쿼리 강제, `insert_rows_json()` 에러 리스트 검사 | **`PASS`** | `ARCHITECTURE.md` L40, L65, L113-116, `RULES.md` L21, L43, `contracts/system_contract.json` L30-41, L214, L218 | 구현 시 문자열 보간 SQL 조립 전면 금지 유지 |
| **S-8** | BigQuery 보안 | `backend/app/db/{bq_client,repository}.py` 실코드의 파라미터화 쿼리 준수, DDL/INSERT 동작 및 실테이블 정합성 | **`미검증`** | 백엔드 모듈 현 설계 단계 미생성 확인 (`RULES.md` L10) | Phase 1~2 구현 후 정적 감사 및 단독 실행 검증 |
| **S-9** | 정직성·거버넌스 | 합성(Mock) 데이터 출력 금지, 미확인 UI·API·배포 상태 성공 단정 금지, 실제 `invoke_subagent` 실행 4건 vs 모의 역할 분석 엄격 구분 | **`PASS`** | `RULES.md` L5-7, L11-12, `AGENTS.md` L71-75, `contracts/system_contract.json` L53-54, L169-175 | 본 리포트 및 후속 단계 보고서에서 실행 세션 ID·`미검증` 분리 유지 |
| **S-10** | 환각·오류 방지 | 출처 URL 전수 Python 교차 검증(리다이렉트 대조 포함), 결측치 `None` 유지(`0` 치환 금지·`"데이터 확인 불가"`), ET/`tzdata` 비거래일 보정(`snapped_date`, `original_date`, `is_non_trading_day`, `non_trading_note`), 3종 `unmapped_evidences`, 프론트 XSS/SSE 방어 설계 기준 | **`PASS`** | `PRD.md` L35-48, `ARCHITECTURE.md` L80-84, `RULES.md` L19-20, L26-33, L41, `contracts/system_contract.json` L181-211, L350-357, L401-463 | 구현 시 단위 테스트 및 정적 감사 체크리스트로 직결 |
| **S-11** | 환각·오류 방지 | 실코드·외부 런타임 검증 (`yfinance_tool.py`, `auditor.py`, `orchestrator.py`, `test_tools.py` Grounding+`response_schema` 2-Pass 실검증, 모델 ID 실가용성, `frontend/index.html` CDN·XSS·렌더링) *(참고: Antigravity UI `Custom Agents` 패널은 사용자 육안 확인 결과 워크스페이스 에이전트 0건·Global만 표시, `invoke_subagent` 런타임 4개 역할 정상 실행 확인)* | **`미검증`** | 소스 파일 미생성 및 설계 단계 외부 호출·터미널·브라우저 금지 (`RULES.md` L6, L10, L17) | Phase 1 `test_tools.py` → Phase 2 CLI(`orchestrator`) → Phase 3 브라우저 검증 순으로 단계별 확인 |
| **S-12** | 투자 자문·면책 | 문서·계약 전반의 매수/매도 권유·목표주가·수익 보장 표현 배제, 재료 확인 여부·리스크 등급(`LOW\|MODERATE\|HIGH_RISK\|SPECULATIVE`) 원칙, 화면 하단 투자 책임 면책 문구 고정 설계 | **`PASS`** | `PRD.md` L27, `ARCHITECTURE.md` L80, `AGENTS.md` L17, `contracts/system_contract.json` L221-223, L337-345 | 유지 |
| **S-13** | 투자 자문·면책 | 실제 LLM 프롬프트(`catalyst.py`, `auditor.py`) 및 `frontend/index.html` 하단 면책 문구 실문안·출력 검증 | **`미검증`** | `backend/app/agents/*.py`, `frontend/index.html` 미생성 | Phase 2~3 구현 시 프롬프트·UI 면책 문구 정적 감사 및 출력 점검 필수 |

---

## 6. 미구현 항목 목록

현재 시점(`phase: "design_and_subagent_setup"`)에서 아래 구현·배포 항목은 **아직 구현 및 실행되지 않았음**을 명시한다.

| 영역 | 미구현 / 미실행 대상 | 현재 상태 |
| :--- | :--- | :---: |
| **백엔드 코어 (`backend/app/`)** | `main.py`, `config.py`, `exceptions.py`, `schemas.py` | **미구현** |
| **백엔드 `services`** | `backend/app/services/yfinance_tool.py`, `backend/app/services/grounding.py` | **미구현** |
| **백엔드 `agents`** | `backend/app/agents/base.py`, `catalyst.py`, `auditor.py`, `orchestrator.py` (및 단독 CLI `python -m backend.app.agents.orchestrator "NVDA"` 실행) | **미구현 / 미실행** |
| **백엔드 `db`** | `backend/app/db/bq_client.py`, `backend/app/db/repository.py` (BigQuery 실테이블 DDL·적재·조회 포함) | **미구현 / 미실행** |
| **백엔드 `routers`** | `backend/app/routers/chart.py`, `analysis.py`, `metrics.py` | **미구현** |
| **백엔드 검증 스크립트** | `backend/scripts/test_tools.py` (Phase 1 `yfinance` + Grounding/`response_schema` 실검증 게이트) | **미구현 / 미실행** |
| **프론트엔드** | `frontend/index.html` (Vanilla JS + Tailwind Play CDN + `lightweight-charts@4.2.1` 2단계 렌더링 및 7가지 UI 상태) | **미구현** |
| **컨테이너 및 배포 보안 설정** | 루트 `Dockerfile` (`FROM python:3.12-slim`), 루트 `.dockerignore` (`.env`, `.venv/`, `*.json`, `!contracts/*.json`) | **미생성** |
| **Cloud Run 배포** | 단일 Cloud Run 서비스 `vettix` (`asia-northeast3`) 배포 (`contracts/system_contract.json`: `cloud_run_service_url: null`, `deployed: false`) | **미실행** |
