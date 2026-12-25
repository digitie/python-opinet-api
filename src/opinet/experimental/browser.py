"""오피넷 지역별 검색 화면을 읽는 실험적 Playwright 수집기.

이 모듈은 공식 open API의 안정된 대체물이 아니다. 오피넷 공개 화면의
DOM, ``searRgSelect.do`` HTML, ``searRgCircleAjax.do`` 응답 구조가 바뀌면
검증이 필요하다.
"""

from __future__ import annotations

import asyncio
import html
import importlib
import json
import logging
import random
import re
import time
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from pathlib import Path
from typing import Any, Literal, TypeAlias
from typing import Iterator
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .._convert import strip_or_none, to_bool_yn, to_float_or_none
from ..codes import ProductCode, StationType, is_alddle
from ..coords import katec_to_wgs84
from .._schema import (
    ResponseSchema,
    SchemaDriftMode,
    check_schema_drift,
    report_schema_drift,
    validate_schema_drift_mode,
)
from ..exceptions import (
    OpinetAuthError,
    OpinetError,
    OpinetIncompleteRegionsError,
    OpinetRateLimitError,
    OpinetServerError,
)
from ._browser_checkpoint import BrowserCheckpoint

BrowserStationKind: TypeAlias = Literal["station", "lpg"]
BrowserQueryLevel: TypeAlias = Literal["sigungu", "dong"]

try:
    _SEOUL: ZoneInfo | timezone = ZoneInfo("Asia/Seoul")
except ZoneInfoNotFoundError:
    _SEOUL = timezone(timedelta(hours=9), "Asia/Seoul")
_REGION_STATE_JS = """() => {
  const navigation = performance.getEntriesByType('navigation')[0];
  return {
    ready: document.readyState, title: document.title.slice(0, 60), path: location.pathname.slice(0, 80),
    selects: document.querySelectorAll('#SIDO_NM0').length,
    sigungu_options: document.querySelector('#SIGUNGU_NM0')?.options.length ?? null,
    html_length: document.documentElement.outerHTML.length, elapsed_ms: Math.round(performance.now()),
    navigation: navigation && {type: navigation.type, status: navigation.responseStatus, bytes: navigation.decodedBodySize},
  };
}"""
_REGION_STATE_TIMEOUT_SECONDS = 5.0
_SIDO_SELECT = re.compile(r"<select\b[^>]*\bSIDO_NM0\b[^>]*>(.*?)(</select>|\Z)", re.S | re.I)
_OPTION = re.compile(r"<option\b([^>]*)>([^<]*)", re.I)
_OPTION_VALUE = re.compile(r"\bvalue\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))", re.I)


def _short_names(names: Sequence[str]) -> list[str]:
    return [" ".join(name.split())[:16] for name in names[:24]]


def _served_sido_state(document: str) -> dict[str, Any]:
    """서버가 보낸 문서에서 시도 선택 상자의 옵션 수와 이름을 읽는다. 상자가 없으면 ``count``가 ``None``이다."""
    state: dict[str, Any] = {"count": None, "names": [], "length": len(document),
                             "document_closed": "</html>" in document.lower()}
    match = _SIDO_SELECT.search(document)
    if match:
        options = [(_OPTION_VALUE.search(attributes), name) for attributes, name in _OPTION.findall(match.group(1))]
        pairs = [(next(filter(None, value.groups()), "").strip(), html.unescape(name)) for value, name in options if value]
        pairs = [(value, name) for value, name in pairs if value]
        state.update(count=len(pairs), distinct=len(dict(pairs)), names=_short_names([name for _, name in pairs]),
                     select_closed=bool(match.group(2)))
    return state


def _log_sido_state(source: str, state: Mapping[str, Any]) -> None:
    _logger.warning("Opinet browser incomplete sido list (%s): %s", source,
                    json.dumps(state, ensure_ascii=False, separators=(",", ":"), default=str)[:900])


#: 검색 화면의 시도 수(2026-12 실측, 전남광주통합특별시 포함). 시도가 합쳐져 줄면 ``min_sido_count``로 낮춘다.
SIDO_COUNT = 16
_SEARCH_ENDPOINT = "searRgCircleAjax.do"
_PAGE_ENDPOINT = "searRgSelect.do"
_RESOURCE_CLEANUP_TIMEOUT_SECONDS = 5.0
_REGION_ENDPOINTS_BY_SELECTOR = {
    "#SIDO_NM0": ("sigunguGisSelect.do",),
    "#SIGUNGU_NM0": ("geocodeUtmkSelect.do", _PAGE_ENDPOINT),
}
_DEPENDENT_SELECTOR_BY_SELECTOR = {
    "#SIDO_NM0": "#SIGUNGU_NM0",
    "#SIGUNGU_NM0": "#DONG_NM",
}
_BLOCKED_PAGE_MARKERS = (
    "captcha",
    "access denied",
    "too many requests",
    "비정상적인 접근",
    "접근이 제한",
    "자동화된 접근",
    "서비스 점검",
)
_OS_POP_FIELDS: tuple[str, ...] = (
    "MARKER_P",
    "B034_P",
    "B027_P",
    "D047_P",
    "C004_P",
    "K015_P",
    "B034_DT",
    "B027_DT",
    "D047_DT",
    "C004_DT",
    "K015_DT",
    "GIS_X_COOR",
    "GIS_Y_COOR",
    "DISC_IF_CONTS",
    "SAVE_EVENT_CONTS",
    "REP_EVENT_CONTS",
    "ON_EVENT_CONTS",
    "ETC_BIZ_CONTS",
    "VLT_YN",
    "SELF_DIV_CD",
    "SEL24_YN",
    "POLL_DIV_CD",
    "OS_NM",
    "POLL_DIV_NM",
    "PHN_NO",
    "RD_ADDR",
    "CWSH_YN",
    "MAINT_YN",
    "CVS_YN",
    "LPG_YN",
    "KPETRO_YN",
    "UNI_ID",
    "BIZ_NO",
    "CB_CD",
    "CS_YN",
    "KPETRO_DP_YN",
    "GOOD_OS_YN",
    "GOOD_OS_YN5",
)
_PRODUCT_FIELDS: tuple[tuple[ProductCode, str, str], ...] = (
    (ProductCode.GASOLINE_PREMIUM, "B034_P", "B034_DT"),
    (ProductCode.GASOLINE, "B027_P", "B027_DT"),
    (ProductCode.DIESEL, "D047_P", "D047_DT"),
    (ProductCode.KEROSENE, "C004_P", "C004_DT"),
    (ProductCode.LPG, "K015_P", "K015_DT"),
)
# ``searRgCircleAjax.do`` 행의 형식 표. 화면의 ``fn_osPop`` 인자 목록(_OS_POP_FIELDS)과 같은
# 원천 VO를 쓰므로 파서가 읽는 그 필드들을 선언한다. 응답의 모든 행에서 키가 사라지면 형식 변경이다.
_SEARCH_ROW_SCHEMA = ResponseSchema(
    endpoint=_SEARCH_ENDPOINT,
    # 미검증: JSON 응답 표본이 없어 fn_osPop 인자 목록으로 만든 표다. 유가 수집을 추측으로
    # 멈추지 않도록 경고만 낸다. 승격 절차는 opinet/_schema.py 머리말.
    verified=False,
    # 지역마다 부르는 표라 표본을 남길 때까지 logger에는 INFO로만 남긴다(경고 홍수 방지).
    unverified_log_level=logging.INFO,
    required={
        **{
            name: (name,)
            for name in _OS_POP_FIELDS
            # MARKER_P는 지도 표식용으로 파서가 읽지 않는다. 브랜드는 아래 alias 묶음으로 본다.
            if name not in {"MARKER_P", "POLL_DIV_CD", "LPG_YN"}
        },
        "POLL_DIV_CD": ("POLL_DIV_CD", "POLL_DIV_CO"),
    },
    # RGN_FRCS_YN은 원천이 주지 않을 수 있다(문서화된 None). LPG_YN은 selectVO로 대신 채운다.
    optional=("MARKER_P", "RGN_FRCS_YN", "LPG_YN"),
)
_BRAND_NAME_TO_CODE = {
    "sk에너지": "SKE",
    "gs칼텍스": "GSC",
    "hd현대오일뱅크": "HDO",
    "s-oil": "SOL",
    "알뜰(ex)": "RTX",
    "농협": "NHO",
    "sk가스": "SKG",
    "e1": "E1G",
    "기타": "ETC",
}


_logger = logging.getLogger(__name__)

_REGION_LABEL_MAX_CHARS = 12
_REGION_SEARCH_MAX_ATTEMPTS = 2
_TAB_SELECTORS: dict[BrowserStationKind, str] = {"station": "#OS_BTN", "lpg": "#LPG_BTN"}
_TAB_READY_JS = """({selector, kind}) => {
    const node = document.querySelector(selector);
    if (!node) return false;
    const active = node.getAttribute('aria-selected') === 'true' ||
        ['on', 'active', 'selected', 'sel'].some(name => node.classList.contains(name)) ||
        node.closest('li')?.classList.contains('sel');
    const mode = document.querySelector('#BTN_DIV');
    const fuel = document.querySelector('#LPG_YN');
    return Boolean(active) && (!mode || mode.value === (kind === 'lpg' ? 'lpg_btn' : 'os_btn')) &&
        (!fuel || (kind === 'lpg' ? fuel.value === 'Y' : fuel.value !== 'Y'));
}"""


class _BrowserActionTimeoutError(OpinetServerError):
    """브라우저 응답 대기 시간 초과(탭 전환·지역 선택·조회 공통)."""


class _SearchResponseTimeoutError(_BrowserActionTimeoutError):
    """'조회' 클릭 뒤 검색 응답 대기 시간 초과를 구분하는 진단 오류."""


def _region_label(value: str | None) -> str:
    """진단 메시지에 남길 지역 식별자를 만든다.

    숫자 지역 코드는 그대로 쓰고, 이름 값은 한글 음절과 숫자만 남겨 최대
    ``_REGION_LABEL_MAX_CHARS``자로 자른다. URL·인증값 같은 임의 문자열은
    남기지 않는다.
    """
    text = (value or "").strip()
    if text.isascii() and text.isdecimal() and len(text) <= 10:
        return text
    kept = "".join(char for char in text if "\uac00" <= char <= "\ud7a3" or (char.isascii() and char.isdecimal()))
    if not kept:
        return "redacted"
    if len(kept) > _REGION_LABEL_MAX_CHARS:
        return kept[:_REGION_LABEL_MAX_CHARS] + "~"
    return kept


