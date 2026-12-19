"""오피넷 공식 5개 API 엔드포인트용 고수준 클라이언트."""

from __future__ import annotations

import logging
import math
from collections.abc import AsyncIterator, Iterator
from datetime import date, time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._convert import strip_or_none, to_bool_yn, to_date, to_float_or_none, to_time
from ._http import AsyncHttpxTransport, _redact
from ._ratelimit import AsyncTokenBucket
from ._schema import ResponseSchema, SchemaDriftMode, check_schema_drift, validate_schema_drift_mode
from .config import OpinetConfig
from .codes import BrandCode, ProductCode, SortOrder, StationType, opinet_sido_to_bjd
from .coords import katec_to_wgs84, validate_katec_xy, validate_lon_lat, wgs84_to_katec
from .exceptions import OpinetError, OpinetAuthError, OpinetInvalidParameterError, OpinetNoDataError, OpinetServerError
from .models import AreaCode, AvgPrice, OilPrice, Station, StationDetail

if TYPE_CHECKING:
    from .debug import DebugRun, OpinetDebugClient
    from .vworld import OpinetSigunguBjdMapping, _VworldDistrictClient

_logger = logging.getLogger(__name__)

# ── 응답 형식 표 (opinet-api.md §3, 공식 openApiInfo.do 기준) ───────────────────
# "모델 필드 → 원천 alias"다. 응답의 모든 행에서 alias가 하나도 없으면 형식 변경으로 본다.
# 2026-12-02 라이브 표본을 뜨지 못해(키 미승인/쿼터 추정) 모두 미검증이다 — 경고만 낸다.
_BRAND = ("POLL_DIV_CO", "POLL_DIV_CD")
_AVG_PRICE_SCHEMA = ResponseSchema(
    # 미검증: 실응답 표본 없음(명세·fixture 기준). 승격 절차는 opinet/_schema.py 머리말.
    verified=False,
    endpoint="avgAllPrice.do",
    required={
        "trade_date": ("TRADE_DT",),
        "product_code": ("PRODCD",),
        "product_name": ("PRODNM",),
        "price": ("PRICE",),
        "diff": ("DIFF",),
    },
)
_LOW_TOP_SCHEMA = ResponseSchema(
    # 미검증: 실응답 표본 없음(명세·fixture 기준). 승격 절차는 opinet/_schema.py 머리말.
    verified=False,
    endpoint="lowTop10.do",
    required={
        "uni_id": ("UNI_ID",),
        "name": ("OS_NM",),
        "brand": _BRAND,
        "price": ("PRICE",),
        "address_jibun": ("VAN_ADR",),
        "address_road": ("NEW_ADR",),
        "katec_x": ("GIS_X_COOR",),
        "katec_y": ("GIS_Y_COOR",),
    },
    # 거래 문맥 필드는 공식 명세에 없다. 오면 쓰고, 없으면 요청 제품코드로 채운다.
    optional=("DISTANCE", "PRODCD", "PRODNM", "TRADE_DT", "TRADE_TM"),
)
_AROUND_SCHEMA = ResponseSchema(
    # 미검증: 실응답 표본 없음(명세·fixture 기준). 승격 절차는 opinet/_schema.py 머리말.
    verified=False,
    endpoint="aroundAll.do",
    required={
        "uni_id": ("UNI_ID",),
        "name": ("OS_NM",),
        "brand": _BRAND,
        "price": ("PRICE",),
        "distance_m": ("DISTANCE",),
        "katec_x": ("GIS_X_COOR",),
        "katec_y": ("GIS_Y_COOR",),
    },
    # aroundAll 공식 응답은 주소를 주지 않는다(명세 §3.3). 거래 문맥도 명세 밖이다.
    optional=("VAN_ADR", "NEW_ADR", "PRODCD", "PRODNM", "TRADE_DT", "TRADE_TM"),
)
_STATION_LIST_SCHEMAS = {schema.endpoint: schema for schema in (_LOW_TOP_SCHEMA, _AROUND_SCHEMA)}
_DETAIL_SCHEMA = ResponseSchema(
    # 미검증: 실응답 표본 없음(명세·fixture 기준). 승격 절차는 opinet/_schema.py 머리말.
    verified=False,
    endpoint="detailById.do",
    required={
        "uni_id": ("UNI_ID",),
        "name": ("OS_NM",),
        "brand": _BRAND,
        "sub_brand": ("GPOLL_DIV_CO", "GPOLL_DIV_CD"),
        "station_type": ("LPG_YN",),
        "sigun_code": ("SIGUNCD",),
        "address_jibun": ("VAN_ADR",),
        "address_road": ("NEW_ADR",),
        "tel": ("TEL",),
        "katec_x": ("GIS_X_COOR",),
        "katec_y": ("GIS_Y_COOR",),
        "has_maintenance": ("MAINT_YN",),
        "has_carwash": ("CAR_WASH_YN",),
        "has_cvs": ("CVS_YN",),
        "is_kpetro": ("KPETRO_YN",),
        "prices": ("OIL_PRICE",),
    },
)
_OIL_PRICE_SCHEMA = ResponseSchema(
    # 미검증: 실응답 표본 없음(명세·fixture 기준). 승격 절차는 opinet/_schema.py 머리말.
    verified=False,
    endpoint="detailById.do OIL_PRICE",
    required={
        "product_code": ("PRODCD",),
        "price": ("PRICE",),
        "trade_date": ("TRADE_DT",),
        "trade_time": ("TRADE_TM",),
    },
)
_AREA_CODE_SCHEMA = ResponseSchema(
    # 미검증: 실응답 표본 없음(명세·fixture 기준). 승격 절차는 opinet/_schema.py 머리말.
    verified=False,
    endpoint="areaCode.do",
    required={"code": ("AREA_CD",), "name": ("AREA_NM",)},
)


