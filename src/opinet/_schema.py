"""원천 응답 형식 변경(schema drift) 감지.

오피넷이 필드 이름을 바꾸면 ``row.get("OLD_NAME")``은 오류 없이 ``None``을 돌려주고,
파서는 그 값을 빈 값으로 받아들여 조용히 틀린 모델을 만든다. 이 모듈은 응답(페이지)
단위로 "모델이 원천에서 온다고 선언한 필드"의 키가 **모든 행에서 하나도 없는지**를
검사한다. 값이 비어 있는 것(``""``/``None``)은 정상이고, 일부 행에만 키가 없는 것도
정상(희소 필드)이다. 키가 통째로 사라진 경우만 형식 변경으로 본다. 알려진 alias 밖의
새 키는 실패 사유가 아니고 메시지에만 싣는다. 행이 0개면 검사하지 않는다.

## 검증된 필드와 미검증 필드

- 검증(``ResponseSchema.verified=True`` 그리고 ``unverified``에 없음): 실제 응답 표본으로 키가
  온다는 것을 확인한 필드. 사라지면 ``schema_drift`` 모드(기본 ``"raise"``)를 따른다.
- 미검증: 표본을 뜨지 못해 명세 문서·기존 fixture·화면 코드로만 아는 필드. 표가 틀렸을 수
  있으므로 사라져도 모드와 무관하게 :class:`OpinetSchemaDriftWarning` 경고만 낸다. 검증 필드와
  함께 사라지면 예외 메시지에 ``[미검증]``으로 실리고 ``unverified_fields``에 든다.

**지금(2026-12-02) 모든 표가 미검증이다.** 로컬 키로 좁은 라이브 호출 2회를 했지만
``aroundAll``은 ``RESULT.OIL: []``, ``avgAllPrice``는 네트워크 오류라 실제 키 집합을 뜨지 못했다
(키 미승인 또는 쿼터 소진 추정). 브라우저 ``searRgCircleAjax.do`` 표는 화면 ``fn_osPop`` 인자
목록으로 만들었고 JSON 표본이 없다. transport 유가 수집이 추측 때문에 멈추면 안 되므로 경고만 낸다.

미검증 필드를 검증으로 올리는 법:

1. 그 엔드포인트에 읽기 전용 호출을 한두 번 해 실제 응답을 뜬다(키는 출력하지 않는다. 오피넷은
   일일 쿼터가 작으니 전국 bbox가 아닌 좁은 범위로). 브라우저 경로는 수집기 한 지역 조회의
   ``searRgCircleAjax.do`` 응답 JSON을 뜬다.
2. 응답 body(개인 정보가 있으면 값을 가린 것)를 ``tests/fixtures/schema-drift/<엔드포인트>.json``에 남긴다.
3. 그 표의 ``verified=False``(또는 ``unverified``의 필드)를 지우고, 실측과 다른 alias는 실측에
   맞춘다. 원천이 통째로 안 보내는 필드는 ``optional``로 옮긴다(이유 주석).
4. ``tests/test_schema_drift.py``에 그 표본으로 "지금 원천과 맞는다" 시험을 더한다.

모든 형식 변경은 ``warnings``(기본 필터는 같은 위치의 반복 경고를 한 번만 보인다)와 별도로
logger ``opinet``에 매번 남긴다(키 이름만, 값 없음). 장기 수집기는 이 logger를 본다. 수준은
WARNING이고, 지역마다 부르는 브라우저 ``searRgCircleAjax.do`` 표는 실응답 표본을 남길 때까지
미검증 필드만 사라진 경우 INFO로 남긴다(``ResponseSchema.unverified_log_level``).

2026-12-02 한 지역(서울 종로구) 화면 조회를 1회 실측했더니 시군구 조회는 ``searRgSelect.do`` HTML
(DOM 경로)로만 응답했고 ``searRgCircleAjax.do`` JSON은 오지 않았다
(``tests/fixtures/schema-drift/searRgSelect_seoul_jongno_20261202.json``). JSON 표는 그래서 아직 미검증이다.
"""

from __future__ import annotations

import logging
import warnings
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from .exceptions import OpinetSchemaDriftError, OpinetSchemaDriftWarning

SchemaDriftMode = Literal["raise", "warn"]
"""형식 변경을 감지했을 때의 동작. 기본은 ``"raise"``."""

SCHEMA_DRIFT_MODES: frozenset[str] = frozenset({"raise", "warn"})
_MAX_UNKNOWN_KEYS = 10
_MAX_KEY_LENGTH = 64

logger = logging.getLogger("opinet")