def _region_path_label(region: BrowserRegion) -> str:
    """시도/시군구(/읍면동) 경로 형태의 진단용 지역 식별자를 반환한다."""
    parts = [region.sido_value, region.sigungu_value]
    if region.dong_value:
        parts.append(region.dong_value)
    return "/".join(_region_label(part) for part in parts)


def _is_timeout(exc: BaseException) -> bool:
    """Playwright·asyncio 응답 대기 시간 초과인지 판정한다."""
    return isinstance(exc, (_BrowserActionTimeoutError, TimeoutError)) or type(exc).__name__ == "TimeoutError"


def _is_allowed_opinet_url(value: str) -> bool:
    """오피넷 HTTPS 호스트인지 확인한다."""
    try:
        parsed = urlsplit(value)
        return parsed.scheme == "https" and parsed.hostname == "www.opinet.co.kr" and parsed.port in (None, 443)
    except ValueError:
        return False


def _has_endpoint(value: str, endpoint: str) -> bool:
    try:
        return urlsplit(value).path.rstrip("/").endswith(f"/{endpoint}")
    except ValueError:
        return False


def _is_post_response(response: Any, endpoint: str) -> bool:
    request = getattr(response, "request", None)
    return (
        getattr(request, "method", "").upper() == "POST"
        and _is_allowed_opinet_url(str(getattr(response, "url", "")))
        and _has_endpoint(str(getattr(response, "url", "")), endpoint)
    )


def _matching_endpoint(value: str, endpoints: Sequence[str]) -> str | None:
    return next((endpoint for endpoint in endpoints if _has_endpoint(value, endpoint)), None)


def _validate_response(response: Any, endpoint: str) -> None:
    """브라우저 응답의 출처·상태 코드를 검증한다."""
    response_url = str(getattr(response, "url", ""))
    if not _is_allowed_opinet_url(response_url) or not _has_endpoint(response_url, endpoint):
        raise OpinetServerError(f"unexpected Opinet browser response URL: {response_url!r}")

    status = getattr(response, "status", None)
    if not isinstance(status, int) or status < 400:
        return
    if status in (401, 403):
        raise OpinetAuthError(f"Opinet browser response denied access: HTTP {status}", status_code=status)
    if status == 429:
        raise OpinetRateLimitError(f"Opinet browser response rate limited: HTTP {status}", status_code=status)
    if 500 <= status < 600:
        raise OpinetServerError(f"Opinet browser response failed: HTTP {status}", status_code=status)
    raise OpinetServerError(f"Opinet browser response failed: HTTP {status}", status_code=status)


async def _reject_blocked_response(response: Any, *, page: Any = None, timeout_ms: int = 30_000) -> bool:
    """차단·CAPTCHA 페이지를 정상적인 빈 결과로 처리하지 않는다. 본문을 끝까지 받아 확인했으면 참을 돌려준다."""
    content_type = ""
    header_value = getattr(response, "header_value", None)
    if callable(header_value):
        content_type = (await header_value("content-type") or "").lower()
    if "html" not in content_type:
        return False
    text_method = getattr(response, "text", None)
    if not callable(text_method):
        return False
    try:
        body = await text_method()
    except Exception as exc:
        # 같은 검색 문서로 자동 이동하면 Chromium이 이전 응답 본문을 폐기한다.
        # 이 경우에만 현재 문서를 검증하며 다른 네트워크 오류는 그대로 전파한다.
        message = str(exc)
        if (
            page is None
            or "Network.getResponseBody" not in message
            or "No resource with given identifier found" not in message
            or not _has_endpoint(str(response.url), _PAGE_ENDPOINT)
        ):
            raise
        current_url = str(page.url)
        response_url = str(response.url)
        response_parts = urlsplit(response_url)
        current_parts = urlsplit(current_url)
        if (
            not _is_allowed_opinet_url(response_url)
            or not _is_allowed_opinet_url(current_url)
            or response_parts.path != "/searRgSelect.do"
            or (current_parts.path, current_parts.query) != (response_parts.path, response_parts.query)
        ):
            raise OpinetServerError("unexpected Opinet browser navigation while reading response") from exc
        await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
        body = await page.content()
        if str(page.url) != current_url:
            raise OpinetServerError("Opinet browser navigation changed while reading document") from exc
    body = body[:20_000].lower()
    if "the service is not available." in body:
        raise OpinetServerError("Opinet browser returned a service-unavailable page")
    if any(marker in body for marker in _BLOCKED_PAGE_MARKERS):
        raise OpinetServerError("Opinet browser response appears to be an access-block page")
    return True


#: Chromium이 이미 폐기한 차단 대상에 대한 Fetch.failRequest 응답.
_STALE_INTERCEPTION_REASON = "Invalid InterceptionId"
_PROTOCOL_REASON = re.compile(r"Protocol error \(Fetch\.failRequest\):\s*([A-Za-z][A-Za-z .]{0,79})")


def _protocol_reason(error: BaseException) -> str:
    """CDP 오류 문장에서 URL·헤더 없이 고정 형식의 사유만 꺼낸다(진단용)."""
    match = _PROTOCOL_REASON.search(str(error))
    return match.group(1).strip().rstrip(".") if match else "unclassified"


def _is_stale_interception(error: BaseException) -> bool:
    """멈춘 시각 요청이 차단 응답 전에 Chromium에서 사라졌는가.

    문서 이동(지역 검색 POST 등)이 같은 문서의 이미지·글꼴 요청을 취소하면 Chromium은 그
    interception을 폐기한다. 그 뒤 도착한 ``Fetch.failRequest``는 ``Invalid InterceptionId``로
    거절되지만, 요청은 Request 단계에서 멈춘 채 버려졌으므로 네트워크로 나가지 않았다. 차단의
    목적(시각 자원 미전송)은 이미 달성됐다. session 분리·도메인 비활성 같은 다른 protocol 오류는
    정책 자체가 깨진 것이므로 여기에 포함하지 않는다.
    """
    return type(error).__name__ in {"Error", "ProtocolError"} and _protocol_reason(error) == _STALE_INTERCEPTION_REASON


#: 가격 파싱에 쓰지 않는 그림과 웹 글꼴은 Chromium이 처음부터 요청하지 않게 한다. 요청을 하나씩 멈췄다 거절하면 문서마다
#: 그림 수만큼 Chromium·Playwright·Python 사이를 오간다. 아래 CDP 차단은 media와, 이 옵션이 듣지 않을 때를 위해 남긴다.
#: `--blink-settings`는 마지막 하나만 듣는다. Playwright가 headless에 넘기는 마우스 값을 함께 적지 않으면 마우스 없는 컨테이너에서
#: 화면이 터치 기기로 보인다(`test_launch_options_keep_the_pointer_defaults`).
_VISUAL_RESOURCE_ARGS = (
    "--blink-settings=primaryHoverType=2,availableHoverTypes=2,primaryPointerType=4,availablePointerTypes=4,imagesEnabled=false",
    "--disable-remote-fonts",
)


@asynccontextmanager
async def _collection_resource_policy(page: Any) -> AsyncIterator[Callable[[], Awaitable[None]]]:
    """Chromium 캐시는 유지하며 가격 파싱에 쓰지 않는 시각 자원만 제외한다."""
    session = await page.context.new_cdp_session(page)
    pending: set[asyncio.Task[Any]] = set()
    failures: list[BaseException] = []
    stale = 0

    async def block(request_id: str) -> None:
        nonlocal stale
        try:
            await session.send("Fetch.failRequest", {
                "requestId": request_id, "errorReason": "BlockedByClient",
            })
        except Exception as error:
            if _is_stale_interception(error):
                # 운영(2026-11-11~23)에서 LPG 탭 전환·지역 검색 이동과 겹친 이 경합이 매번 전국 수집을
                # 실패시켰다. 이미 전송되지 않은 요청이므로 실패로 세지 않고 횟수만 남긴다.
                stale += 1
                return
            failures.append(error)

    def paused(event: Mapping[str, Any]) -> None:
        task = asyncio.create_task(block(event["requestId"]))
        pending.add(task)
        task.add_done_callback(pending.discard)

    def raise_if_failed() -> None:
        if failures and not page.is_closed():
            error = failures[0]
            raise OpinetServerError(
                "Opinet browser resource policy failed "
                f"command=Fetch.failRequest cause={type(error).__name__} reason={_protocol_reason(error)}"
            ) from error

    async def check() -> None:
        # 안전한 수집 경계에서 차단 실패를 확인한다. 끝까지 sticky 오류를 묵히지 않는다.
        async with asyncio.timeout(_RESOURCE_CLEANUP_TIMEOUT_SECONDS):
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        raise_if_failed()

    session.on("Fetch.requestPaused", paused)
    body_failed = False
    try:
        await session.send("Fetch.enable", {"patterns": [
            {"resourceType": kind, "requestStage": "Request"} for kind in ("Image", "Font", "Media")
        ]})
        yield check
    except BaseException:
        body_failed = True
        raise
    finally:
        session.remove_listener("Fetch.requestPaused", paused)
        try:
            try:
                async with asyncio.timeout(_RESOURCE_CLEANUP_TIMEOUT_SECONDS):
                    # 이미 차단 중인 requestId를 Fetch.disable로 먼저 무효화하지 않는다.
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                    if not page.is_closed():
                        await session.send("Fetch.disable")
                    if not page.is_closed():
                        await session.detach()
            finally:
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
        except Exception:
            # 정리 실패가 원래 취소·인증/차단 오류를 일반 재시도 오류로 바꾸지 않는다.
            if not body_failed:
                raise
    if stale:
        _logger.info("Opinet browser resource policy ignored stale interceptions=%d", stale)
    raise_if_failed()


def _sigungu_options(payload: Any) -> list[list[str]]:
    """공개 sigunguGisAjax·sigunguGisResult0의 응답/옵션 계약을 적용한다."""
    rows = payload.get("result") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        raise OpinetServerError("Opinet sigungu response must contain a result array")
    result = []
    for row in rows:
        name = strip_or_none(row.get("SIGUNGU_NM")) if isinstance(row, Mapping) else None
        if name is None:
            raise OpinetServerError("Opinet sigungu response contains an invalid name")
        result.append([name, name])
    return result