def _normalize_oil(data: dict[str, Any], endpoint: str) -> list[dict[str, Any]]:
    result = data.get("RESULT")
    if not isinstance(result, dict):
        raise OpinetServerError(f"{endpoint}: RESULT must be an object")
    if "OIL" not in result:
        raise OpinetServerError(f"{endpoint}: RESULT.OIL is missing")

    oil = result["OIL"]
    if oil is None:
        return []
    if isinstance(oil, dict):
        return [oil]
    if isinstance(oil, list):
        if not all(isinstance(item, dict) for item in oil):
            raise OpinetServerError(f"{endpoint}: RESULT.OIL must contain objects")
        return oil
    raise OpinetServerError(f"{endpoint}: RESULT.OIL must be an object or list")


def _normalize_api_key(value: str | None) -> str | None:
    """복사/붙여넣기로 섞인 공백 문자를 제거한 API 키를 반환한다."""
    if value is None:
        return None
    normalized = "".join(str(value).split())
    return normalized or None


def _load_default_api_key_from_env_file() -> str | None:
    """현재 작업 디렉터리와 부모 디렉터리의 ``.env``에서 OPINET_API_KEY를 읽는다."""
    for env_path in _candidate_env_paths():
        raw_value = _read_env_value(env_path, "OPINET_API_KEY")
        normalized = _normalize_api_key(raw_value)
        if normalized is not None:
            _logger.debug("OPINET_API_KEY loaded from %s", env_path)
            return normalized
    return None


_MAX_ENV_SEARCH_DEPTH = 10


def _candidate_env_paths() -> tuple[Path, ...]:
    cwd = Path.cwd().resolve()
    paths: list[Path] = []
    for depth, directory in enumerate((cwd, *cwd.parents)):
        env_path = directory / ".env"
        if env_path not in paths:
            paths.append(env_path)
        if (directory / ".git").exists() or depth >= _MAX_ENV_SEARCH_DEPTH:
            break
    return tuple(paths)


def _read_env_value(env_path: Path, key: str) -> str | None:
    if not env_path.exists() or not env_path.is_file():
        return None
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        raw_key, raw_value = line.split("=", 1)
        if raw_key.strip().lstrip("\ufeff") == key:
            return _clean_env_value(raw_value)
    return None


def _clean_env_value(raw_value: str) -> str:
    value = raw_value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    if " #" in value:
        value = value.split(" #", 1)[0].rstrip()
    return value


def _normalize_items(value: Any, field: str, endpoint: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list) and all(isinstance(item, dict) for item in value):
        return value
    raise OpinetServerError(f"{endpoint}: {field} must be an object or list")


def _require_float(value: Any, field: str, endpoint: str) -> float:
    result = to_float_or_none(value)
    if result is None:
        raise ValueError(f"{field} is required")
    return result


