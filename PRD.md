# Vettix PRD (Product Requirements Document)

> **프로젝트명:** Vettix — 미국 주식 급등·이상 거래량 종목 재료 팩트체크 및 리스크 감사 멀티 에이전트 웹 서비스  
> **문서 목적:** 바이브 코딩 AI 및 서브에이전트가 요구사항을 오해 없이 구현·검증하기 위한 단일 기준(Single Source of Truth)

---

## 1. 서비스 개요 및 핵심 사용자 흐름
- **대상 사용자:** 미국 주식(NYSE/NASDAQ) 급등 종목의 추격 매수 여부를 판단하려는 개인 투자자.
- **핵심 사용자 흐름 (2단계 렌더링):**
  1. **입력:** 사용자가 웹 화면에서 미국 주식 티커(예: `NVDA`, `BNAI`)를 입력한다.
  2. **[1단계 렌더링 — 즉시 응답]:** 1초 내외로 `yfinance` 기반 일간 캔들스틱·거래량 차트(TradingView `lightweight-charts`)와 핵심 정량 지표(등락률, 거래량 배수, 시총, 현금/부채)가 출력된다.
  3. **[백그라운드 분석 — SSE 스트리밍]:** 브라우저 `EventSource`를 통해 멀티 에이전트 파이프라인(재료 탐색 → 재무/오버행 감사 → 조건부 재조사)의 진행 상태가 실시간 표시된다.
  4. **[2단계 렌더링 — 마커 오버레이]:** 분석 완료 시, 날짜가 확인된 뉴스·공시 이벤트가 기존 차트 위에 색상별 마커(`setMarkers`)로 합성되며 우측(모바일은 하단) 재료 패널에 팩트체크 리포트와 출처 URL 카드 목록이 출력된다.

---

## 2. MVP 핵심 기능 (In-Scope) vs 명시적 제외 기능 (Out-of-Scope)
### MVP 핵심 기능 (3가지)
1. **2단계 인터랙티브 금융 차트 (TradingView `lightweight-charts@4.2.1`):** 기본 일간 캔들·거래량 차트 즉시 출력 후, 분석 완료 시 이벤트 마커(`size: 2`, 공식 호재=진한 파랑, 애널리스트·언론=청록, 루머/테마=황토, 오버행·악재=진한 자주/마젠타) 오버레이 및 구간 집중 탐색(`start_date`, `end_date`) 지원.
2. **도구 분리형 멀티 에이전트 팩트체크:** Python 정량 도구(`yfinance`)와 LLM 에이전트(호재 탐색 vs 악재 감사)를 분리하고, 근거 부족 시 최대 1회 동적 재조사 루프 수행.
3. **비거래일 날짜 보정 및 URL 교차 검증:** 주말·공휴일 이벤트를 직후 거래일로 보정(원래 발생일 추가 표기)하고, 모든 인용 URL의 실존 여부를 Python 코드로 검증.

### 명시적 제외 기능 (Out-of-Scope — 구현 금지)
1. **실시간 장전/장후(Pre/After-market) 틱 데이터 및 호가창 연동:** `yfinance` 일봉 기준만 사용하며, 실시간 SEC EDGAR API 직접 연동은 향후 확장 과제로 제외한다.
2. **한국 주식(코스피/코스닥) 및 암호화폐 지원:** 미국 상장 주식 티커(NYSE/NASDAQ)로 도메인을 한정한다.
3. **매수/매도 투자 자문 및 목표주가 제시:** '재료 확인 여부 및 리스크 등급'만 제공하며, 화면 하단에 투자 책임 면책 문구를 고정한다.

---

## 3. 멀티 에이전트 파이프라인 (단계별 입출력 및 예외 계약)