def _automatic_sigungu_result(page: Any, response: Any, region: BrowserRegion, kind: BrowserStationKind) -> bool:
    """정상 지역 선택 UI가 이미 보낸 동일 검색의 문서 응답만 재사용한다."""
    if region.dong_value or response is None or not _is_post_response(response, _PAGE_ENDPOINT):
        return False
    request = response.request
    navigation = getattr(request, "is_navigation_request", None)
    if not callable(navigation) or not navigation() or request.frame != page.main_frame:
        return False
    fields = parse_qs(request.post_data or "", keep_blank_values=True)
    expected = {"SIDO_NM0": region.sido_value, "SIDO_NM": region.sido_value,
                "SIGUNGU_NM0": region.sigungu_value, "SIGUNGU_NM": region.sigungu_value,
                "DONG_NM": "", "SEARCH_MOD": "addr", "OS_NM": "", "OS_ADDR": "",
                "BTN_DIV": "lpg_btn" if kind == "lpg" else "os_btn", "LPG_YN": "Y" if kind == "lpg" else ""}
    return all(fields.get(name) == [value] for name, value in expected.items())


@contextmanager
def _observe_browser_action(
    page: Any,
    phase: str,
    *,
    timeout_error: type[_BrowserActionTimeoutError] = _BrowserActionTimeoutError,
) -> Iterator[None]:
    """실패 단계와 최근 요청 종류만 남기고 URL·본문·헤더는 노출하지 않는다."""
    events: deque[str] = deque(maxlen=8)
    endpoints = {_PAGE_ENDPOINT, _SEARCH_ENDPOINT, "sigunguGisSelect.do", "geocodeUtmkSelect.do"}

    def describe(request: Any) -> str:
        method = request.method if request.method in {"GET", "POST"} else "other"
        endpoint = _matching_endpoint(str(request.url), tuple(endpoints))
        source = endpoint if _is_allowed_opinet_url(str(request.url)) and endpoint else "other"
        return f"{method}:{source}"

    def requested(request: Any) -> None:
        if request.resource_type in {"document", "xhr", "fetch"}:
            events.append(f"request:{describe(request)}")

    def responded(response: Any) -> None:
        if response.request.resource_type in {"document", "xhr", "fetch"}:
            events.append(f"response:{describe(response.request)}:{int(response.status)}")

    def failed(request: Any) -> None:
        if request.resource_type in {"document", "xhr", "fetch"}:
            events.append(f"requestfailed:{describe(request)}")

    handlers = {"request": requested, "response": responded, "requestfailed": failed}
    for event, handler in handlers.items():
        page.on(event, handler)
    try:
        yield
    except OpinetError:
        raise
    except Exception as exc:
        # 원 예외 문자열은 인증 URL이나 요청 본문을 포함할 수 있으므로 복제하지 않는다.
        error_type = timeout_error if _is_timeout(exc) else OpinetServerError
        raise error_type(
            f"Opinet browser action failed: phase={phase}; cause={type(exc).__name__}; "
            f"events={','.join(events) or 'none'}"
        ) from None
    finally:
        for event, handler in handlers.items():
            page.remove_listener(event, handler)


def _freeze_raw_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze_raw_value(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return tuple(_freeze_raw_value(item) for item in value)
    return value


def _freeze_raw(raw: Mapping[str, Any]) -> Mapping[str, Any]:
    return _freeze_raw_value(raw)


def _merge_raw(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, Any]:
    """제품별 목록으로 나뉜 원시 행을 하나로 합친다."""
    merged = dict(left)
    for key, value in right.items():
        if key not in merged or strip_or_none(merged[key]) is None:
            merged[key] = value
    return merged


def _parse_provider_datetime(value: Any) -> datetime | None:
    text = strip_or_none(value)
    if text is None:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=_SEOUL)
        except ValueError:
            continue
    raise ValueError(f"invalid Opinet datetime: {text!r}")


def _parse_price(value: Any) -> float | None:
    text = strip_or_none(value)
    if text is None or text in {"99999", "-", "."}:
        return None
    return to_float_or_none(text.replace(",", "").replace("원", ""))


def _parse_station_type(value: Any) -> StationType | None:
    text = strip_or_none(value)
    if text is None:
        return None
    try:
        return StationType(text)
    except ValueError:
        return None


def _to_optional_bool_yn(value: Any) -> bool | None:
    text = strip_or_none(value)
    if text is None:
        return None
    upper = text.upper()
    if upper == "Y":
        return True
    if upper == "N":
        return False
    return None


def _parse_js_string_call(href: str, function_name: str) -> tuple[str, ...]:
    """화면 링크의 단순한 JavaScript 문자열 인자 목록을 파싱한다."""
    prefix = f"javascript:{function_name}("
    if not href.startswith(prefix):
        raise ValueError(f"unexpected JavaScript link: {href[:80]!r}")
    source = href[len(prefix) :]
    if source.endswith(");"):
        source = source[:-2]
    elif source.endswith(")"):
        source = source[:-1]

    values: list[str] = []
    index = 0
    while index < len(source):
        while index < len(source) and source[index].isspace():
            index += 1
        if index >= len(source):
            break
        if source[index] != "'":
            raise ValueError("Opinet JavaScript link contains a non-string argument")
        index += 1
        chars: list[str] = []
        while index < len(source):
            char = source[index]
            if char == "'":
                index += 1
                break
            if char == "\\" and index + 1 < len(source):
                index += 1
                escaped = source[index]
                chars.append({"n": "\n", "r": "\r", "t": "\t"}.get(escaped, escaped))
            else:
                chars.append(char)
            index += 1
        else:
            raise ValueError("unterminated Opinet JavaScript string argument")
        values.append(html.unescape("".join(chars)))
        while index < len(source) and source[index].isspace():
            index += 1
        if index < len(source):
            if source[index] != ",":
                raise ValueError("Opinet JavaScript link arguments are not comma-separated")
            index += 1
    return tuple(values)


_JS_CALL_RE = re.compile(r"javascript:\s*([A-Za-z_$][\w$.]*)\s*\(")


def _js_function_name(href: str) -> str | None:
    """``javascript:name(...)`` 링크의 함수 이름만 돌려준다(인자 값은 담지 않는다).

    ``javascript:void(0)``·``javascript:;``처럼 아무 동작도 없는 링크는 ``None``이다.
    """
    match = _JS_CALL_RE.match(href.strip())
    if match is None or match.group(1) == "void":
        return None
    return match.group(1)[:64]


def _row_from_os_pop_href(href: str) -> dict[str, Any]:
    values = _parse_js_string_call(href, "fn_osPop")
    if len(values) != len(_OS_POP_FIELDS):
        raise ValueError(f"fn_osPop expected {len(_OS_POP_FIELDS)} arguments, got {len(values)}")
    return dict(zip(_OS_POP_FIELDS, values, strict=True))


def _row_from_illegal_dom_record(
    record: Mapping[str, Any],
    *,
    station_kind: BrowserStationKind | None = None,
) -> dict[str, Any]:
    """상세 링크가 없는 불법 행의 화면 표시값을 원시 행으로 만든다."""
    href = str(record.get("href") or "")
    values = _parse_js_string_call(href, "fnVolatInfowindow")
    if len(values) < 2:
        raise ValueError("fnVolatInfowindow expected a station id and station type")

    labels = {str(value).strip() for value in record.get("labels", ())}
    body_id = str(record.get("body_id") or "")
    price_values = [str(value).strip() for value in record.get("prices", ())]
    brand_name = strip_or_none(record.get("brand"))
    brand_key = brand_name.replace(" ", "").lower() if brand_name is not None else ""
    raw: dict[str, Any] = {
        "UNI_ID": values[0],
        "LPG_YN": values[1],
        "VLT_YN": "Y",
        "OS_NM": strip_or_none(record.get("title")) or "",
        "POLL_DIV_CD": _BRAND_NAME_TO_CODE.get(brand_key),
        "POLL_DIV_NM": brand_name,
        "SELF_DIV_CD": "Y" if "셀프" in labels else "N",
        "KPETRO_YN": "Y" if "품질" in labels else "N",
        "KPETRO_DP_YN": "Y" if "전산" in labels else "N",
        "GOOD_OS_YN": "Y" if "착한" in labels else "N",
        "GOOD_OS_YN5": "Y" if "착하디 착한주유소" in labels else "N",
        "TABLE_BODY_ID": body_id,
        "DOM_VISIBLE_FLAGS": tuple(sorted(labels)),
    }
    if station_kind == "lpg" or values[1].strip().upper() == "Y" or "lpg" in body_id.lower():
        if price_values:
            raw["K015_P"] = price_values[0]
    elif body_id in {"body1", "body11"}:
        if price_values:
            raw["B027_P"] = price_values[0]
        if len(price_values) > 1:
            raw["D047_P"] = price_values[1]
    elif body_id in {"body2", "body22"}:
        if price_values:
            raw["B034_P"] = price_values[0]
    elif body_id in {"body3", "body33"}:
        if price_values:
            raw["B027_P"] = price_values[0]
        if len(price_values) > 1:
            raw["D047_P"] = price_values[1]
    elif body_id in {"body4", "body44"}:
        if price_values:
            raw["C004_P"] = price_values[0]
    elif "lpg" in body_id.lower():
        if price_values:
            raw["K015_P"] = price_values[0]
    return raw


def _as_rows(value: Any, field_name: str) -> tuple[Mapping[str, Any], ...]:
    if value is None:
        return ()
    if isinstance(value, Mapping):
        return (value,)
    if isinstance(value, list) and all(isinstance(item, Mapping) for item in value):
        return tuple(value)
    raise OpinetServerError(f"{_SEARCH_ENDPOINT}: {field_name} must be an object, list, or null")


def _payload_list_fields(payload: Mapping[str, Any]) -> tuple[str, ...]:
    fields = [
        key
        for key in payload
        if isinstance(key, str) and (key == "list" or (key.startswith("list") and key[4:].isdigit()))
    ]
    return tuple(sorted(fields, key=lambda key: 0 if key == "list" else int(key[4:])))


@dataclass(frozen=True, slots=True)
class BrowserRegion:
    """화면의 시도·시군구·읍면동 선택값을 보존한다."""

    sido_value: str
    sido_name: str
    sigungu_value: str
    sigungu_name: str
    dong_value: str | None = None
    dong_name: str | None = None

    @property
    def sigungu_key(self) -> tuple[str, str]:
        """시도와 시군구를 조합한 안정적인 조회 키를 반환한다."""
        return self.sido_value, self.sigungu_value


