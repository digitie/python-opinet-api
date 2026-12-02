"""원천 응답 형식 변경(schema drift) 감지.

오피넷이 필드 이름을 바꾸면 ``row.get("OLD_NAME")``은 오류 없이 ``None``을 돌려주고,
파서는 그 값을 빈 값으로 받아들여 조용히 틀린 모델을 만든다. 이 모듈은 응답(페이지)
단위로 "모델이 원천에서 온다고 선언한 필드"의 키가 **모든 행에서 하나도 없는지**를
검사한다. 값이 비어 있는 것(``""``/``None``)은 정상이고, 일부 행에만 키가 없는 것도
정상(희소 필드)이다. 키가 통째로 사라진 경우만 형식 변경으로 본다.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from .exceptions import OpinetSchemaDriftError

SchemaDriftMode = Literal["raise", "warn"]
"""형식 변경을 감지했을 때의 동작. 기본은 ``"raise"``."""

SCHEMA_DRIFT_MODES: frozenset[str] = frozenset({"raise", "warn"})
_MAX_UNKNOWN_KEYS = 10
_MAX_KEY_LENGTH = 64

_logger = logging.getLogger("opinet.schema")


@dataclass(frozen=True, slots=True)
class ResponseSchema:
    """한 엔드포인트 응답 행이 담아야 할 필드 표.

    ``required``는 "모델 필드 → 원천 alias 목록"이다. alias 중 하나라도 어떤 행에 있으면
    그 필드는 살아 있다. ``optional``은 파서가 읽지만 원천이 통째로 생략할 수 있는 키로,
    검사하지 않되 "처음 보는 키" 목록에서는 뺀다.
    """

    endpoint: str
    required: Mapping[str, tuple[str, ...]]
    optional: tuple[str, ...] = ()

    def known_keys(self) -> frozenset[str]:
        keys = {alias for aliases in self.required.values() for alias in aliases}
        keys.update(self.optional)
        return frozenset(keys)


def validate_schema_drift_mode(value: str) -> SchemaDriftMode:
    """``schema_drift`` 인자를 검증한다."""
    if value not in SCHEMA_DRIFT_MODES:
        raise ValueError("schema_drift must be 'raise' or 'warn'")
    return value  # type: ignore[return-value]


def check_schema_drift(
    schema: ResponseSchema,
    rows: Iterable[Mapping[str, Any]],
    *,
    mode: SchemaDriftMode = "raise",
) -> None:
    """응답 행 묶음에서 선언 필드의 키가 통째로 사라졌는지 검사한다.

    행이 없으면 검사하지 않는다. 형식 변경이면 ``mode="raise"``에서
    :class:`OpinetSchemaDriftError`를, ``mode="warn"``에서 경고 로그만 남긴다.
    """
    present: set[str] = set()
    row_count = 0
    for row in rows:
        row_count += 1
        present.update(str(key) for key in row)
    if row_count == 0:
        return
    missing = {
        field: aliases
        for field, aliases in schema.required.items()
        if not any(alias in present for alias in aliases)
    }
    if not missing:
        return
    known = schema.known_keys()
    unknown = tuple(sorted(_clip(key) for key in present if key not in known))[:_MAX_UNKNOWN_KEYS]
    error = OpinetSchemaDriftError(
        endpoint=schema.endpoint,
        missing_fields=missing,
        unknown_keys=unknown,
        row_count=row_count,
    )
    if mode == "warn":
        _logger.warning("%s", error)
        return
    raise error


def _clip(key: str) -> str:
    return key if len(key) <= _MAX_KEY_LENGTH else key[: _MAX_KEY_LENGTH - 1] + "…"
