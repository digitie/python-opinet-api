"""오피넷 클라이언트 예외 계층."""

from __future__ import annotations

from collections.abc import Mapping


class OpinetError(Exception):
    """모든 오피넷 클라이언트 오류의 공통 기본 클래스."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.headers = headers


class OpinetAuthError(OpinetError):
    """인증 실패 또는 API 키 오류."""


class OpinetRateLimitError(OpinetError):
    """API 호출 한도 또는 호출 제한 초과."""


class OpinetInvalidParameterError(OpinetError):
    """HTTP 호출 전 클라이언트 파라미터 검증 실패."""


class OpinetNoDataError(OpinetError):
    """엄격한 빈 결과 처리에서 API가 빈 결과를 반환했을 때의 오류."""


class OpinetServerError(OpinetError):
    """API 응답이 예기치 않거나 파싱에 실패했을 때의 오류."""


class OpinetSchemaDriftError(OpinetServerError):
    """원천 응답 형식이 바뀌어 선언한 필드의 키가 응답의 모든 행에서 사라졌을 때의 오류.

    값은 담지 않는다. ``missing_fields``는 "모델 필드 → 찾았던 원천 alias 목록",
    ``unknown_keys``는 응답에서 처음 보는 키(최대 몇 개)다. ``unverified_fields``는
    ``missing_fields`` 중 실응답 표본으로 확인하지 못한 필드다(메시지에 ``[미검증]``).
    미검증 필드만 사라졌으면 이 예외 대신 :class:`OpinetSchemaDriftWarning` 경고만 낸다.
    같은 응답을 다시 받아도 같으므로 재시도 근거가 아니다(``retryable``은 늘 ``False``).
    """

    retryable = False

    def __init__(
        self,
        *,
        endpoint: str,
        missing_fields: Mapping[str, tuple[str, ...]],
        unknown_keys: tuple[str, ...] = (),
        row_count: int = 0,
        unverified_fields: tuple[str, ...] = (),
    ) -> None:
        missing_text = ", ".join(
            f"{field}({'|'.join(aliases)})" + ("[미검증]" if field in unverified_fields else "")
            for field, aliases in missing_fields.items()
        )
        unknown_text = ", ".join(unknown_keys) if unknown_keys else "없음"
        super().__init__(
            f"{endpoint}: 원천 응답 형식 변경 감지 — {row_count}개 행 모두에 없는 필드: "
            f"{missing_text}; 처음 보는 키: {unknown_text}"
        )
        self.endpoint = endpoint
        self.missing_fields = dict(missing_fields)
        self.unknown_keys = tuple(unknown_keys)
        self.row_count = row_count
        self.unverified_fields = tuple(unverified_fields)


class OpinetSchemaDriftWarning(UserWarning):
    """형식 변경을 예외 대신 알릴 때의 경고(``schema_drift="warn"`` 또는 미검증 필드만 사라짐)."""


class OpinetIncompleteRegionsError(OpinetServerError):
    """검색 화면의 시도·시군구 목록이 알려진 수보다 적다. 일부 지역만 모은 결과를 완전한 수집으로 내보내지 않는다."""

    def __init__(self, *, level: str, found: int, expected: int) -> None:
        super().__init__(f"Opinet browser region list is incomplete: level={level} found={found} expected>={expected}")
        self.level, self.found, self.expected = level, found, expected


class OpinetCheckpointBusyError(OpinetServerError):
    """다른 수집기가 같은 브라우저 체크포인트의 작성자 잠금을 소유한 상태."""


class OpinetNetworkError(OpinetError):
    """오피넷 호출 중 발생한 네트워크 레벨 오류."""