@dataclass(frozen=True, slots=True)
class BrowserFuelPrice:
    """화면 응답에 포함된 유종별 가격과 갱신시각."""

    product_code: ProductCode
    price: float | None
    updated_at: datetime | None


@dataclass(frozen=True, slots=True)
class BrowserStation:
    """주유소 또는 충전소 한 건. region은 최초 검색 문맥이며 실제 소재지가 아니다."""

    region: BrowserRegion
    query_level: BrowserQueryLevel
    source_kinds: tuple[BrowserStationKind, ...]
    station_id: str | None
    name: str
    brand_code: str | None
    brand_name: str | None
    phone: str | None = field(repr=False)
    address: str | None = field(repr=False)
    business_number: str | None = field(repr=False)
    cb_code: str | None = field(repr=False)
    station_type: StationType | None
    katec_x: float | None
    katec_y: float | None
    lon: float | None
    lat: float | None
    prices: tuple[BrowserFuelPrice, ...]
    is_illegal: bool
    is_self: bool
    is_24h: bool
    is_kpetro: bool
    is_electronic: bool
    is_good: bool
    is_good_strong: bool
    is_region_franchise: bool | None
    has_carwash: bool
    has_maintenance: bool
    has_cvs: bool
    cs_yn: bool
    discount_info: str | None
    save_event_info: str | None
    representative_event_info: str | None
    on_event_info: str | None
    other_business_info: str | None
    raw: Mapping[str, Any] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "raw", _freeze_raw(self.raw))

    @property
    def is_alddle(self) -> bool:
        """상표 코드가 오피넷 알뜰 계열인지 반환한다."""
        return is_alddle(self.brand_code)

    @property
    def price_by_product(self) -> Mapping[ProductCode, BrowserFuelPrice]:
        """유종 코드별 가격 매핑을 반환한다."""
        return MappingProxyType({item.product_code: item for item in self.prices})


@dataclass(frozen=True, slots=True)
class OpinetBrowserSnapshot:
    """한 번의 지역별 화면 수집 결과."""

    collected_at: datetime
    source_url: str
    regions: tuple[BrowserRegion, ...]
    stations: tuple[BrowserStation, ...]
    #: 검색 응답 시간 초과 뒤 화면을 다시 열고 한 번 더 조회해 성공한 지역 조회 수.
    region_retry_count: int = 0


@dataclass(frozen=True, slots=True)
class OpinetBrowserThrottle:
    """화면 조작과 전체 실행 사이의 부하 분산 정책."""

    action_min_seconds: float = 0.15
    action_max_seconds: float = 0.85
    run_interval_min: timedelta = timedelta(hours=8)
    run_interval_max: timedelta = timedelta(hours=8)
    max_runs_per_24h: int = 3
    max_search_requests: int = 10_000

    def __post_init__(self) -> None:
        if self.action_min_seconds < 0 or self.action_max_seconds < self.action_min_seconds:
            raise ValueError("action delay bounds are invalid")
        if self.run_interval_min < timedelta(hours=8):
            raise ValueError("run_interval_min must be at least 8 hours")
        if self.run_interval_max > timedelta(hours=12):
            raise ValueError("run_interval_max must be at most 12 hours")
        if self.run_interval_max < self.run_interval_min:
            raise ValueError("run interval bounds are invalid")
        if not 1 <= self.max_runs_per_24h <= 3:
            raise ValueError("max_runs_per_24h must be between 1 and 3")
        if self.max_search_requests <= 0:
            raise ValueError("max_search_requests must be positive")

    def sample_action_delay(self, rng: random.Random) -> float:
        """다음 화면 조작 전에 적용할 무작위 대기시간(초)을 반환한다."""
        return rng.uniform(self.action_min_seconds, self.action_max_seconds)

    def sample_run_interval(self, rng: random.Random) -> timedelta:
        """다음 전체 수집까지의 무작위 대기시간을 반환한다."""
        seconds = rng.uniform(self.run_interval_min.total_seconds(), self.run_interval_max.total_seconds())
        return timedelta(seconds=seconds)


def _scheduled_run_delay(
    throttle: OpinetBrowserThrottle,
    rng: random.Random,
    run_started_at: Sequence[float],
    *,
    now: float,
) -> tuple[timedelta, list[float]]:
    """최근 24시간 실행 횟수를 반영한 다음 대기시간을 계산한다."""
    window_seconds = timedelta(hours=24).total_seconds()
    recent_runs = [started_at for started_at in run_started_at if started_at > now - window_seconds]
    delay = throttle.sample_run_interval(rng)
    if len(recent_runs) >= throttle.max_runs_per_24h:
        next_available_at = recent_runs[0] + window_seconds
        delay = max(delay, timedelta(seconds=max(0.0, next_available_at - now)))
    return delay, recent_runs


def _station_from_row(
    row: Mapping[str, Any],
    *,
    region: BrowserRegion,
    station_kind: BrowserStationKind,
    query_level: BrowserQueryLevel,
    select_values: Mapping[str, Any],
) -> BrowserStation:
    raw = dict(row)
    lpg_value = row.get("LPG_YN")
    if strip_or_none(lpg_value) is None:
        lpg_value = select_values.get("LPG_YN")
        if lpg_value is not None:
            raw["LPG_YN"] = lpg_value

    try:
        katec_x = to_float_or_none(row.get("GIS_X_COOR"))
        katec_y = to_float_or_none(row.get("GIS_Y_COOR"))
        lon: float | None = None
        lat: float | None = None
        if katec_x is not None and katec_y is not None:
            lon, lat = katec_to_wgs84(katec_x, katec_y)

        prices = tuple(
            BrowserFuelPrice(
                product_code=product_code,
                price=_parse_price(row.get(price_key)),
                updated_at=_parse_provider_datetime(row.get(date_key)),
            )
            for product_code, price_key, date_key in _PRODUCT_FIELDS
        )
    except (ValueError, TypeError) as exc:
        raise OpinetServerError(f"{_SEARCH_ENDPOINT}: failed to parse station row: {exc}") from exc

    return BrowserStation(
        region=region,
        query_level=query_level,
        source_kinds=(station_kind,),
        station_id=strip_or_none(row.get("UNI_ID")),
        name=strip_or_none(row.get("OS_NM")) or "",
        brand_code=strip_or_none(row.get("POLL_DIV_CO")) or strip_or_none(row.get("POLL_DIV_CD")),
        brand_name=strip_or_none(row.get("POLL_DIV_NM")),
        phone=strip_or_none(row.get("PHN_NO")),
        address=strip_or_none(row.get("RD_ADDR")),
        business_number=strip_or_none(row.get("BIZ_NO")),
        cb_code=strip_or_none(row.get("CB_CD")),
        station_type=_parse_station_type(lpg_value),
        katec_x=katec_x,
        katec_y=katec_y,
        lon=lon,
        lat=lat,
        prices=prices,
        is_illegal=to_bool_yn(row.get("VLT_YN")),
        is_self=to_bool_yn(row.get("SELF_DIV_CD")),
        is_24h=to_bool_yn(row.get("SEL24_YN")),
        is_kpetro=to_bool_yn(row.get("KPETRO_YN")),
        is_electronic=to_bool_yn(row.get("KPETRO_DP_YN")),
        is_good=to_bool_yn(row.get("GOOD_OS_YN")),
        is_good_strong=to_bool_yn(row.get("GOOD_OS_YN5")),
        is_region_franchise=_to_optional_bool_yn(row.get("RGN_FRCS_YN")),
        has_carwash=to_bool_yn(row.get("CWSH_YN")),
        has_maintenance=to_bool_yn(row.get("MAINT_YN")),
        has_cvs=to_bool_yn(row.get("CVS_YN")),
        cs_yn=to_bool_yn(row.get("CS_YN")),
        discount_info=strip_or_none(row.get("DISC_IF_CONTS")),
        save_event_info=strip_or_none(row.get("SAVE_EVENT_CONTS")),
        representative_event_info=strip_or_none(row.get("REP_EVENT_CONTS")),
        on_event_info=strip_or_none(row.get("ON_EVENT_CONTS")),
        other_business_info=strip_or_none(row.get("ETC_BIZ_CONTS")),
        raw=raw,
    )


def _station_key(station: BrowserStation) -> tuple[str, ...]:
    if station.station_id is not None:
        return ("station", station.station_id)
    return (
        station.region.sido_value,
        station.region.sigungu_value,
        station.name,
        str(station.katec_x),
        str(station.katec_y),
    )


def _merge_station(left: BrowserStation, right: BrowserStation) -> BrowserStation:
    """동일 UID의 가격·출처를 병합하고 최초 검색 지역을 대표 문맥으로 유지한다."""
    prices: list[BrowserFuelPrice] = []
    right_prices = {item.product_code: item for item in right.prices}
    for item in left.prices:
        other = right_prices.pop(item.product_code, None)
        # 가격과 갱신 시각은 하나의 입력에서 함께 선택한다. 빈 가격으로 덮지 않는다.
        if other is not None and other.price is not None:
            if item.price is None or (
                other.updated_at is not None
                and (item.updated_at is None or other.updated_at > item.updated_at)
            ):
                item = other
        prices.append(item)
    prices.extend(right_prices.values())

    def prefer(left_value: Any, right_value: Any) -> Any:
        return left_value if left_value not in (None, "") else right_value

    def merge_station_type(left_value: StationType | None, right_value: StationType | None) -> StationType | None:
        if left_value is None:
            return right_value
        if right_value is None or left_value == right_value:
            return left_value
        if StationType.BOTH in (left_value, right_value):
            return StationType.BOTH
        return StationType.BOTH

    def merge_optional_bool(left_value: bool | None, right_value: bool | None) -> bool | None:
        if left_value is True or right_value is True:
            return True
        if left_value is False and right_value is False:
            return False
        return right_value if left_value is None else left_value

    return replace(
        left,
        source_kinds=tuple(dict.fromkeys((*left.source_kinds, *right.source_kinds))),
        station_id=prefer(left.station_id, right.station_id),
        name=prefer(left.name, right.name),
        brand_code=prefer(left.brand_code, right.brand_code),
        brand_name=prefer(left.brand_name, right.brand_name),
        phone=prefer(left.phone, right.phone),
        address=prefer(left.address, right.address),
        business_number=prefer(left.business_number, right.business_number),
        cb_code=prefer(left.cb_code, right.cb_code),
        station_type=merge_station_type(left.station_type, right.station_type),
        katec_x=prefer(left.katec_x, right.katec_x),
        katec_y=prefer(left.katec_y, right.katec_y),
        lon=prefer(left.lon, right.lon),
        lat=prefer(left.lat, right.lat),
        prices=tuple(prices),
        is_illegal=left.is_illegal or right.is_illegal,
        is_self=left.is_self or right.is_self,
        is_24h=left.is_24h or right.is_24h,
        is_kpetro=left.is_kpetro or right.is_kpetro,
        is_electronic=left.is_electronic or right.is_electronic,
        is_good=left.is_good or right.is_good,
        is_good_strong=left.is_good_strong or right.is_good_strong,
        is_region_franchise=merge_optional_bool(left.is_region_franchise, right.is_region_franchise),
        has_carwash=left.has_carwash or right.has_carwash,
        has_maintenance=left.has_maintenance or right.has_maintenance,
        has_cvs=left.has_cvs or right.has_cvs,
        cs_yn=left.cs_yn or right.cs_yn,
        discount_info=prefer(left.discount_info, right.discount_info),
        save_event_info=prefer(left.save_event_info, right.save_event_info),
        representative_event_info=prefer(left.representative_event_info, right.representative_event_info),
        on_event_info=prefer(left.on_event_info, right.on_event_info),
        other_business_info=prefer(left.other_business_info, right.other_business_info),
        raw=_merge_raw(left.raw, right.raw),
    )