def _require_date(value: Any, field: str, endpoint: str) -> date:
    result = to_date(value)
    if result is None:
        raise ValueError(f"{field} is required")
    return result


def _require_time(value: Any, field: str, endpoint: str) -> time:
    result = to_time(value)
    if result is None:
        raise ValueError(f"{field} is required")
    return result


def _brand_or_none(value: Any) -> BrandCode | None:
    text = strip_or_none(value)
    return BrandCode(text) if text else None


def _product_code(value: Any) -> ProductCode:
    text = strip_or_none(value)
    if text is None:
        raise ValueError("PRODCD is required")
    return ProductCode(text)


def _optional_product_code(value: Any) -> ProductCode | None:
    text = strip_or_none(value)
    return ProductCode(text) if text is not None else None


def _coerce_product_code(value: ProductCode | str, field: str = "prodcd") -> ProductCode:
    try:
        return ProductCode(value)
    except ValueError as exc:
        raise OpinetInvalidParameterError(f"{field} must be a valid Opinet product code") from exc


def _coerce_sort_order(value: SortOrder | str) -> SortOrder:
    try:
        return SortOrder(value)
    except ValueError as exc:
        raise OpinetInvalidParameterError("sort must be a valid Opinet sort code") from exc


def _validate_area_param(area: str) -> None:
    if not isinstance(area, str) or len(area) not in (2, 4) or not (area.isascii() and area.isdigit()):
        raise OpinetInvalidParameterError("area must be a 2-digit sido or 4-digit sigungu code")
    opinet_sido_to_bjd(area if len(area) == 2 else area[:2])


