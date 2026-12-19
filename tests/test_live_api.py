from datetime import date
from pathlib import Path
import sys
import asyncio

import pytest

from opinet import AreaCode, AvgPrice, OpinetClient, ProductCode, SortOrder, Station, StationDetail
from opinet.coords import wgs84_to_katec
from opinet.exceptions import OpinetAuthError, OpinetError
from opinet.vworld import resolve_sigungu_bjd_code


pytestmark = pytest.mark.live
PROJECT_ROOT = Path(__file__).resolve().parent.parent
PYTHON_VWORLD_ROOT = PROJECT_ROOT.parent / "python-vworld-api"


def _require_non_empty(rows: list[object], endpoint: str) -> None:
    assert rows, (
        f"{endpoint} returned an empty RESULT.OIL from the live server. "
        "Check OPINET_API_KEY provisioning or upstream API status."
    )


async def _retry_live_call(call):
    last_error: Exception | None = None
    retry_names = {"VworldAuthError", "VworldNetworkError", "VworldServerError"}
    for attempt in range(5):
        try:
            return await call()
        except Exception as exc:
            if exc.__class__.__name__ not in retry_names:
                raise
            last_error = exc
            if attempt < 4:
                await asyncio.sleep(0.5)
    assert last_error is not None
    raise last_error


@pytest.fixture
async def live_vworld_client():
    """같은 workspace의 python-vworld-api와 VWORLD_API_KEY로 VWorld live client를 만든다."""
    if PYTHON_VWORLD_ROOT.exists():
        sys.path.insert(0, str(PYTHON_VWORLD_ROOT / "src"))
    try:
        from vworld import VworldClient
    except ImportError:
        pytest.skip("python-vworld-api is required for VWorld live integration tests")
    client = VworldClient.from_env(domain="", timeout=20, max_retries=1, retry_backoff=0)
    if not client.api_key:
        pytest.skip("VWORLD_API_KEY is required for VWorld live integration tests")
    try:
        yield client
    finally:
        await client.aclose()


async def test_live_area_code_endpoint_is_reachable(live_client):
    """라이브 서버는 문서화된 RESULT/OIL JSON 감싼 구조를 반환해야 한다."""
    data = (await live_client._require_http().get("areaCode.do"))

    assert isinstance(data, dict)
    assert isinstance(data.get("RESULT"), dict)
    assert "OIL" in data["RESULT"]
    assert isinstance(data["RESULT"]["OIL"], list)


async def test_live_resolve_opinet_sigungu_code_with_vworld(live_client, live_vworld_client):
    """오피넷 시군구 코드는 VWorld district 검색으로 법정동 시군구 코드에 매핑된다."""
    areas = (await live_client.get_area_codes())
    _require_non_empty(areas, "areaCode.do")

    mapping = (await _retry_live_call(
        lambda: resolve_sigungu_bjd_code(
            "0113",
            opinet_client=live_client,
            vworld_client=live_vworld_client,
        )
    ))

    assert mapping.opinet_sigungu_code == "0113"
    assert mapping.opinet_sigungu_name == "강남구"
    assert mapping.bjd_sigungu_code == "11680"
    assert mapping.bjd_sido_code == "11"
    assert mapping.bjd_sido_name == "서울특별시"
    assert mapping.bjd_sigungu_name == "강남구"
    assert mapping.vworld_title == "서울특별시 강남구"


async def test_live_official_endpoints_parse_when_key_returns_data(live_client):
    """데이터가 있는 키에서는 실제 API로 공식 5개 엔드포인트를 간단히 검증한다."""
    areas = (await live_client.get_area_codes())
    _require_non_empty(areas, "areaCode.do")
    assert all(isinstance(row, AreaCode) for row in areas)
    assert all(isinstance(row.code, str) for row in areas)
    assert any(row.code == "01" for row in areas)
    assert areas[0].to_normalized().provider == "opinet"

    averages = (await live_client.get_national_average_price())
    _require_non_empty(averages, "avgAllPrice.do")
    assert all(isinstance(row, AvgPrice) for row in averages)
    assert all(isinstance(row.trade_date, date) for row in averages)
    assert any(row.product_code is ProductCode.GASOLINE for row in averages)
    assert averages[0].to_normalized().price == averages[0].price

    lowest = (await live_client.get_lowest_price_top20(ProductCode.GASOLINE, cnt=1))
    _require_non_empty(lowest, "lowTop10.do")
    assert len(lowest) == 1
    assert isinstance(lowest[0], Station)
    assert lowest[0].uni_id
    assert isinstance(lowest[0].price, float)
    assert lowest[0].to_normalized(endpoint="lowTop10.do").provider_station_id == lowest[0].uni_id

    nearby = (await live_client.search_stations_around(
        lon=127.0276,
        lat=37.4979,
        radius_m=1000,
        prodcd=ProductCode.GASOLINE,
    ))
    _require_non_empty(nearby, "aroundAll.do")
    assert all(isinstance(row, Station) for row in nearby)
    assert all(row.distance_m is not None for row in nearby)

    detail = (await live_client.get_station_detail(lowest[0].uni_id))
    assert isinstance(detail, StationDetail)
    assert detail.uni_id == lowest[0].uni_id
    assert isinstance(detail.prices, tuple)
    assert detail.to_normalized().provider_station_id == detail.uni_id


