"""Vettix 커스텀 예외 클래스 및 표준 에러 로깅 포맷터."""

from __future__ import annotations


def format_log_error(module: str, error: Exception | str, detail: str) -> str:
    """RULES.md 표준 형식 '[모듈명] [에러유형] [상세내용]'으로 에러 로그 문자열을 생성한다."""
    error_type = error if isinstance(error, str) else type(error).__name__
    return f"[{module}] [{error_type}] [{detail}]"


class VettixError(Exception):
    """Vettix 애플리케이션 기본 예외."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "VETTIX_ERROR",
        http_status: int = 500,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status

    def to_error_payload(self) -> dict[str, str]:
        """API 및 SSE event: error 호환 표준 에러 바디를 반환한다."""
        return {"code": self.code, "message": self.message}


class ConfigurationError(VettixError):
    """필수 환경 변수 누락 또는 설정 오류."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="CONFIGURATION_ERROR", http_status=500)


class InvalidTickerError(VettixError):
    """Step 0 Gatekeeper 차단: 비미국·암호화폐 티커 또는 최근 20거래일 데이터 미존재."""

    def __init__(self, message: str, *, ticker: str | None = None) -> None:
        super().__init__(message, code="INVALID_TICKER", http_status=400)
        self.ticker = ticker


class DataFetchError(VettixError):
    """정량 데이터(yfinance 등) 외부 조회 실패."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="DATA_FETCH_ERROR", http_status=502)


class GroundingError(VettixError):
    """Gemini Google Search Grounding 호출 또는 응답 파싱 실패."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="GROUNDING_ERROR", http_status=502)


class AgentExecutionError(VettixError):
    """멀티 에이전트 실행 또는 구조화 출력 검증 실패."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="AGENT_EXECUTION_ERROR", http_status=502)


class StreamError(VettixError):
    """SSE 스트리밍 전송 중 발생한 예외."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="STREAM_ERROR", http_status=500)


class MetricsQueryError(VettixError):
    """BigQuery 메트릭 집계 조회 실패."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="METRICS_QUERY_ERROR", http_status=500)
