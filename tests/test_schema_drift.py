"""원천 형식 변경(schema drift) 감지 시험.

키가 통째로 사라진 응답은 실패하고, 값이 빈 것·일부 행만 빠진 것은 정상으로 받는다.
"""

from __future__ import annotations

import copy
import logging

import pytest

from opinet import OpinetClient, OpinetSchemaDriftError, OpinetServerError
from opinet._schema import ResponseSchema, check_schema_drift
from opinet.experimental import BrowserRegion, OpinetBrowserCollector, parse_browser_response
from opinet.experimental import browser as browser_module


def _rename(rows, old, new):
    for row in rows:
        row[new] = row.pop(old)


async def test_avg_price_renamed_field_raises_drift(client, load_fixture, mock_opinet):
    payload = load_fixture("avg_all_price.json")
    _rename(payload["RESULT"]["OIL"], "PRODNM", "PROD_NAME")
    mock_opinet.add("avgAllPrice.do", json=payload)

    with pytest.raises(OpinetSchemaDriftError) as captured:
        await client.get_national_average_price()

    error = captured.value
    assert isinstance(error, OpinetServerError)
    assert error.endpoint == "avgAllPrice.do"
    assert error.missing_fields == {"product_name": ("PRODNM",)}
    assert error.unknown_keys == ("PROD_NAME",)
    assert error.row_count == 5
    # 값(제품명)은 메시지에 싣지 않는다.
    assert "휘발유" not in str(error)
    assert "PRODNM" in str(error) and "PROD_NAME" in str(error)


async def test_sparse_and_blank_fields_are_not_drift(client, load_fixture, mock_opinet):
    payload = load_fixture("avg_all_price.json")
    rows = payload["RESULT"]["OIL"]
    del rows[0]["PRODNM"]  # 일부 행에만 없는 키는 희소 필드다.
    rows[1]["PRODNM"] = ""  # 값이 빈 것은 정상 None/빈 값이다.
    mock_opinet.add("avgAllPrice.do", json=payload)

    parsed = await client.get_national_average_price()

    assert [row.product_name for row in parsed[:2]] == ["", ""]


async def test_warn_mode_logs_and_keeps_parsing(load_fixture, mock_opinet, caplog):
    payload = load_fixture("avg_all_price.json")
    _rename(payload["RESULT"]["OIL"], "PRODNM", "PROD_NAME")
    mock_opinet.add("avgAllPrice.do", json=payload)

    async with OpinetClient("test-key", retry_backoff=0, schema_drift="warn") as client:
        with caplog.at_level(logging.WARNING, logger="opinet.schema"):
            parsed = await client.get_national_average_price()

    assert len(parsed) == 5
    assert "PROD_NAME" in caplog.text


def test_invalid_schema_drift_mode_is_rejected():
    with pytest.raises(ValueError, match="schema_drift"):
        OpinetClient("test-key", schema_drift="ignore")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="schema_drift"):
        OpinetBrowserCollector(schema_drift="off")  # type: ignore[arg-type]


async def test_around_all_does_not_require_addresses(client, load_fixture, mock_opinet):
    payload = load_fixture("around_all_gangnam.json")
    for row in payload["RESULT"]["OIL"]:
        row.pop("VAN_ADR", None)
        row.pop("NEW_ADR", None)
    mock_opinet.add("aroundAll.do", json=payload)

    stations = await client.search_stations_around(lon=127.0276, lat=37.4979, radius_m=1000)

    assert stations and all(station.address_road is None for station in stations)


async def test_around_all_brand_alias_is_accepted(client, load_fixture, mock_opinet):
    payload = load_fixture("around_all_gangnam.json")
    _rename(payload["RESULT"]["OIL"], "POLL_DIV_CO", "POLL_DIV_CD")
    mock_opinet.add("aroundAll.do", json=payload)

    stations = await client.search_stations_around(lon=127.0276, lat=37.4979, radius_m=1000)

    assert all(station.brand is not None for station in stations)


