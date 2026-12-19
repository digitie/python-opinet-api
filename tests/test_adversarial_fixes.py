"""Adversarial review 회귀 테스트 (보안, 입력 검증, Windows TZ, 메모리 누수, 체크포인트)."""

from __future__ import annotations

import gc
import logging
import math
import weakref
from datetime import date, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfoNotFoundError

import httpx
import pytest

from opinet import OpinetClient, OpinetConfig, ProductCode
from opinet._http import _CertkeyLogFilter
from opinet.client import _bbox_grid_centers, _read_env_value
from opinet.debug import build_fixture
from opinet.exceptions import OpinetInvalidParameterError, OpinetServerError
from opinet.experimental._browser_checkpoint import BrowserCheckpoint
from opinet.models import AvgPrice, _coerce_tz as models_coerce_tz
from opinet.normalized import _coerce_tz as normalized_coerce_tz
from opinet.vworld import _area_cache, resolve_sigungu_bjd_code


def test_opinet_config_repr_redacts_api_key():
    secret = "SUPER_SECRET_OPINET_KEY_12345"
    cfg = OpinetConfig(api_key=secret)
    assert secret not in repr(cfg)
    assert secret not in str(cfg)
    assert cfg.api_key == secret


def test_certkey_log_filter_redacts_case_insensitively_on_httpx_and_httpcore():
    httpx_logger = logging.getLogger("httpx")
    httpcore_logger = logging.getLogger("httpcore")
    assert any(isinstance(f, _CertkeyLogFilter) for f in httpx_logger.filters)
    assert any(isinstance(f, _CertkeyLogFilter) for f in httpcore_logger.filters)

    log_filter = _CertkeyLogFilter()
    for variant in ("certkey=MYSECRET", "CERTKEY=MYSECRET", "CertKey=MYSECRET"):
        record = logging.LogRecord(
            name="httpcore.http11",
            level=logging.DEBUG,
            pathname=__file__,
            lineno=1,
            msg="send_request_headers.started request=%s",
            args=(f"GET /api/areaCode.do?{variant}&out=json",),
            exc_info=None,
        )
        assert log_filter.filter(record) is True
        rendered = record.getMessage()
        assert "MYSECRET" not in rendered
        assert "certkey=<REDACTED>" in rendered


@pytest.mark.parametrize("status", [400, 404, 405, 422])
async def test_unhandled_4xx_raises_server_error_even_with_result_json(mock_opinet, status):
    mock_opinet.add(
        "avgAllPrice.do",
        json={"RESULT": {"OIL": []}},
        status=status,
    )
    async with OpinetClient(api_key="test-key", retry_backoff=0, max_retries=2) as client:
        with pytest.raises(OpinetServerError) as exc_info:
            await client.get_national_average_price()
    assert exc_info.value.status_code == status
    assert len(mock_opinet.calls) == 1


def test_seoul_timezone_fallback_when_tzdata_missing():
    with patch("opinet.models.ZoneInfo", side_effect=ZoneInfoNotFoundError("Asia/Seoul")):
        tz = models_coerce_tz("Asia/Seoul")
        assert tz.utcoffset(None) is not None
        assert tz.utcoffset(None).total_seconds() == 9 * 3600
        avg = AvgPrice(
            trade_date=date(2026, 12, 20),
            product_code=ProductCode.GASOLINE,
            product_name="휘발유",
            price=1650.0,
            diff=0.0,
        )
        assert avg.price_datetime().utcoffset().total_seconds() == 9 * 3600
        with pytest.raises(ZoneInfoNotFoundError):
            models_coerce_tz("America/Nonexistent")

    with patch("opinet.normalized.ZoneInfo", side_effect=ZoneInfoNotFoundError("Asia/Seoul")):
        tz = normalized_coerce_tz("Asia/Seoul")
        assert tz.utcoffset(None).total_seconds() == 9 * 3600
        with pytest.raises(ZoneInfoNotFoundError):
            normalized_coerce_tz("America/Nonexistent")

    with patch("opinet.models.ZoneInfo", side_effect=ZoneInfoNotFoundError("Asia/Seoul")):
        fixture = build_fixture(
            function_name="get_area_codes",
            case_name="tz_fallback",
            description="fallback test",
            input_data={},
            request_data={},
            response_data={},
            parsed_result=[],
            processed_result=[],
        )
        assert "+09:00" in fixture["meta"]["created_at"]