def parse_browser_response(
    payload: Mapping[str, Any],
    *,
    region: BrowserRegion,
    station_kind: BrowserStationKind,
    query_level: BrowserQueryLevel,
    schema_drift: SchemaDriftMode = "raise",
) -> tuple[BrowserStation, ...]:
    """지역 검색 AJAX 응답을 유종별로 합쳐 주유소 모델로 변환한다.

    ``searRgCircleAjax.do`` 응답의 ``list``부터 ``list4``까지를 합치므로
    같은 주유소가 고급휘발유·휘발유·경유·실내등유 표에 반복되어도 한 건으로
    반환한다. 불법 행은 화면 링크가 상세 팝업이 아니더라도 JSON 원본에서
    플래그와 식별자를 보존한다.

    파서가 읽는 필드의 키가 응답의 모든 행에서 사라지면 원천 형식 변경으로 보고
    알린다. 이 표는 아직 미검증이라 ``OpinetSchemaDriftWarning`` 경고와 logger ``opinet``
    기록만 하고 예외는 내지 않는다(검증 필드가 사라지면 ``OpinetSchemaDriftError``).
    """
    select_values = payload.get("selectVO")
    if not isinstance(select_values, Mapping):
        select_values = {}

    list_fields = _payload_list_fields(payload)
    if not list_fields:
        raise OpinetServerError(f"{_SEARCH_ENDPOINT}: response does not contain station lists")

    rows_by_field = {field_name: _as_rows(payload.get(field_name), field_name) for field_name in list_fields}
    check_schema_drift(
        _SEARCH_ROW_SCHEMA,
        (row for rows in rows_by_field.values() for row in rows),
        mode=schema_drift,
    )
    stations: dict[tuple[str, ...], BrowserStation] = {}
    for field_name in list_fields:
        for row in rows_by_field[field_name]:
            station = _station_from_row(
                row,
                region=region,
                station_kind=station_kind,
                query_level=query_level,
                select_values=select_values,
            )
            key = _station_key(station)
            previous = stations.get(key)
            stations[key] = station if previous is None else _merge_station(previous, station)
    return tuple(stations.values())


def _load_playwright() -> Any:
    try:
        module = importlib.import_module("playwright.async_api")
    except ModuleNotFoundError as exc:
        raise ImportError(
            "Playwright 수집기를 사용하려면 `pip install -e '.[browser]'`와 "
            "`playwright install chromium`을 실행하세요."
        ) from exc
    return getattr(module, "async_playwright")