async def test_low_top_missing_road_address_raises_drift(client, load_fixture, mock_opinet):
    payload = load_fixture("low_top10_B027.json")
    _rename(payload["RESULT"]["OIL"], "NEW_ADR", "ROAD_ADDR")
    mock_opinet.add("lowTop10.do", json=payload)

    with pytest.raises(OpinetSchemaDriftError) as captured:
        await client.get_lowest_price_top20("B027")

    assert captured.value.missing_fields == {"address_road": ("NEW_ADR",)}
    assert "test-key" not in str(captured.value)


@pytest.mark.parametrize(
    ("old", "new", "field"),
    [("MAINT_YN", "MAINT_FLAG", "has_maintenance"), ("OIL_PRICE", "OIL_PRICES", "prices")],
)
async def test_detail_renamed_field_raises_drift(client, load_fixture, mock_opinet, old, new, field):
    payload = load_fixture("detail_by_id_A0010207.json")
    oil = payload["RESULT"]["OIL"]
    _rename(oil if isinstance(oil, list) else [oil], old, new)
    mock_opinet.add("detailById.do", json=payload)

    with pytest.raises(OpinetSchemaDriftError) as captured:
        await client.get_station_detail("A0010207")

    assert field in captured.value.missing_fields


async def test_detail_nested_price_rename_raises_drift(client, load_fixture, mock_opinet):
    payload = load_fixture("detail_by_id_A0010207.json")
    oil = payload["RESULT"]["OIL"]
    row = oil[0] if isinstance(oil, list) else oil
    prices = row["OIL_PRICE"] if isinstance(row["OIL_PRICE"], list) else [row["OIL_PRICE"]]
    _rename(prices, "PRICE", "SALE_PRICE")
    mock_opinet.add("detailById.do", json=payload)

    with pytest.raises(OpinetSchemaDriftError) as captured:
        await client.get_station_detail("A0010207")

    assert captured.value.endpoint == "detailById.do OIL_PRICE"
    assert captured.value.missing_fields == {"price": ("PRICE",)}


def test_empty_rows_are_not_checked():
    schema = ResponseSchema(endpoint="x.do", required={"a": ("A",)})
    check_schema_drift(schema, [])


def test_unknown_keys_are_bounded_and_clipped():
    schema = ResponseSchema(endpoint="x.do", required={"a": ("A",)})
    row = {f"NEW_{index:02d}": "v" for index in range(20)}
    row["X" * 100] = "v"
    with pytest.raises(OpinetSchemaDriftError) as captured:
        check_schema_drift(schema, [row])
    assert len(captured.value.unknown_keys) == 10
    assert all(len(key) <= 64 for key in captured.value.unknown_keys)


# ── 브라우저 수집기 ───────────────────────────────────────────────────────────


@pytest.fixture
def region():
    return BrowserRegion(
        sido_value="경기도",
        sido_name="경기",
        sigungu_value="용인시수지구",
        sigungu_name="용인시수지구",
    )


def _browser_row(**overrides):
    row = {name: "N" for name in browser_module._OS_POP_FIELDS}
    row.update(
        {
            "B034_P": "99999",
            "B027_P": "1815",
            "D047_P": "1815",
            "C004_P": "99999",
            "K015_P": "99999",
            "B034_DT": " ",
            "B027_DT": "2026-09-18 18:00:41",
            "D047_DT": "2026-09-18 18:00:52",
            "C004_DT": " ",
            "K015_DT": " ",
            "GIS_X_COOR": "321217.07850",
            "GIS_Y_COOR": "525868.57030",
            "POLL_DIV_CD": "SOL",
            "OS_NM": "테스트주유소",
            "POLL_DIV_NM": "S-OIL",
            "PHN_NO": "031-000-0000",
            "RD_ADDR": "경기 용인시 수지구 테스트로 1",
            "UNI_ID": "A0000001",
            "BIZ_NO": "1234567890",
            "CB_CD": "CB",
            "RGN_FRCS_YN": "Y",
        }
    )
    row.update(overrides)
    return row