| 단계 | 주체 | 입력 (Input) | 출력 (Output) | 예외 / 분기 동작 |
| :--- | :--- | :--- | :--- | :--- |
| **Step 0** | Python Gatekeeper | 사용자 입력 `ticker` | 정규화된 대문자 `ticker` | 미국 상장 주식(NYSE/NASDAQ) 도메인 검증(`.KS`/`.KQ`/`-USD` 등 비미국·암호화폐 차단 및 `yfinance` `quoteType`/`exchange` 확인) 미충족 또는 최근 20거래일 데이터 미존재 시 LLM 호출 없이 즉시 `INVALID_TICKER` 반환 |
| **Step 1** | Python Tools (`yfinance_tool.py`) | 정규화된 `ticker` | `ohlcv`(60거래일), `quant_snapshot`(등락률, 거래량 배수, 시총, 현금, 부채, 순이익, `peak_date`), `ticker_news` | 재무제표 결측 필드는 `0`이 아닌 `None` 유지 |
| **Step 2** | Catalyst Investigator (`gemini-3.5-flash-lite` + Grounding) | `ticker`, `peak_date`, `ticker_news` | `CatalystReport` (`OFFICIAL` / `ANALYST_MEDIA` / `RUMOR_THEME` 분류 + 출처 URL) | JSON 파싱 실패 시 최대 1회 재호출 |
| **Step 3** | Risk & Fact Auditor (`gemini-4-neon` + Grounding + Python) | `CatalystReport`, `quant_snapshot`, 악재 전용 검색 결과 | `AuditReport` (모순·오버행 리스크, 검증된 URL 목록) | Catalyst(초기·재조사)·Auditor·`chart_events`·`unmapped_evidences`의 모든 인용 URL 전수를 `ticker_news` 및 Grounding `grounding_chunks`(리다이렉트 URL 포함 원문/인덱스 대조)와 Python 코드로 교차 검증하고, 미존재 URL 제거 후 재조사 트리거 |
| **Step 4** | Orchestrator Gate (Python) | `AuditReport` | 재조사 지시 여부 (`reinvestigated: bool`) | `OFFICIAL` 근거 부재 또는 핵심 호재 URL 검증 실패 시 Investigator에 구체적 후속 질문으로 **최대 1회** 재조사 지시. 재실패 시 `"확인된 공식 재료 없음 (투기적 수급 가능성)"` 확정 |
| **Step 5** | 날짜 보정기 + BigQuery 적재 | 최종 이벤트 리스트, `ohlcv` 거래일 인덱스 | `chart_events`(시간 오름차순), `unmapped_evidences`, BigQuery `INSERT` | BigQuery 적재 실패 시 로그만 남기고 최종 리포트 JSON은 정상 반환 |

---

## 4. 핵심 기능별 인수 기준 (Acceptance Criteria)
1. **비거래일 날짜 보정:** 이벤트 발생일(미국 동부시간 기준)이 주말·공휴일이면 차트의 **직후 거래일**에 마킹하되, JSON과 UI 카드에 `is_non_trading_day: true`와 원래 발생일(예: `원래 발생일: 2026-11-29 (주말/비거래일)`)을 반드시 표시한다.
2. **매핑 제외 분리:** 차트 마지막 거래일보다 미래인 비거래일 최신 뉴스(직후 거래일 미도래, `FUTURE_NON_TRADING_DAY`), 차트 시작일 이전 과거 이벤트(`original_date < ohlcv[0].time`, 첫 거래일 억지 스냅 금지, `OUT_OF_CHART_RANGE`), 날짜를 찾지 못한 Grounding 자료(`UNDATED`)는 차트 마커로 찍지 않고 우측(모바일은 하단) `unmapped_evidences` 목록으로 분리한다.
3. **상태별 UI 처리:** 프론트엔드는 `초기 화면 / 차트 로딩 중 / 분석 진행 중(SSE) / 분석 완료 / INVALID_TICKER 에러 / 네트워크·SSE 오류(1단계 차트 조회 실패=전체 오류 화면, 2단계 SSE 분석 실패=1단계 차트·정량 지표 유지 + 분석 패널 오류·재시도 분리 처리) / 빈 근거(unmapped 포함)` 7가지 상태를 모두 명시적으로 렌더링한다.
4. **마커 인터랙션:** 차트 위 마커 클릭 시 좌표 계산 팝업 대신 고유 식별자 `event_id`를 기준으로 우측(모바일은 하단)의 해당 이벤트 상세 카드(동일 날짜 복수 이벤트 포함)로 1:1 매칭 스크롤·하이라이트하여 제목, 비거래일 안내, 원문 URL을 표시한다.

---

## 5. 가정 및 미정 사항 (Assumptions & TBD)
- **[가정]** `yfinance`가 단기 개발·데모 환경에서 별도 유료 API 키 없이 일봉·재무·뉴스 데이터를 반환한다고 가정한다(결측치는 `None` 방어).
- **[확정]** BigQuery 24시간 캐시 및 누적 탐색 정책(`mode=default|append|refresh`): `default` 모드는 `stock_audits` 최근 24시간 이내 최신 캐시가 있으면 LLM 호출 없이 즉시 반환(`cached=true`, `analyzed_at` 표기)하며, `append` 모드(및 `start_date`/`end_date` 60거래일 세부 구간 탐색)는 기존 이벤트를 제외 목록(Negative Context)으로 주입해 누락 재료를 추가 탐색한 뒤 날짜·유형·제목 유사도 기준으로 병합해 새 행으로 `INSERT`한다. `refresh` 모드는 캐시를 무시하고 신규 분석을 수행한다.