class OpinetBrowserCollector:
    """오피넷 지역별 화면에서 지역·주유소·충전소 데이터를 수집한다.

    .. warning::
       공개 화면의 DOM, ``searRgSelect.do`` HTML, ``searRgCircleAjax.do``
       응답은 공식 API 계약이 아니므로 검증되지 않은 실험 기능이다.
       자동화 탐지 우회, 브라우저
       지문 조작, CAPTCHA 우회는 수행하지 않는다. 사이트가 접근을 거부하거나
       자동화 확인 화면을 반환하면 오류를 그대로 노출한다.

    ``headless``는 브라우저 표시 여부만 제어한다. 기본 브라우저 설정과
    기본 User-Agent를 사용하며, PC 브라우저로 위장하기 위한 패치나 stealth
    플러그인은 적용하지 않는다. 부하 분산을 위해 화면 조작 사이에는 짧은
    무작위 대기, 전체 수집 사이에는 기본 8시간의 대기를 사용한다.
    """

    def __init__(
        self,
        *,
        url: str = "https://www.opinet.co.kr/searRgSelect.do",
        headless: bool = True,
        browser_channel: str | None = None,
        timeout_ms: int = 60_000,
        query_level: BrowserQueryLevel = "sigungu",
        throttle: OpinetBrowserThrottle | None = None,
        rng: random.Random | None = None,
        checkpoint_path: str | Path | None = None,
        checkpoint_max_age: timedelta = timedelta(hours=12),
        schema_drift: SchemaDriftMode = "raise",
        min_sido_count: int = SIDO_COUNT,
        min_sigungu_count: int = 1,
    ) -> None:
        if min_sido_count < 1 or min_sigungu_count < 1:
            raise ValueError("min_sido_count and min_sigungu_count must be positive")
        if not _is_allowed_opinet_url(url):
            raise ValueError("url must be an HTTPS Opinet URL")
        if timeout_ms <= 0:
            raise ValueError("timeout_ms must be positive")
        if query_level not in ("sigungu", "dong"):
            raise ValueError("query_level must be 'sigungu' or 'dong'")
        if not timedelta(0) < checkpoint_max_age <= timedelta(hours=24):
            raise ValueError("checkpoint_max_age must be positive and at most 24 hours")
        self.url = url
        self.headless = headless
        self.browser_channel = browser_channel
        self.timeout_ms = timeout_ms
        self.query_level = query_level
        self.throttle = throttle or OpinetBrowserThrottle()
        self.rng = rng or random.Random()
        self.checkpoint_path = Path(checkpoint_path) if checkpoint_path is not None else None
        self.checkpoint_max_age = checkpoint_max_age
        self.min_sido_count = min_sido_count
        self.min_sigungu_count = min_sigungu_count
        self._search_response: Any = None
        # 원천 응답·화면 형식 변경: 검증 필드면 기본 OpinetSchemaDriftError, 미검증이면 경고만.
        self.schema_drift: SchemaDriftMode = validate_schema_drift_mode(schema_drift)
        self._phase_seconds = {name: 0.0 for name in ("selection", "response", "results")}

    @contextmanager
    def _checkpoint(self, *, read_only: bool = False) -> Iterator[BrowserCheckpoint | None]:
        if self.checkpoint_path is None:
            yield None
            return
        checkpoint = BrowserCheckpoint(self.checkpoint_path, url=self.url, query_level=self.query_level,
                                       max_age=self.checkpoint_max_age, reset=not read_only,
                                       min_sidos=self.min_sido_count)
        try:
            yield checkpoint
        finally:
            checkpoint.close()

    def acknowledge_snapshot(self, snapshot: OpinetBrowserSnapshot) -> None:
        """호출자가 DB commit을 확인한 뒤 완료 체크포인트를 소비 완료로 표시한다.

        이 호출 전 실패·프로세스 종료 시 같은 완료 스냅샷을 외부 요청 없이 반환한다.
        """
        with self._checkpoint(read_only=True) as checkpoint:
            if checkpoint is not None and checkpoint.usable:
                checkpoint.acknowledge(snapshot.collected_at)

    async def pending_snapshot(self) -> OpinetBrowserSnapshot | None:
        """미소비 완료 결과를 외부 통신 없이 읽는다. 만료·미완료이면 None이다."""
        if self.checkpoint_path is None or not self.checkpoint_path.exists():
            return None
        with self._checkpoint(read_only=True) as checkpoint:
            if checkpoint is not None and checkpoint.usable and checkpoint.meta["completed_at"]:
                return await self._collect_page(None, checkpoint)
        return None

    async def collect_once(self) -> OpinetBrowserSnapshot:
        """새 Chromium 컨텍스트로 한 번 전체 지역 수집을 실행한다."""
        with self._checkpoint() as checkpoint:
            # 저장만 실패한 실행은 Playwright를 시작하지 않고 같은 결과를 재전달한다.
            if checkpoint is not None and checkpoint.meta["completed_at"]:
                return await self._collect_page(None, checkpoint)
            return await self._collect_browser(checkpoint)

    async def _collect_browser(self, checkpoint: BrowserCheckpoint | None) -> OpinetBrowserSnapshot:
        async with self._browser_page() as (page, resource_check):
            return await self._collect_page(page, checkpoint, resource_check=resource_check)

    @asynccontextmanager
    async def open_region_search(
        self,
    ) -> AsyncIterator[Callable[[BrowserRegion, BrowserStationKind], Awaitable[tuple[BrowserStation, ...]]]]:
        """저장된 지역 코드로 필요한 검색만 같은 브라우저에서 한 번씩 조회한다."""
        if self.query_level != "sigungu":
            raise ValueError("지역 지정 조회에는 sigungu 검색 수준이 필요합니다.")
        async with self._browser_page() as (page, resource_check):
            await self._wait_for_options(page, "#SIDO_NM0")
            used = 0
            lock = asyncio.Lock()

            async def search(region: BrowserRegion, kind: BrowserStationKind) -> tuple[BrowserStation, ...]:
                nonlocal used
                if not region.sido_value or not region.sigungu_value or region.dong_value:
                    raise ValueError("시도와 시군구 코드가 필요합니다.")
                async with lock:
                    if used >= self.throttle.max_search_requests:
                        raise OpinetRateLimitError("Opinet browser search request budget exceeded")
                    used += 1
                    await resource_check()
                    await self._activate_tab(page, station_kind=kind, selector=_TAB_SELECTORS[kind])
                    stations = await self._search_region(page, region, station_kind=kind)
                    await resource_check()
                    return stations

            yield search

    @asynccontextmanager
    async def _browser_page(self) -> AsyncIterator[tuple[Any, Callable[[], Awaitable[None]]]]:
        async_playwright = _load_playwright()
        async with async_playwright() as playwright:
            launch_options: dict[str, Any] = {"headless": self.headless, "args": list(_VISUAL_RESOURCE_ARGS)}
            if self.browser_channel is not None:
                launch_options["channel"] = self.browser_channel
            browser = await playwright.chromium.launch(**launch_options)
            try:
                context = await browser.new_context()
                try:
                    page = await context.new_page()
                    async with _collection_resource_policy(page) as resource_check:
                        await self._open_search_page(page)
                        await self._pause(page)
                        yield page, resource_check
                finally:
                    await context.close()
            finally:
                await browser.close()

    async def _open_search_page(self, page: Any) -> None:
        """검색 화면을 새로 열고 응답 출처·차단 여부·최종 주소를 검증한다."""
        navigation_response = await page.goto(self.url, wait_until="domcontentloaded", timeout=self.timeout_ms)
        if navigation_response is None:
            raise OpinetServerError("Opinet browser navigation returned no response")
        self._search_response = navigation_response
        _validate_response(navigation_response, _PAGE_ENDPOINT)
        await _reject_blocked_response(navigation_response, page=page, timeout_ms=self.timeout_ms)
        final_url = str(getattr(page, "url", self.url))
        if not _is_allowed_opinet_url(final_url):
            raise OpinetServerError(f"Opinet browser navigation redirected to {final_url!r}")

    async def collect_page(self, page: Any) -> OpinetBrowserSnapshot:
        """이미 열린 Playwright 페이지에서 한 번 전체 지역 수집을 실행한다.

        단계별 진행(지역 탐색 완료, 탭 시작·끝, 탭 안의 시도 단위 진행)과 경과 시간을 ``INFO`` 로그로
        남긴다. 전체 수집이 수십 분~수 시간 걸리므로 호출자가 어디서 시간이 드는지 볼 수 있게 한다.
        """
        with self._checkpoint() as checkpoint:
            return await self._collect_page(page, checkpoint)

    async def _collect_page(
        self,
        page: Any,
        checkpoint: BrowserCheckpoint | None,
        *,
        resource_check: Callable[[], Awaitable[None]] | None = None,
    ) -> OpinetBrowserSnapshot:
        if resource_check is not None:
            await resource_check()
        started = time.monotonic()
        self._phase_seconds = dict.fromkeys(self._phase_seconds, 0.0)
        _logger.info("Opinet browser collection started: query_level=%s", self.query_level)
        regions = checkpoint.regions() if checkpoint is not None else None
        if regions is None:
            regions = await self._discover_regions(page)
            # 가격 요청과 체크포인트 저장보다 먼저 거절해야 일부 목록을 이어받지 않는다.
            sigungus = len({region.sigungu_key for region in regions})
            if sigungus < self.min_sigungu_count:
                per_sido = Counter(sido for sido, _ in {region.sigungu_key for region in regions})
                names = {region.sido_value: region.sido_name for region in regions}
                _logger.warning("Opinet browser incomplete sigungu list: %s", json.dumps(
                    {_short_names([names[value]])[0]: count for value, count in per_sido.items()}, ensure_ascii=False)[:900])
                raise OpinetIncompleteRegionsError(level="sigungu", found=sigungus, expected=self.min_sigungu_count)
            if checkpoint is not None:
                checkpoint.save_regions(regions)
        query_regions = self._query_regions(regions)
        _logger.info(
            "Opinet browser region discovery finished: regions=%d query_regions=%d elapsed=%.0fs",
            len(regions),
            len(query_regions),
            time.monotonic() - started,
        )
        if not query_regions:
            raise OpinetServerError("Opinet browser returned no queryable regions")
        completed = {(kind, index): checkpoint.load(checkpoint.key(kind, region))
                     for kind in _TAB_SELECTORS for index, region in enumerate(query_regions)} if checkpoint is not None else {}
        pending_count = sum(1 for kind in _TAB_SELECTORS for index in range(len(query_regions))
                            if completed.get((kind, index)) is None)
        _logger.info("Opinet browser checkpoint progress: completed=%d pending=%d reserved_requests=%d",
                     len(query_regions) * 2 - pending_count, pending_count,
                     checkpoint.meta["requests"] if checkpoint is not None else 0)
        search_request_count = pending_count + (checkpoint.meta["requests"] if checkpoint is not None else 0)
        if pending_count and search_request_count > self.throttle.max_search_requests:
            raise OpinetServerError(
                "Opinet browser search request budget exceeded: "
                f"{search_request_count} > {self.throttle.max_search_requests}"
            )
        stations: dict[tuple[str, ...], BrowserStation] = {}
        # 첫 조회분은 위에서 예약했다. 시간 초과 재시도는 남은 요청 상한에서 차감한다.
        retry_budget = self.throttle.max_search_requests - search_request_count

        retried = checkpoint.meta["retry_count"] if checkpoint is not None else 0
        total = len(query_regions)
        for station_kind, tab_selector in _TAB_SELECTORS.items():
            tab_started = time.monotonic()
            _logger.info(
                "Opinet browser tab started: kind=%s query_regions=%d elapsed=%.0fs",
                station_kind,
                total,
                tab_started - started,
            )
            tab_ready = False
            for index, region in enumerate(query_regions, start=1):
                if resource_check is not None:
                    await resource_check()
                found = completed.get((station_kind, index - 1))
                region_retried = False
                if found is None:
                    if not tab_ready:
                        await self._activate_tab(page, station_kind=station_kind, selector=tab_selector)
                        tab_ready = True
                    found, region_retried = await self._search_region_with_retry(
                        page, region, station_kind=station_kind, retry_allowed=retry_budget > 0,
                        checkpoint=checkpoint,
                    )
                    if resource_check is not None:
                        await resource_check()
                    if checkpoint is not None:
                        checkpoint.save(checkpoint.key(station_kind, region), found, retried=region_retried)
                if region_retried:
                    retry_budget -= 1
                    retried += 1
                for station in found:
                    key = _station_key(station)
                    previous = stations.get(key)
                    stations[key] = station if previous is None else _merge_station(previous, station)
                if index == total or query_regions[index].sido_value != region.sido_value:
                    _logger.info(
                        "Opinet browser tab progress: kind=%s sido=%s done=%d/%d stations=%d retries=%d "
                        "tab_elapsed=%.0fs elapsed=%.0fs",
                        station_kind,
                        _region_label(region.sido_value),
                        index,
                        total,
                        len(stations),
                        retried,
                        time.monotonic() - tab_started,
                        time.monotonic() - started,
                    )
            _logger.info(
                "Opinet browser tab finished: kind=%s query_regions=%d stations=%d tab_elapsed=%.0fs elapsed=%.0fs",
                station_kind,
                total,
                len(stations),
                time.monotonic() - tab_started,
                time.monotonic() - started,
            )
            _logger.info("Opinet browser cumulative phases: selection=%.1fs response=%.1fs results=%.1fs",
                         self._phase_seconds["selection"], self._phase_seconds["response"], self._phase_seconds["results"])

        if resource_check is not None:
            await resource_check()
        _logger.info(
            "Opinet browser collection finished: regions=%d stations=%d retries=%d elapsed=%.0fs",
            len(regions),
            len(stations),
            retried,
            time.monotonic() - started,
        )
        return OpinetBrowserSnapshot(
            collected_at=checkpoint.complete() if checkpoint is not None else datetime.now(_SEOUL),
            source_url=self.url,
            regions=tuple(regions),
            stations=tuple(stations.values()),
            region_retry_count=retried,
        )

    async def _activate_tab(self, page: Any, *, station_kind: BrowserStationKind, selector: str) -> None:
        locator = page.locator(selector)
        is_active = await page.evaluate(_TAB_READY_JS, arg={"selector": selector, "kind": station_kind})
        if not is_active:
            with _observe_browser_action(page, f"tab:{station_kind}"):
                async with page.expect_response(
                    lambda response: _is_post_response(response, _PAGE_ENDPOINT),
                    timeout=self.timeout_ms,
                ) as response_info:
                    await locator.click(timeout=self.timeout_ms)
            response = await response_info.value
            _validate_response(response, _PAGE_ENDPOINT)
            await _reject_blocked_response(response, page=page, timeout_ms=self.timeout_ms)
        await self._pause(page)
        await self._wait_for_page_ready(page)

    async def _wait_for_page_ready(self, page: Any) -> None:
        await page.wait_for_function(
            "() => document.readyState === 'complete'",
            timeout=self.timeout_ms,
        )

    async def _wait_for_results_dom(
        self, page: Any, *,
        previous_document: float | None = None, region: BrowserRegion | None = None,
        station_kind: BrowserStationKind = "station",
    ) -> None:
        # load handler가 추가하는 행까지 기다리고 빈 결과에도 지역·탭을 확인한다.
        await page.wait_for_function(
            "({previous, values, tab, kind}) => { "
            "if (previous !== null && performance.timeOrigin === previous) return false; "
            "if (document.readyState !== 'complete') return false; "
            "if (!document.querySelector('table.tbl_type10')) return false; "
            "if (!values.every(([selector, value]) => document.querySelector(selector)?.value === value)) return false; "
            "const matchesTab = " + _TAB_READY_JS + "; "
            "if (tab && !matchesTab({selector: tab, kind})) return false; "
            "return true; }",
            arg={"previous": previous_document,
                 "values": [["#SIDO_NM0", region.sido_value], ["#SIGUNGU_NM0", region.sigungu_value],
                            ["#DONG_NM", region.dong_value or ""]] if region is not None else [],
                 "tab": _TAB_SELECTORS[station_kind] if region is not None else None, "kind": station_kind},
            timeout=self.timeout_ms,
        )

    async def _wait_for_options(self, page: Any, selector: str) -> None:
        await page.wait_for_function(
            "selector => { const element = document.querySelector(selector); "
            "return element !== null && Array.from(element.options).some(option => option.value.trim() !== ''); }",
            arg=selector,
            timeout=self.timeout_ms,
        )

    async def run_forever(
        self,
        sink: Callable[[OpinetBrowserSnapshot], Awaitable[None]],
        *,
        stop_event: asyncio.Event | None = None,
        run_immediately: bool = True,
        on_error: Callable[[Exception], Awaitable[None]] | None = None,
    ) -> None:
        """수집 결과를 전달하고 하루 최대 3회, 기본 8시간 간격으로 반복한다.

        ``stop_event``가 설정되거나 작업이 취소되면 대기와 다음 실행을
        중단한다. 최근 24시간 실행 횟수가 ``max_runs_per_24h``에 도달하면
        다음 실행 가능 시각까지 기다린다. 수집 결과 저장은 호출자가 제공한
        ``sink``의 책임이다.
        """
        first = True
        run_started_at: list[float] = []
        while stop_event is None or not stop_event.is_set():
            if not first or not run_immediately:
                delay, run_started_at = _scheduled_run_delay(
                    self.throttle,
                    self.rng,
                    run_started_at,
                    now=time.monotonic(),
                )
                if await self._wait_or_stop(delay, stop_event):
                    return
            first = False
            run_started_at.append(time.monotonic())
            try:
                snapshot = await self.collect_once()
                await sink(snapshot)
                self.acknowledge_snapshot(snapshot)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if on_error is None:
                    raise
                await on_error(exc)

    async def _pause(self, page: Any) -> None:
        delay_ms = round(self.throttle.sample_action_delay(self.rng) * 1000)
        if delay_ms > 0:
            await page.wait_for_timeout(delay_ms)

    async def _wait_or_stop(self, delay: timedelta, stop_event: asyncio.Event | None) -> bool:
        if stop_event is None:
            await asyncio.sleep(delay.total_seconds())
            return False
        stop_task = asyncio.create_task(stop_event.wait())
        delay_task = asyncio.create_task(asyncio.sleep(delay.total_seconds()))
        stop_requested = False
        try:
            done, _ = await asyncio.wait({stop_task, delay_task}, return_when=asyncio.FIRST_COMPLETED)
            stop_requested = stop_task in done and stop_task.result()
        finally:
            for task in (stop_task, delay_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stop_task, delay_task, return_exceptions=True)
        return stop_requested

    async def _read_options(self, page: Any, selector: str) -> tuple[tuple[str, str], ...]:
        values = await page.locator(f"{selector} option").evaluate_all(
            "options => options.map(option => ({value: option.value, name: option.textContent.trim()}))"
        )
        result: list[tuple[str, str]] = []
        for item in values:
            if isinstance(item, Mapping):
                value = strip_or_none(item.get("value"))
                name = strip_or_none(item.get("name"))
                if value is not None and name is not None:
                    result.append((value, name))
        return tuple(result)

    async def _select_value(self, page: Any, selector: str, value: str, *, parent: str | None = None) -> Any:
        locator = page.locator(selector)
        current = await locator.input_value()
        if current == value:
            return
        region_endpoints = _REGION_ENDPOINTS_BY_SELECTOR.get(selector)
        dependent_selector = _DEPENDENT_SELECTOR_BY_SELECTOR.get(selector)
        response = None
        expected = None
        origin = await page.evaluate("() => performance.timeOrigin") if dependent_selector is not None else None
        navigation = False
        if region_endpoints is None:
            await locator.select_option(value=value)
        else:
            target = _region_label(value) if parent is None else f"{_region_label(parent)}/{_region_label(value)}"
            with _observe_browser_action(page, f"select:{selector}:target={target}"):
                async with page.expect_response(
                    lambda response: any(_is_post_response(response, endpoint) for endpoint in region_endpoints),
                    timeout=self.timeout_ms,
                ) as response_info:
                    await locator.select_option(value=value)
            response = await response_info.value
            response_endpoint = _matching_endpoint(str(response.url), region_endpoints)
            if response_endpoint is None:
                raise OpinetServerError("unexpected Opinet region response URL")
            _validate_response(response, response_endpoint)
            # 결과 문서는 수백 KB다. 차단 확인이 본문을 끝까지 받았으면 다시 옮기지 않는다.
            async with asyncio.timeout(self.timeout_ms / 1000):
                if not await _reject_blocked_response(response, page=page, timeout_ms=self.timeout_ms):
                    await response.body()
            if response_endpoint == "sigunguGisSelect.do":
                try:
                    sigungu_payload = await response.json()
                except Exception:
                    raise OpinetServerError(f"{response_endpoint}: invalid JSON response") from None
                expected = _sigungu_options(sigungu_payload)
            is_navigation = getattr(response.request, "is_navigation_request", None)
            navigation = callable(is_navigation) and is_navigation()
        await self._pause(page)
        if dependent_selector is not None:
            await page.wait_for_function(
                "({selector, value, dependent, expected, origin, navigation}) => { "
                "const current = document.querySelector(selector); const next = document.querySelector(dependent); "
                "if (!current || current.value !== value || !next) return false; "
                "if (navigation && (performance.timeOrigin === origin || document.readyState !== 'complete')) return false; "
                "if (Array.isArray(expected)) { const actual = Array.from(next.options) "
                ".filter(o => o.value.trim() !== '').map(o => [o.value.trim(), o.textContent.trim()]); "
                "return JSON.stringify(actual) === JSON.stringify(expected); } "
                "return dependent === '#DONG_NM' || Array.from(next.options).some(o => o.value.trim() !== ''); }",
                arg={"selector": selector, "value": value, "dependent": dependent_selector, "expected": expected,
                     "origin": origin, "navigation": navigation},
                timeout=self.timeout_ms,
            )
        return response

    async def _read_sidos(self, page: Any) -> tuple[tuple[str, str], ...]:
        """시도 목록이 다 올 때까지 기다려 읽는다. 끝내 모자라면 일부만으로 진행하지 않는다."""
        try:
            await page.wait_for_function(
                "([selector, count]) => document.readyState === 'complete' && new Set(Array.from("
                "document.querySelector(selector)?.options ?? []).map(o => o.value.trim()).filter(v => v !== '')).size >= count",
                arg=["#SIDO_NM0", self.min_sido_count],
                timeout=self.timeout_ms,
            )
        except Exception as exc:
            if not _is_timeout(exc):
                raise
        sidos = await self._read_options(page, "#SIDO_NM0")
        found = len({value for value, _ in sidos})  # 같은 시도가 되풀이된 목록을 다 온 것으로 세지 않는다
        if found < self.min_sido_count:
            await self._log_incomplete_sidos(page, sidos)
            raise OpinetIncompleteRegionsError(level="sido", found=found, expected=self.min_sido_count)
        return sidos

    async def _log_incomplete_sidos(self, page: Any, sidos: Sequence[tuple[str, str]]) -> None:
        """서버가 일부만 보냈는지, 받은 뒤 화면에서 줄었는지 가를 상태를 남긴다. 로그인 없는 공개 화면의 지역 목록뿐이다.

        화면과 서버 문서를 두 줄로 나누고 시도 이름만 싣는다. 받는 쪽이 줄마다 1,000자로 잘라도 두 목록이 모두 남는다.
        """
        names = [name for _, name in sidos]
        shown: dict[str, Any] = {"count": len(names), "distinct": len({value for value, _ in sidos}), "names": _short_names(names)}
        try:
            # evaluate에는 시간 제한이 없다. 화면이 멈췄어도 기록 때문에 수집이 매달리지 않게 한다.
            shown.update(await asyncio.wait_for(page.evaluate(_REGION_STATE_JS), timeout=_REGION_STATE_TIMEOUT_SECONDS))
        except Exception as exc:
            shown["error"] = type(exc).__name__
        _log_sido_state("page", shown)
        served: dict[str, Any] = {}
        try:
            if self._search_response is None:
                served["error"] = "no response"
            else:
                document = await asyncio.wait_for(self._search_response.text(), timeout=_REGION_STATE_TIMEOUT_SECONDS)
                served = _served_sido_state(document)
        except Exception as exc:
            served["error"] = type(exc).__name__
        _log_sido_state("server", served)

    async def _discover_regions(self, page: Any) -> list[BrowserRegion]:
        regions: list[BrowserRegion] = []
        started = time.monotonic()
        sidos = await self._read_sidos(page)
        for sido_index, (sido_value, sido_name) in enumerate(sidos, start=1):
            await self._select_value(page, "#SIDO_NM0", sido_value)
            sigungus = await self._read_options(page, "#SIGUNGU_NM0")
            if not sigungus:
                raise OpinetServerError(f"Opinet browser returned no sigungu options for {sido_value!r}")
            if self.query_level == "sigungu":
                # 시군구 조회에는 읍면동 목록이 필요 없다. 수백 번의 불필요한
                # 화면 전환과 네트워크 대기를 없애고 실제 조회 범위만 탐색한다.
                regions.extend(BrowserRegion(sido_value=sido_value, sido_name=sido_name,
                                             sigungu_value=value, sigungu_name=name)
                               for value, name in sigungus)
                _logger.info("Opinet browser discovery progress: sido=%s done=%d/%d regions=%d elapsed=%.0fs",
                             _region_label(sido_value), sido_index, len(sidos), len(regions), time.monotonic() - started)
                continue
            for sigungu_value, sigungu_name in sigungus:
                await self._select_value(page, "#SIGUNGU_NM0", sigungu_value, parent=sido_value)
                dongs = await self._read_options(page, "#DONG_NM")
                if dongs:
                    regions.extend(
                        BrowserRegion(
                            sido_value=sido_value,
                            sido_name=sido_name,
                            sigungu_value=sigungu_value,
                            sigungu_name=sigungu_name,
                            dong_value=dong_value,
                            dong_name=dong_name,
                        )
                        for dong_value, dong_name in dongs
                    )
                else:
                    regions.append(
                        BrowserRegion(
                            sido_value=sido_value,
                            sido_name=sido_name,
                            sigungu_value=sigungu_value,
                            sigungu_name=sigungu_name,
                        )
                    )
            _logger.info(
                "Opinet browser region discovery progress: sido=%s done=%d/%d sigungu=%d regions=%d elapsed=%.0fs",
                _region_label(sido_value),
                sido_index,
                len(sidos),
                len(sigungus),
                len(regions),
                time.monotonic() - started,
            )
        return regions

    def _query_regions(self, regions: Sequence[BrowserRegion]) -> tuple[BrowserRegion, ...]:
        if self.query_level == "dong":
            return tuple(regions)
        unique: dict[tuple[str, str], BrowserRegion] = {}
        for region in regions:
            unique.setdefault(
                region.sigungu_key,
                replace(region, dong_value=None, dong_name=None),
            )
        return tuple(unique.values())

    async def _read_dom_stations(
        self,
        page: Any,
        *,
        region: BrowserRegion,
        station_kind: BrowserStationKind,
    ) -> tuple[BrowserStation, ...]:
        records = await page.locator("table.tbl_type10 tbody tr").evaluate_all(
            """
            rows => rows.map(row => ({
                href: row.querySelector('a')?.getAttribute('href') || '',
                title: row.querySelector('td.rlist')?.getAttribute('title') || '',
                brand: row.querySelector('img')?.getAttribute('alt') || '',
                body_id: row.closest('tbody')?.id || '',
                prices: Array.from(row.querySelectorAll('td.price')).map(cell => cell.textContent.trim()),
                labels: Array.from(row.querySelectorAll('.ico')).map(cell => cell.textContent.trim()),
            }))
            """
        )
        stations: dict[tuple[str, ...], BrowserStation] = {}
        malformed_records = 0
        unknown_link_functions: set[str] = set()
        for record in records:
            if not isinstance(record, Mapping):
                malformed_records += 1
                continue
            href = str(record.get("href") or "")
            try:
                if href.startswith("javascript:fn_osPop("):
                    row = _row_from_os_pop_href(href)
                elif href.startswith("javascript:fnVolatInfowindow("):
                    row = _row_from_illegal_dom_record(record, station_kind=station_kind)
                else:
                    function_name = _js_function_name(href)
                    if function_name is not None:
                        unknown_link_functions.add(function_name)
                    continue
                station = _station_from_row(
                    row,
                    region=region,
                    station_kind=station_kind,
                    query_level=self.query_level,
                    select_values={},
                )
            except (ValueError, OpinetServerError):
                malformed_records += 1
                continue
            key = _station_key(station)
            previous = stations.get(key)
            stations[key] = station if previous is None else _merge_station(previous, station)
        if records and not stations and malformed_records:
            raise OpinetServerError("Opinet browser returned only malformed station rows")
        if records and not stations and unknown_link_functions:
            # 결과 행은 있는데 아는 상세 링크 함수가 하나도 없다. 화면이 링크 함수 이름을 바꾸면
            # 모든 행을 조용히 건너뛰어 "빈 지역"처럼 보이므로 형식 변경으로 다룬다.
            # 미검증: 빈 결과 행의 화면 모양을 실측하지 못했다. 경고와 logger 기록만 한다.
            report_schema_drift(
                endpoint=f"{_PAGE_ENDPOINT} DOM",
                missing={"station_link": ("fn_osPop", "fnVolatInfowindow")},
                unknown=tuple(sorted(unknown_link_functions))[:10],
                row_count=len(records),
                unverified=("station_link",),
                mode=getattr(self, "schema_drift", "raise"),
            )
        return tuple(stations.values())

    async def _search_region_with_retry(
        self,
        page: Any,
        region: BrowserRegion,
        *,
        station_kind: BrowserStationKind,
        retry_allowed: bool,
        checkpoint: BrowserCheckpoint | None = None,
    ) -> tuple[tuple[BrowserStation, ...], bool]:
        """지역 선택·조회 시간 초과와 HTTP 5xx이면 같은 지역을 한 번만 다시 조회한다.

        인증 거부·429·차단 화면·파싱 오류는 재시도하지 않는다.
        재시도 전에는 검색 화면을 다시 열고(`page.goto`) 탭을 다시 고른 뒤 지역을
        처음부터 고르므로, 첫 시도의 늦은 응답이 다시 시도한 조회의 결과로 쓰이지 않는다. 반환값의 두 번째
        요소는 재시도 요청을 썼는지 여부다(호출자가 요청 상한에서 차감).
        """
        try:
            if checkpoint is not None:
                checkpoint.reserve_request(self.throttle.max_search_requests)
            return await self._search_region(page, region, station_kind=station_kind), False
        except Exception as exc:
            transient = _is_timeout(exc) or (isinstance(exc, OpinetServerError)
                                           and exc.status_code is not None and 500 <= exc.status_code < 600)
            if not transient:
                raise
            if not retry_allowed:
                raise _region_timeout_error(exc, region, station_kind, attempts=1, note="retry=budget-exhausted") from None
        await self._reload_search_page(page, region, station_kind=station_kind)
        try:
            if checkpoint is not None:
                checkpoint.reserve_request(self.throttle.max_search_requests)
            found = await self._search_region(page, region, station_kind=station_kind, attempt=2)
        except Exception as exc:
            if not _is_timeout(exc):
                raise
            raise _region_timeout_error(exc, region, station_kind, attempts=_REGION_SEARCH_MAX_ATTEMPTS) from None
        _logger.warning(
            "Opinet browser region search succeeded on retry after a search timeout: kind=%s region=%s",
            station_kind,
            _region_path_label(region),
        )
        return found, True

    async def _reload_search_page(self, page: Any, region: BrowserRegion, *, station_kind: BrowserStationKind) -> None:
        """재시도 전에 검색 화면을 새로 열고 탭을 다시 고른다(지역은 `_search_region`이 다시 고른다)."""
        with _observe_browser_action(page, f"reload:{station_kind}:region={_region_path_label(region)}"):
            await self._open_search_page(page)
            await self._pause(page)
            await self._wait_for_options(page, "#SIDO_NM0")
        await self._activate_tab(page, station_kind=station_kind, selector=_TAB_SELECTORS[station_kind])

    async def _search_region(
        self,
        page: Any,
        region: BrowserRegion,
        *,
        station_kind: BrowserStationKind,
        attempt: int = 1,
    ) -> tuple[BrowserStation, ...]:
        selection_started = time.monotonic()
        await self._select_value(page, "#SIDO_NM0", region.sido_value)
        previous_document = await page.evaluate("() => performance.timeOrigin")
        selection_response = await self._select_value(page, "#SIGUNGU_NM0", region.sigungu_value, parent=region.sido_value)
        await self._select_value(page, "#DONG_NM", region.dong_value or "")
        for selector, expected in (
            ("#SIDO_NM0", region.sido_value),
            ("#SIGUNGU_NM0", region.sigungu_value),
            ("#DONG_NM", region.dong_value or ""),
        ):
            actual = await page.locator(selector).input_value()
            if actual != expected:
                raise OpinetServerError(
                    f"Opinet browser selected value mismatch for {selector}: "
                    f"expected {expected!r}, got {actual!r}"
                )
        automatic = self.query_level == "sigungu" and _automatic_sigungu_result(
            page, selection_response, region, station_kind,
        )
        # 자동 조회의 지역 선택은 이미 지연했다. 실제 조회 클릭이 있을 때만 추가 지연한다.
        if not automatic:
            await self._pause(page)
        response_started = time.monotonic()
        self._phase_seconds["selection"] += response_started - selection_started

        phase = f"search:{station_kind}:region={_region_path_label(region)}:attempt={attempt}"
        if automatic:
            response = selection_response
        else:
            previous_document = await page.evaluate("() => performance.timeOrigin")
            with _observe_browser_action(page, phase, timeout_error=_SearchResponseTimeoutError):
                async with page.expect_response(
                    lambda response: _is_post_response(response, _SEARCH_ENDPOINT)
                    or _is_post_response(response, _PAGE_ENDPOINT),
                    timeout=self.timeout_ms,
                ) as response_info:
                    await page.get_by_role("link", name="조회", exact=True).click(timeout=self.timeout_ms)
            response = await response_info.value
        results_started = time.monotonic()
        self._phase_seconds["response"] += results_started - response_started
        response_endpoint = _SEARCH_ENDPOINT if _has_endpoint(str(response.url), _SEARCH_ENDPOINT) else _PAGE_ENDPOINT
        # 자동 조회의 응답은 지역을 고를 때 이미 확인했다.
        if not automatic:
            _validate_response(response, response_endpoint)
            await _reject_blocked_response(response, page=page, timeout_ms=self.timeout_ms)
        content_type = (await response.header_value("content-type") or "").lower()
        if response_endpoint == _SEARCH_ENDPOINT or "json" in content_type:
            try:
                payload = await response.json()
            except Exception:
                raise OpinetServerError(f"{response_endpoint}: invalid JSON response") from None
            if not isinstance(payload, Mapping):
                raise OpinetServerError(f"{_SEARCH_ENDPOINT}: response must be a JSON object")
            found = parse_browser_response(
                payload,
                region=region,
                station_kind=station_kind,
                query_level=self.query_level,
                schema_drift=getattr(self, "schema_drift", "raise"),
            )
        else:
            is_navigation = getattr(response.request, "is_navigation_request", None)
            await self._wait_for_results_dom(
                page, region=region, station_kind=station_kind,
                previous_document=previous_document if callable(is_navigation) and is_navigation() else None,
            )
            found = await self._read_dom_stations(page, region=region, station_kind=station_kind)
        self._phase_seconds["results"] += time.monotonic() - results_started
        return found