def test_browser_json_renamed_address_raises_drift(region):
    rows = [_browser_row(), _browser_row(UNI_ID="A0000002")]
    for row in rows:
        row["ROAD_ADDR"] = row.pop("RD_ADDR")

    with pytest.raises(OpinetSchemaDriftError) as captured:
        parse_browser_response(
            {"list": rows, "list2": []}, region=region, station_kind="station", query_level="sigungu"
        )

    assert captured.value.endpoint == "searRgCircleAjax.do"
    assert captured.value.missing_fields == {"RD_ADDR": ("RD_ADDR",)}
    assert captured.value.unknown_keys == ("ROAD_ADDR",)
    assert "테스트로" not in str(captured.value)


def test_browser_json_optional_fields_may_be_absent(region):
    row = _browser_row()
    del row["RGN_FRCS_YN"]
    del row["LPG_YN"]
    payload = {"selectVO": {"LPG_YN": "N"}, "list": [row]}

    stations = parse_browser_response(payload, region=region, station_kind="station", query_level="sigungu")

    assert stations[0].is_region_franchise is None


def test_browser_json_brand_alias_and_sparse_rows(region):
    first = _browser_row()
    first["POLL_DIV_CO"] = first.pop("POLL_DIV_CD")
    second = _browser_row(UNI_ID="A0000002")
    del second["PHN_NO"]  # 한 행에만 없는 키는 희소 필드다.

    stations = parse_browser_response(
        {"list": [first, second]}, region=region, station_kind="station", query_level="sigungu"
    )

    assert len(stations) == 2


def test_browser_json_warn_mode_parses(region, caplog):
    rows = [_browser_row()]
    rows[0]["ROAD_ADDR"] = rows[0].pop("RD_ADDR")

    with caplog.at_level(logging.WARNING, logger="opinet.schema"):
        stations = parse_browser_response(
            {"list": rows},
            region=region,
            station_kind="station",
            query_level="sigungu",
            schema_drift="warn",
        )

    assert stations[0].address is None
    assert "ROAD_ADDR" in caplog.text


class _DomLocator:
    def __init__(self, records):
        self.records = records

    async def evaluate_all(self, _script):
        return copy.deepcopy(self.records)


class _DomPage:
    def __init__(self, records):
        self._locator = _DomLocator(records)

    def locator(self, _selector):
        return self._locator


def _dom_record(href):
    return {"href": href, "title": "테스트", "brand": "", "body_id": "body1", "prices": [], "labels": []}


async def test_browser_dom_unknown_link_function_raises_drift(region):
    page = _DomPage([_dom_record("javascript:fn_osPopup('A0000001', 'x')")] * 2)
    collector = OpinetBrowserCollector()

    with pytest.raises(OpinetSchemaDriftError) as captured:
        await collector._read_dom_stations(page, region=region, station_kind="station")

    assert captured.value.unknown_keys == ("fn_osPopup",)
    assert "A0000001" not in str(captured.value)


async def test_browser_dom_empty_result_row_is_not_drift(region):
    page = _DomPage([_dom_record(""), _dom_record("javascript:void(0)")])

    assert await OpinetBrowserCollector()._read_dom_stations(page, region=region, station_kind="station") == ()


async def test_browser_dom_unknown_link_warn_mode_returns_empty(region, caplog):
    page = _DomPage([_dom_record("javascript:fn_osPopup('A0000001')")])
    collector = OpinetBrowserCollector(schema_drift="warn")

    with caplog.at_level(logging.WARNING, logger="opinet.experimental.browser"):
        stations = await collector._read_dom_stations(page, region=region, station_kind="station")

    assert stations == ()
    assert "fn_osPopup" in caplog.text