async def test_live_iter_stations_in_bbox_enumerates_and_dedupes(live_client):
    """근사 격자 enumeration이 실서버에서 여러 셀을 순회하며 uni_id로 dedup한다."""
    # 강남역 일대 작은 bbox + 반경 2km → aroundAll 격자가 여러 셀로 나뉜다.
    stations = [item async for item in live_client.iter_stations_in_bbox(
            min_lon=127.02,
            min_lat=37.49,
            max_lon=127.05,
            max_lat=37.51,
            radius_m=2000,
            prodcd=ProductCode.GASOLINE,
        )]
    _require_non_empty(stations, "aroundAll.do (iter_stations_in_bbox)")

    assert all(isinstance(row, Station) for row in stations)

    uni_ids = [row.uni_id for row in stations]
    assert all(uni_ids)
    # 격자 셀이 겹쳐 같은 주유소를 여러 번 만나도 최종 결과는 uni_id 기준 고유해야 한다.
    assert len(uni_ids) == len(set(uni_ids))

    # bbox는 좌표 검색 결과이므로 좌표가 반드시 채워져야 한다.
    assert all(row.lon is not None and row.lat is not None for row in stations)


async def test_live_get_area_codes_with_sido(live_client):
    """시도 코드(01=서울)로 시군구 코드 목록을 직접 조회한다."""
    sigungus = await live_client.get_area_codes(sido="01")
    _require_non_empty(sigungus, "areaCode.do?area=01")
    assert all(isinstance(row, AreaCode) and len(row.code) == 4 and row.code.startswith("01") for row in sigungus)


async def test_live_lowest_price_top20_with_area(live_client):
    """지역 코드(01=서울) 필터와 함께 최저가 주유소를 조회한다."""
    stations = await live_client.get_lowest_price_top20(ProductCode.GASOLINE, cnt=3, area="01")
    _require_non_empty(stations, "lowTop10.do?area=01")
    assert 1 <= len(stations) <= 3
    assert all(isinstance(row, Station) and row.uni_id for row in stations)


async def test_live_search_stations_around_katec_distance_sort(live_client):
    """KATEC 좌표 입력과 거리순 정렬(SortOrder.DISTANCE) + 경유(D047)를 검증한다."""
    kx, ky = wgs84_to_katec(127.0276, 37.4979)
    stations = await live_client.search_stations_around(
        katec_x=kx,
        katec_y=ky,
        radius_m=2000,
        prodcd=ProductCode.DIESEL,
        sort=SortOrder.DISTANCE,
    )
    _require_non_empty(stations, "aroundAll.do (katec + distance)")
    distances = [row.distance_m for row in stations if row.distance_m is not None]
    assert distances == sorted(distances)
    assert stations[0].to_normalized(endpoint="aroundAll.do").fuel_type.value == "diesel"


async def test_live_debug_fetch_redacts_secret(live_client, live_api_key):
    """debug_fetch()가 라이브 응답을 파싱하고 요청/응답 진단에서 인증키를 마스킹한다."""
    run = await live_client.debug_fetch("get_area_codes", {"sido": "01"})
    assert run.ok
    assert isinstance(run.parsed, list) and len(run.parsed) > 0
    assert live_api_key not in str(run.request)
    assert live_api_key not in str(run.response)


async def test_live_invalid_key_does_not_leak_secret():
    """잘못된 인증키로 라이브 호출 시 예외가 발생하더라도 원문 키가 노출되지 않는다."""
    fake_secret = "FAKE_INVALID_OPINET_SECRET_98765"
    async with OpinetClient(api_key=fake_secret, retry_backoff=0, max_retries=0) as bad_client:
        try:
            rows = await bad_client.get_national_average_price()
        except OpinetError as exc:
            assert fake_secret not in str(exc)
            assert isinstance(exc, OpinetAuthError) or exc.status_code is not None
        else:
            # 오피넷 게이트웨이가 잘못된 키에 빈 OIL 리스트를 반환하는 경우도 허용하되
            # 정상 데이터로 오인하지 않도록 비어 있음을 확인한다.
            assert rows == []