def _region_timeout_error(
    exc: BaseException,
    region: BrowserRegion,
    station_kind: BrowserStationKind,
    *,
    attempts: int,
    note: str | None = None,
) -> OpinetServerError:
    """지역 조회 시간 초과를 지역 식별자가 담긴 안전한 진단 오류로 만든다."""
    suffix = f"; attempts={attempts}" + (f"; {note}" if note else "")
    if isinstance(exc, OpinetServerError):
        # 관찰 단계에서 이미 정제된 메시지(단계·지역·최근 이벤트)를 유지한다.
        return type(exc)(f"{exc}{suffix}", status_code=exc.status_code, headers=exc.headers)
    # 응답 이후 DOM 대기 등에서 난 원 예외 문자열은 복제하지 않는다.
    return _BrowserActionTimeoutError(
        "Opinet browser region search timed out: "
        f"phase=search:{station_kind}:region={_region_path_label(region)}; "
        f"cause={type(exc).__name__}{suffix}"
    )


__all__ = [
    "BrowserFuelPrice",
    "BrowserRegion",
    "BrowserStation",
    "BrowserQueryLevel",
    "BrowserStationKind",
    "OpinetBrowserCollector",
    "OpinetBrowserSnapshot",
    "OpinetBrowserThrottle",
    "parse_browser_response",
]