async def test_vworld_area_cache_does_not_leak_opinet_client(load_fixture, mock_opinet):
    route = mock_opinet.add("areaCode.do", json=load_fixture("area_code_root.json"))
    route.mock(
        side_effect=[
            httpx.Response(200, json=load_fixture("area_code_root.json")),
            httpx.Response(200, json=load_fixture("area_code_sido_01.json")),
        ]
    )

    class FakeVworld:
        async def search_district(self, query: str, *, category: str = "L2", size: int = 10):
            return {
                "response": {
                    "result": {
                        "items": [{"id": "11680", "title": "서울특별시 강남구"}],
                    }
                }
            }

    client = OpinetClient(api_key="ephemeral-key", retry_backoff=0, max_rps=10000)
    ref = weakref.ref(client)
    mapping = await resolve_sigungu_bjd_code("0113", opinet_client=client, vworld_client=FakeVworld())
    assert mapping.bjd_sigungu_code == "11680"
    assert client in _area_cache

    await client.aclose()
    del client
    gc.collect()

    assert ref() is None


def test_read_env_value_handles_non_utf8_file(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_bytes("OPINET_API_KEY=secret\n".encode("utf-16"))
    assert _read_env_value(env_file, "OPINET_API_KEY") is None


async def test_whitespace_poll_div_co_falls_back_to_cd(load_fixture, mock_opinet):
    low_payload = load_fixture("low_top10_B027.json")
    low_payload["RESULT"]["OIL"][0]["POLL_DIV_CO"] = "   "
    low_payload["RESULT"]["OIL"][0]["POLL_DIV_CD"] = "SKE"
    mock_opinet.add("lowTop10.do", json=low_payload)

    detail_payload = load_fixture("detail_by_id_A0010207.json")
    detail_oil = detail_payload["RESULT"]["OIL"]
    detail_row = detail_oil[0] if isinstance(detail_oil, list) else detail_oil
    detail_row["POLL_DIV_CO"] = " "
    detail_row["POLL_DIV_CD"] = "GSC"
    detail_row["GPOLL_DIV_CO"] = "  "
    detail_row["GPOLL_DIV_CD"] = "SKE"
    mock_opinet.add("detailById.do", json=detail_payload)

    async with OpinetClient(api_key="test-key", retry_backoff=0) as client:
        stations = await client.get_lowest_price_top20(ProductCode.GASOLINE, cnt=1)
        assert stations[0].brand is not None
        assert stations[0].brand.value == "SKE"

        detail = await client.get_station_detail("A0000035")
        assert detail.brand is not None
        assert detail.brand.value == "GSC"
        assert detail.sub_brand is not None
        assert detail.sub_brand.value == "SKE"


def test_bbox_grid_centers_validates_finiteness_bounds_and_clamps():
    for bad_kwargs in (
        {"min_lon": math.nan, "min_lat": 37.0, "max_lon": 127.0, "max_lat": 37.5, "radius_m": 1000},
        {"min_lon": 127.0, "min_lat": math.inf, "max_lon": 127.1, "max_lat": 37.5, "radius_m": 1000},
        {"min_lon": -181.0, "min_lat": 37.0, "max_lon": 127.0, "max_lat": 37.5, "radius_m": 1000},
        {"min_lon": 127.0, "min_lat": 37.0, "max_lon": 127.1, "max_lat": 91.0, "radius_m": 1000},
        {"min_lon": 127.0, "min_lat": 37.0, "max_lon": 127.1, "max_lat": 37.1, "radius_m": True},
        {"min_lon": 127.0, "min_lat": 37.0, "max_lon": 127.1, "max_lat": 37.1, "radius_m": 100.5},
    ):
        with pytest.raises(OpinetInvalidParameterError):
            list(_bbox_grid_centers(**bad_kwargs))

    centers = list(
        _bbox_grid_centers(min_lon=179.95, min_lat=89.95, max_lon=180.0, max_lat=90.0, radius_m=5000)
    )
    assert centers
    assert all(-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0 for lon, lat in centers)


async def test_strict_input_validation_in_client_and_debug():
    async with OpinetClient(api_key="test-key", retry_backoff=0) as client:
        with pytest.raises(OpinetInvalidParameterError):
            await client.get_lowest_price_top20(ProductCode.GASOLINE, cnt=True)  # type: ignore[arg-type]
        with pytest.raises(OpinetInvalidParameterError):
            await client.get_lowest_price_top20(ProductCode.GASOLINE, cnt=1.5)  # type: ignore[arg-type]
        with pytest.raises(OpinetInvalidParameterError):
            await client.get_lowest_price_top20(ProductCode.GASOLINE, cnt=1, area="０１")
        with pytest.raises(OpinetInvalidParameterError):
            await client.search_stations_around(lon=127.0, lat=37.5, radius_m=True)  # type: ignore[arg-type]
        with pytest.raises(OpinetInvalidParameterError):
            await client.search_stations_around(lon=127.0, lat=37.5, radius_m=500.5)  # type: ignore[arg-type]
        with pytest.raises(OpinetInvalidParameterError):
            await client.get_station_detail("   ")
        with pytest.raises(OpinetInvalidParameterError):
            await client.get_area_codes(sido="０１")

        debug = client.debug()
        assert not (await debug.get_lowest_price_top20(ProductCode.GASOLINE, cnt=True)).ok  # type: ignore[arg-type]
        assert not (await debug.search_stations_around(lon=127.0, lat=37.5, radius_m=True)).ok  # type: ignore[arg-type]
        assert not (await debug.get_station_detail("   ")).ok
        assert not (await debug.get_area_codes(sido="０１")).ok


async def test_null_or_blank_uni_id_raises_server_error(load_fixture, mock_opinet):
    low_payload = load_fixture("low_top10_B027.json")
    low_payload["RESULT"]["OIL"][0]["UNI_ID"] = None
    mock_opinet.add("lowTop10.do", json=low_payload)

    detail_payload = load_fixture("detail_by_id_A0010207.json")
    detail_oil = detail_payload["RESULT"]["OIL"]
    detail_row = detail_oil[0] if isinstance(detail_oil, list) else detail_oil
    detail_row["UNI_ID"] = "   "
    mock_opinet.add("detailById.do", json=detail_payload)

    async with OpinetClient(api_key="test-key", retry_backoff=0) as client:
        with pytest.raises(OpinetServerError, match="UNI_ID"):
            await client.get_lowest_price_top20(ProductCode.GASOLINE, cnt=1)
        with pytest.raises(OpinetServerError, match="UNI_ID"):
            await client.get_station_detail("A0000035")


def test_browser_checkpoint_close_releases_lock_even_when_db_close_fails(tmp_path: Path):
    from datetime import timedelta

    cp_path = tmp_path / "cp.sqlite"
    cp = BrowserCheckpoint(cp_path, url="https://example.test", query_level="sigungu", max_age=timedelta(hours=1))

    lock_closed = False
    real_lock_close = cp.lock.close

    def tracked_lock_close() -> None:
        nonlocal lock_closed
        lock_closed = True
        real_lock_close()

    real_db_close = cp.db.close

    def failing_db_close() -> None:
        real_db_close()
        raise RuntimeError("db close boom")

    cp.db = SimpleNamespace(close=failing_db_close)  # type: ignore[assignment]
    cp.lock = SimpleNamespace(close=tracked_lock_close)  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="db close boom"):
        cp.close()
    assert lock_closed is True