def _validate_int_range(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise OpinetInvalidParameterError(f"{name} must be between {minimum} and {maximum}")
    return value


def _validate_uni_id(uni_id: str) -> str:
    if not isinstance(uni_id, str) or not uni_id.strip():
        raise OpinetInvalidParameterError("uni_id must not be empty")
    return uni_id.strip()


def _station_type(value: Any) -> StationType:
    text = strip_or_none(value)
    if text is None:
        raise ValueError("LPG_YN is required")
    return StationType(text)


def _parse_error(endpoint: str, exc: Exception) -> OpinetServerError:
    return OpinetServerError(f"{endpoint}: failed to parse response record: {exc}")


def _coordinate_query_params(
    *,
    lon: float | None,
    lat: float | None,
    katec_x: float | None,
    katec_y: float | None,
) -> tuple[float, float]:
    has_wgs84 = lon is not None or lat is not None
    has_katec = katec_x is not None or katec_y is not None
    if has_wgs84 == has_katec:
        raise OpinetInvalidParameterError("pass exactly one of lon/lat or katec_x/katec_y")
    if has_wgs84:
        if lon is None or lat is None:
            raise OpinetInvalidParameterError("lon and lat must be passed together")
        try:
            return wgs84_to_katec(lon, lat)
        except ValueError as exc:
            raise OpinetInvalidParameterError(str(exc)) from exc
    if katec_x is None or katec_y is None:
        raise OpinetInvalidParameterError("katec_x and katec_y must be passed together")
    try:
        return validate_katec_xy(katec_x, katec_y)
    except ValueError as exc:
        raise OpinetInvalidParameterError(str(exc)) from exc


_METERS_PER_DEGREE_LAT = 111_320.0
"""위도 1도당 대략적인 거리(m). bbox grid 간격 계산용 근사."""

_MAX_BBOX_GRID_CELLS = 20_000
"""bbox grid 셀 수 상한. 초과하면 호출 폭주를 막기 위해 예외를 발생시킨다."""


def _lon_step_for_lat(lat: float, spacing_m: float, fallback: float) -> float:
    meters_per_degree_lon = _METERS_PER_DEGREE_LAT * math.cos(math.radians(lat))
    if meters_per_degree_lon <= 1.0:  # 극단 위도 방어(0 division/과도한 step)
        return fallback
    return spacing_m / meters_per_degree_lon


def _bbox_grid_centers(
    *,
    min_lon: float,
    min_lat: float,
    max_lon: float,
    max_lat: float,
    radius_m: int,
) -> Iterator[tuple[float, float]]:
    """WGS84 bbox를 반경 ``radius_m`` 원으로 빈틈없이 덮는 격자 중심점을 생성한다.

    ``iter_stations_in_bbox`` 근사 enumeration용. 인접 원이 격자 셀 모서리까지
    덮도록 중심 간격을 ``radius_m * √2``로 둔다(정사각 격자에서 셀 모서리까지의
    거리 = 간격/√2 = ``radius_m``). 경도 간격은 각 행(위도)마다 그 위도의
    ``cos`` 보정을 적용해 다시 계산한다(고정된 한 위도로 계산하면 반대편 가장자리에
    빈틈이 생긴다). 마지막 행/열은 ``max`` 경계를 넘기도록 한 칸 더 생성해 경계
    부근 누락을 막는다(좌표는 (lon, lat) 순서). 예상 셀 수가 ``_MAX_BBOX_GRID_CELLS``를
    넘으면 ``OpinetInvalidParameterError``를 발생시킨다.
    """
    try:
        min_lon, min_lat = validate_lon_lat(min_lon, min_lat)
        max_lon, max_lat = validate_lon_lat(max_lon, max_lat)
    except (TypeError, ValueError) as exc:
        raise OpinetInvalidParameterError(str(exc)) from exc
    if min_lon > max_lon or min_lat > max_lat:
        raise OpinetInvalidParameterError("bbox min 좌표는 max 좌표 이하이어야 한다")
    _validate_int_range(radius_m, "radius_m", 1, 5000)

    spacing_m = radius_m * math.sqrt(2.0)
    lat_step = spacing_m / _METERS_PER_DEGREE_LAT
    lat_count = max(1, math.ceil((max_lat - min_lat) / lat_step))

    # 셀 수 상한 검사: bbox 내에서 경도 1도가 가장 넓은(적도에 가장 가까운) 위도를
    # 기준으로 최악의 경우(격자가 가장 촘촘해지는 경우)를 추정한다.
    worst_abs_lat = 0.0 if min_lat <= 0.0 <= max_lat else min(abs(min_lat), abs(max_lat))
    worst_lon_step = _lon_step_for_lat(worst_abs_lat, spacing_m, fallback=(max_lon - min_lon) or lat_step)
    worst_lon_count = max(1, math.ceil((max_lon - min_lon) / worst_lon_step))
    total_cells = (lat_count + 1) * (worst_lon_count + 1)
    if total_cells > _MAX_BBOX_GRID_CELLS:
        raise OpinetInvalidParameterError(
            f"bbox/radius_m combination requires too many grid cells "
            f"({total_cells} > {_MAX_BBOX_GRID_CELLS}); use a smaller bbox or larger radius_m"
        )

    for i in range(lat_count + 1):
        lat = min(min_lat + i * lat_step, 90.0)
        lon_step = _lon_step_for_lat(lat, spacing_m, fallback=(max_lon - min_lon) or lat_step)
        lon_count = max(1, math.ceil((max_lon - min_lon) / lon_step))
        for j in range(lon_count + 1):
            yield (min(min_lon + j * lon_step, 180.0), lat)


class OpinetClient:
    """오피넷 공식 5개 API 엔드포인트 진입점."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        timeout: float = 10.0,
        strict_empty: bool = False,
        max_retries: int = 2,
        retry_backoff: float = 0.5,
        session: Any | None = None,
        max_rps: float = 5.0,
        rate_limiter: AsyncTokenBucket | None = None,
        schema_drift: SchemaDriftMode = "raise",
    ) -> None:
        # 검증 필드가 사라지면 기본 OpinetSchemaDriftError, "warn"이면 경고만 낸다.
        # 미검증 필드(지금은 모든 표)는 모드와 무관하게 경고만 낸다.
        self.schema_drift: SchemaDriftMode = validate_schema_drift_mode(schema_drift)
        self.config = OpinetConfig.from_env(
            api_key=api_key,
            timeout=timeout,
            strict_empty=strict_empty,
            max_retries=max_retries,
            retry_backoff=retry_backoff,
        )
        self.api_key = self.config.api_key
        self.timeout = self.config.timeout
        self.strict_empty = self.config.strict_empty
        self.rate_limiter = rate_limiter if rate_limiter is not None else AsyncTokenBucket(max_rps)
        self._transport = (
            AsyncHttpxTransport(
                self.api_key,
                timeout=self.config.timeout,
                max_retries=self.config.max_retries,
                retry_backoff=self.config.retry_backoff,
                session=session,
                rate_limiter=self.rate_limiter,
            )
            if self.api_key
            else None
        )
        self._http = self._transport
        self.closed = False

    def _require_http(self) -> AsyncHttpxTransport:
        if self._http is None:
            raise OpinetAuthError("OPINET_API_KEY is not set and api_key was not provided")
        return self._http


    async def aclose(self) -> None:
        """소유한 비동기 세션을 닫는다."""
        try:
            if self._http is not None:
                await self._http.aclose()
            self.closed = True
        except OpinetError as exc:
            exc.args = (_redact(str(exc), self.api_key),)
            raise exc from None

    async def __aenter__(self) -> "OpinetClient":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        await self.aclose()

    def debug(self) -> OpinetDebugClient:
        """디버그 실행과 fixture 저장을 돕는 별도 헬퍼를 반환한다."""
        from .debug import OpinetDebugClient

        return OpinetDebugClient(self)

    async def debug_fetch(
        self,
        function_name: str,
        params: dict[str, Any] | None = None,
        *,
        raise_errors: bool = False,
    ) -> DebugRun:
        """카탈로그 기반 제네릭 디버그 실행 진입점(``self.debug().debug_fetch(...)`` 단축 경로).

        Streamlit 디버그 UI가 쓰는 메서드로, ``function_name`` 하드코딩 분기 없이
        카탈로그의 파라미터 메타데이터로 라우팅한다. 자세한 동작은
        ``opinet.debug.OpinetDebugClient.debug_fetch``를 참고한다.
        """
        try:
            return (await self.debug().debug_fetch(function_name, params, raise_errors=raise_errors))
        except OpinetError as exc:
            exc.args = (_redact(str(exc), self.api_key),)
            raise exc from None

    def _check_schema(self, schema: ResponseSchema, rows: list[dict[str, Any]]) -> None:
        check_schema_drift(schema, rows, mode=getattr(self, "schema_drift", "raise"))

    def _handle_empty(self, rows: list[Any], endpoint: str, strict_empty: bool | None = None) -> None:
        if strict_empty is None:
            strict_empty = self.strict_empty
        if not rows and strict_empty:
            raise OpinetNoDataError(f"{endpoint}: RESULT.OIL is empty")

    def _parse_national_average_price_response(self, data: dict[str, Any]) -> list[AvgPrice]:
        """``avgAllPrice.do`` 응답 body를 평균가 모델 리스트로 변환한다."""
        endpoint = "avgAllPrice.do"
        rows = _normalize_oil(data, endpoint)
        self._check_schema(_AVG_PRICE_SCHEMA, rows)
        parsed: list[AvgPrice] = []
        for row in rows:
            try:
                parsed.append(
                    AvgPrice(
                        trade_date=_require_date(row.get("TRADE_DT"), "TRADE_DT", endpoint),
                        product_code=_product_code(row.get("PRODCD")),
                        product_name=str(strip_or_none(row.get("PRODNM")) or ""),
                        price=_require_float(row.get("PRICE"), "PRICE", endpoint),
                        diff=_require_float(row.get("DIFF"), "DIFF", endpoint),
                        raw=row,
                    )
                )
            except (ValueError, KeyError) as exc:
                raise OpinetServerError(_redact(str(_parse_error(endpoint, exc)), getattr(self, "api_key", None))) from None
        return parsed

    def _parse_station_list_response(
        self,
        data: dict[str, Any],
        endpoint: str,
        *,
        request_product_code: ProductCode,
    ) -> list[Station]:
        """``lowTop10.do``/``aroundAll.do`` 응답 body를 주유소 모델 리스트로 변환한다."""
        rows = _normalize_oil(data, endpoint)
        schema = _STATION_LIST_SCHEMAS.get(endpoint)
        if schema is not None:
            self._check_schema(schema, rows)
        return [self._build_station(row, endpoint, request_product_code=request_product_code) for row in rows]

    def _parse_station_detail_response(self, data: dict[str, Any]) -> StationDetail:
        """``detailById.do`` 응답 body를 주유소 상세 모델로 변환한다."""
        endpoint = "detailById.do"
        rows = _normalize_oil(data, endpoint)
        if not rows:
            raise OpinetNoDataError(f"{endpoint}: RESULT.OIL is empty")
        self._check_schema(_DETAIL_SCHEMA, rows)
        return self._build_station_detail(rows[0], endpoint)

    def _parse_area_codes_response(self, data: dict[str, Any]) -> list[AreaCode]:
        """``areaCode.do`` 응답 body를 지역 코드 모델 리스트로 변환한다."""
        endpoint = "areaCode.do"
        rows = _normalize_oil(data, endpoint)
        self._check_schema(_AREA_CODE_SCHEMA, rows)
        parsed: list[AreaCode] = []
        for row in rows:
            code = strip_or_none(row.get("AREA_CD"))
            name = strip_or_none(row.get("AREA_NM"))
            if code is None or name is None:
                raise OpinetServerError(f"{endpoint}: AREA_CD and AREA_NM are required")
            if len(code) not in (2, 4) or not code.isdigit():
                raise OpinetServerError(f"{endpoint}: AREA_CD must be a 2-digit sido or 4-digit sigungu code")
            parsed.append(AreaCode(code=code, name=name, raw=row))
        return parsed

    async def get_national_average_price(self) -> list[AvgPrice]:
        """전국 주유소 평균가격을 조회한다.

        ``avgAllPrice.do``(apiId=4)를 호출하며 날짜와 가격 필드는 각각
        ``date``와 ``float``로 변환된다.
        """
        try:
            endpoint = "avgAllPrice.do"
            parsed = self._parse_national_average_price_response((await self._require_http().get(endpoint)))
            self._handle_empty(parsed, endpoint)
            return parsed
        except OpinetError as exc:
            exc.args = (_redact(str(exc), self.api_key),)
            raise exc from None

    async def get_lowest_price_top20(
        self,
        prodcd: ProductCode | str,
        cnt: int = 10,
        area: str | None = None,
    ) -> list[Station]:
        """전국/지역별 최저가 주유소 목록을 조회한다.

        ``lowTop10.do``(apiId=2)를 호출하며 ``cnt``는 1~20만 허용한다.
        """
        try:
            _validate_int_range(cnt, "cnt", 1, 20)
            if area is not None:
                _validate_area_param(area)
            endpoint = "lowTop10.do"
            product_code = _coerce_product_code(prodcd)
            params: dict[str, Any] = {"prodcd": product_code.value, "cnt": cnt}
            if area is not None:
                params["area"] = area
            parsed = self._parse_station_list_response(
                (await self._require_http().get(endpoint, params=params)),
                endpoint,
                request_product_code=product_code,
            )
            self._handle_empty(parsed, endpoint)
            return parsed
        except OpinetError as exc:
            exc.args = (_redact(str(exc), self.api_key),)
            raise exc from None

    async def search_stations_around(
        self,
        *,
        lon: float | None = None,
        lat: float | None = None,
        katec_x: float | None = None,
        katec_y: float | None = None,
        radius_m: int = 5000,
        prodcd: ProductCode | str = ProductCode.GASOLINE,
        sort: SortOrder | str = SortOrder.PRICE,
    ) -> list[Station]:
        """주어진 좌표 반경 내 주유소를 검색한다.

        ``aroundAll.do``(apiId=3)를 호출한다. 공개 입력은 WGS84 ``lon``/``lat``
        또는 오피넷 KATEC ``katec_x``/``katec_y`` 쌍 중 하나만 받는다.
        """
        try:
            _validate_int_range(radius_m, "radius_m", 1, 5000)
            x, y = _coordinate_query_params(lon=lon, lat=lat, katec_x=katec_x, katec_y=katec_y)

            product_code = _coerce_product_code(prodcd)
            sort_order = _coerce_sort_order(sort)
            endpoint = "aroundAll.do"
            parsed = self._parse_station_list_response(
                (await self._require_http().get(
                    endpoint,
                    params={
                        "x": x,
                        "y": y,
                        "radius": radius_m,
                        "prodcd": product_code.value,
                        "sort": sort_order.value,
                    },
                )),
                endpoint,
                request_product_code=product_code,
            )
            self._handle_empty(parsed, endpoint)
            return parsed
        except OpinetError as exc:
            exc.args = (_redact(str(exc), self.api_key),)
            raise exc from None

    async def get_station_detail(self, uni_id: str) -> StationDetail:
        """주유소 ID로 상세정보를 조회한다.

        ``detailById.do``(apiId=1)를 호출한다. ``LPG_YN``은
        ``station_type``으로, ``KPETRO_YN``은 ``is_kpetro``로 매핑한다.
        """
        try:
            normalized_id = _validate_uni_id(uni_id)
            endpoint = "detailById.do"
            return self._parse_station_detail_response((await self._require_http().get(endpoint, params={"id": normalized_id})))
        except OpinetError as exc:
            exc.args = (_redact(str(exc), self.api_key),)
            raise exc from None

    async def get_area_codes(self, sido: str | None = None) -> list[AreaCode]:
        """시도 또는 시군구 코드를 조회한다.

        ``areaCode.do``(apiId=5)를 호출하며 코드값은 선행 0을 보존하는
        ``str``로 반환한다.
        """
        try:
            if sido is not None and (not isinstance(sido, str) or len(sido) != 2 or not (sido.isascii() and sido.isdigit())):
                raise OpinetInvalidParameterError("sido must be a 2-digit code")
            if sido is not None:
                opinet_sido_to_bjd(sido)
            endpoint = "areaCode.do"
            params = {"area": sido} if sido is not None else None
            parsed = self._parse_area_codes_response((await self._require_http().get(endpoint, params=params)))
            self._handle_empty(parsed, endpoint)
            return parsed
        except OpinetError as exc:
            exc.args = (_redact(str(exc), self.api_key),)
            raise exc from None

    async def iter_stations_in_bbox(
        self,
        *,
        min_lon: float,
        min_lat: float,
        max_lon: float,
        max_lat: float,
        radius_m: int = 5000,
        prodcd: ProductCode | str = ProductCode.GASOLINE,
        sort: SortOrder | str = SortOrder.PRICE,
    ) -> AsyncIterator[Station]:
        """WGS84 bbox 내 주유소를 ``uni_id`` 기준 중복 제거하며 순회한다(근사 enumeration).

        **OpiNet OpenAPI에는 지역/전국 단위 주유소 목록(bulk) 엔드포인트가 없다**
        (공개 5종: ``aroundAll``/``lowTop10``/``detailById``/``areaCode``/
        ``avgAllPrice``). 따라서 본 메서드는 반경 ≤5km ``search_stations_around``을
        bbox 전체에 격자(``_bbox_grid_centers``)로 호출하고 ``uni_id`` 기준 dedup해
        근사 목록을 stream한다. 빈 격자 셀(``OpinetNoDataError``)은 건너뛴다.

        주의:
        - **호출 수가 면적에 비례해 급증한다.** 예: 전국(약 1000km×550km)을
          ``radius_m=5000``으로 덮으면 ~1만+ 회 호출 → OpiNet 일일 쿼터/ToS 위협.
          시군구 등 **bounded 영역**에 쓰는 것을 권장한다. rate-limit/쿼터는 호출
          측 책임이다.
        - ``aroundAll``은 ``tel``/``lpg_yn``(주유소 유형)을 주지 않는다. 이 필드가
          필요하면 ``uni_id``로 ``get_station_detail``을 별도 호출(N+1)해야 한다.
        """
        try:
            seen: set[str] = set()
            for center_lon, center_lat in _bbox_grid_centers(
                min_lon=min_lon,
                min_lat=min_lat,
                max_lon=max_lon,
                max_lat=max_lat,
                radius_m=radius_m,
            ):
                try:
                    stations = (await self.search_stations_around(
                        lon=center_lon,
                        lat=center_lat,
                        radius_m=radius_m,
                        prodcd=prodcd,
                        sort=sort,
                    ))
                except OpinetNoDataError:
                    continue
                for station in stations:
                    if station.uni_id in seen:
                        continue
                    seen.add(station.uni_id)
                    yield station
        except OpinetError as exc:
            exc.args = (_redact(str(exc), self.api_key),)
            raise exc from None

    async def resolve_sigungu_bjd_code(
        self,
        sigungu_code: str,
        *,
        vworld_client: "_VworldDistrictClient",
    ) -> OpinetSigunguBjdMapping:
        """VWorld 행정구역 검색으로 오피넷 시군구 코드를 법정동 코드로 해석한다."""

        try:
            from .vworld import resolve_sigungu_bjd_code

            return (await resolve_sigungu_bjd_code(
                sigungu_code,
                opinet_client=self,
                vworld_client=vworld_client,
            ))
        except OpinetError as exc:
            exc.args = (_redact(str(exc), self.api_key),)
            raise exc from None

    def _build_station(
        self,
        row: dict[str, Any],
        endpoint: str,
        *,
        request_product_code: ProductCode | None = None,
    ) -> Station:
        try:
            katec_x = _require_float(row.get("GIS_X_COOR"), "GIS_X_COOR", endpoint)
            katec_y = _require_float(row.get("GIS_Y_COOR"), "GIS_Y_COOR", endpoint)
            lon, lat = katec_to_wgs84(katec_x, katec_y)
            product_code = _optional_product_code(row.get("PRODCD")) or request_product_code
            uni_id = strip_or_none(row.get("UNI_ID"))
            if uni_id is None:
                raise ValueError("UNI_ID is required")
            return Station(
                uni_id=uni_id,
                name=str(strip_or_none(row.get("OS_NM")) or ""),
                brand=_brand_or_none(strip_or_none(row.get("POLL_DIV_CO")) or row.get("POLL_DIV_CD")),
                price=to_float_or_none(row.get("PRICE")),
                address_jibun=strip_or_none(row.get("VAN_ADR")),
                address_road=strip_or_none(row.get("NEW_ADR")),
                katec_x=katec_x,
                katec_y=katec_y,
                lon=lon,
                lat=lat,
                distance_m=to_float_or_none(row.get("DISTANCE")),
                product_code=product_code,
                product_name=strip_or_none(row.get("PRODNM")),
                trade_date=to_date(row.get("TRADE_DT")),
                trade_time=to_time(row.get("TRADE_TM")),
                raw=row,
            )
        except (ValueError, KeyError) as exc:
            raise OpinetServerError(_redact(str(_parse_error(endpoint, exc)), getattr(self, "api_key", None))) from None

    def _build_station_detail(self, row: dict[str, Any], endpoint: str) -> StationDetail:
        try:
            katec_x = _require_float(row.get("GIS_X_COOR"), "GIS_X_COOR", endpoint)
            katec_y = _require_float(row.get("GIS_Y_COOR"), "GIS_Y_COOR", endpoint)
            lon, lat = katec_to_wgs84(katec_x, katec_y)
            price_rows = _normalize_items(row.get("OIL_PRICE"), "OIL_PRICE", endpoint)
            self._check_schema(_OIL_PRICE_SCHEMA, price_rows)
            prices = tuple(self._build_oil_price(item, endpoint) for item in price_rows)
            sigun_code = strip_or_none(row.get("SIGUNCD"))
            if sigun_code is None:
                raise ValueError("SIGUNCD is required")
            uni_id = strip_or_none(row.get("UNI_ID"))
            if uni_id is None:
                raise ValueError("UNI_ID is required")
            return StationDetail(
                uni_id=uni_id,
                name=str(strip_or_none(row.get("OS_NM")) or ""),
                brand=_brand_or_none(strip_or_none(row.get("POLL_DIV_CO")) or row.get("POLL_DIV_CD")),
                sub_brand=_brand_or_none(strip_or_none(row.get("GPOLL_DIV_CO")) or row.get("GPOLL_DIV_CD")),
                station_type=_station_type(row.get("LPG_YN")),
                sigun_code=sigun_code,
                address_jibun=strip_or_none(row.get("VAN_ADR")),
                address_road=strip_or_none(row.get("NEW_ADR")),
                tel=strip_or_none(row.get("TEL")),
                katec_x=katec_x,
                katec_y=katec_y,
                lon=lon,
                lat=lat,
                has_maintenance=to_bool_yn(row.get("MAINT_YN")),
                has_carwash=to_bool_yn(row.get("CAR_WASH_YN")),
                has_cvs=to_bool_yn(row.get("CVS_YN")),
                is_kpetro=to_bool_yn(row.get("KPETRO_YN")),
                prices=prices,
                raw=row,
            )
        except (ValueError, KeyError) as exc:
            raise OpinetServerError(_redact(str(_parse_error(endpoint, exc)), getattr(self, "api_key", None))) from None

    def _build_oil_price(self, row: dict[str, Any], endpoint: str) -> OilPrice:
        try:
            return OilPrice(
                product_code=_product_code(row.get("PRODCD")),
                price=to_float_or_none(row.get("PRICE")),
                trade_date=_require_date(row.get("TRADE_DT"), "TRADE_DT", endpoint),
                trade_time=_require_time(row.get("TRADE_TM"), "TRADE_TM", endpoint),
                raw=row,
            )
        except (ValueError, KeyError) as exc:
            raise OpinetServerError(_redact(str(_parse_error(endpoint, exc)), getattr(self, "api_key", None))) from None