@dataclass(frozen=True, slots=True)
class ResponseSchema:
    """한 엔드포인트 응답 행이 담아야 할 필드 표.

    ``required``는 "모델 필드 → 원천 alias 목록"이다. alias 중 하나라도 어떤 행에 있으면
    그 필드는 살아 있다. ``optional``은 파서가 읽지만 원천이 통째로 생략할 수 있는 키로,
    검사하지 않되 "처음 보는 키" 목록에서는 뺀다. ``verified=False``면 표 전체가 미검증이고,
    ``unverified``는 검증된 표 안에서 개별로 미검증인 필드다.
    """

    endpoint: str
    required: Mapping[str, tuple[str, ...]]
    optional: tuple[str, ...] = ()
    verified: bool = True
    unverified: frozenset[str] = field(default_factory=frozenset)
    #: 미검증 필드만 사라졌을 때 logger에 남길 수준. 호출이 잦은 표(브라우저 지역 조회처럼
    #: 지역마다 부르는 것)는 실응답 표본을 남길 때까지 INFO로 낮춰 경고가 쏟아지지 않게 한다.
    unverified_log_level: int = logging.WARNING

    def __post_init__(self) -> None:
        unknown = set(self.unverified) - set(self.required)
        if unknown:
            raise ValueError(f"unverified fields not in schema: {sorted(unknown)}")

    def is_verified(self, name: str) -> bool:
        return self.verified and name not in self.unverified

    def known_keys(self) -> frozenset[str]:
        keys = {alias for aliases in self.required.values() for alias in aliases}
        keys.update(self.optional)
        return frozenset(keys)


def validate_schema_drift_mode(value: str) -> SchemaDriftMode:
    """``schema_drift`` 인자를 검증한다."""
    if value not in SCHEMA_DRIFT_MODES:
        raise ValueError("schema_drift must be 'raise' or 'warn'")
    return value  # type: ignore[return-value]


def report_schema_drift(
    *,
    endpoint: str,
    missing: Mapping[str, tuple[str, ...]],
    unknown: tuple[str, ...],
    row_count: int,
    unverified: tuple[str, ...],
    mode: SchemaDriftMode,
    unverified_log_level: int = logging.WARNING,
) -> None:
    """형식 변경을 logger에 남기고, 모드·검증 여부에 따라 경고하거나 예외를 낸다."""
    error = OpinetSchemaDriftError(
        endpoint=endpoint,
        missing_fields=missing,
        unknown_keys=unknown,
        row_count=row_count,
        unverified_fields=unverified,
    )
    message = str(error)
    only_unverified = len(unverified) == len(missing)
    # 키 이름만 담긴 같은 메시지를 매번 남긴다(warnings 기본 필터는 반복을 한 번만 보인다).
    # 미검증 필드만 사라진 경우는 표가 정한 수준(기본 WARNING)으로 남긴다.
    logger.log(unverified_log_level if only_unverified else logging.WARNING, "%s", message)
    # 미검증 필드만 사라졌으면 표가 틀렸을 수 있으므로 모드와 무관하게 경고만 낸다.
    if mode == "warn" or only_unverified:
        warnings.warn(message, OpinetSchemaDriftWarning, stacklevel=3)
        return
    raise error


def check_schema_drift(
    schema: ResponseSchema,
    rows: Iterable[Mapping[str, Any]],
    *,
    mode: SchemaDriftMode = "raise",
) -> None:
    """응답 행 묶음에서 선언 필드의 키가 통째로 사라졌는지 검사한다.

    행이 없으면 검사하지 않는다. 형식 변경이면 :func:`report_schema_drift`로 넘긴다.
    """
    present: set[str] = set()
    row_count = 0
    for row in rows:
        row_count += 1
        present.update(str(key) for key in row)
    if row_count == 0:
        return
    missing = {
        name: aliases
        for name, aliases in schema.required.items()
        if not any(alias in present for alias in aliases)
    }
    if not missing:
        return
    known = schema.known_keys()
    unknown = tuple(sorted(_clip(key) for key in present if key not in known))[:_MAX_UNKNOWN_KEYS]
    report_schema_drift(
        endpoint=schema.endpoint,
        missing=missing,
        unknown=unknown,
        row_count=row_count,
        unverified=tuple(name for name in missing if not schema.is_verified(name)),
        mode=mode,
        unverified_log_level=schema.unverified_log_level,
    )


def _clip(key: str) -> str:
    return key if len(key) <= _MAX_KEY_LENGTH else key[: _MAX_KEY_LENGTH - 1] + "…"
