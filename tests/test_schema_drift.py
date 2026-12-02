"""원천 형식 변경(schema drift) 감지 시험.

키가 통째로 사라진 응답은 알리고, 값이 빈 것·일부 행만 빠진 것은 정상으로 받는다.
검증 필드가 사라지면 기본 예외, 미검증 필드(지금은 모든 표)만 사라지면 경고만 낸다.
모든 형식 변경은 logger ``opinet``에 매번 남는다.
"""

from __future__ import annotations

import copy
import logging

import pytest

from opinet import OpinetClient, OpinetSchemaDriftError, OpinetSchemaDriftWarning, OpinetServerError
from opinet._schema import ResponseSchema, check_schema_drift
from opinet.client import (
    _AREA_CODE_SCHEMA,
    _AROUND_SCHEMA,
    _AVG_PRICE_SCHEMA,
    _DETAIL_SCHEMA,
    _LOW_TOP_SCHEMA,
    _OIL_PRICE_SCHEMA,
)
from opinet.experimental import BrowserRegion, OpinetBrowserCollector, parse_browser_response
from opinet.experimental import browser as browser_module

_VERIFIED = ResponseSchema(endpoint="x.do", required={"a": ("A",), "b": ("B", "B2")})


def _rename(rows, old, new):
    for row in rows:
        row[new] = row.pop(old)


# ── 공통 검사기 ──────────────────────────────────────────────────────────────


def test_verified_field_missing_raises_and_logs(caplog):
    with caplog.at_level(logging.WARNING, logger="opinet"):
        with pytest.raises(OpinetSchemaDriftError) as captured:
            check_schema_drift(_VERIFIED, [{"A": "secret-value", "C": "x"}])

    error = captured.value
    assert isinstance(error, OpinetServerError)
    assert error.retryable is False
    assert error.missing_fields == {"b": ("B", "B2")}
    assert error.unknown_keys == ("C",)
    assert error.unverified_fields == ()
    assert error.row_count == 1
    assert "secret-value" not in str(error)
    assert "b(B|B2)" in caplog.text


def test_alias_blank_and_sparse_are_not_drift():
    check_schema_drift(_VERIFIED, [{"A": "", "B2": None}])
    check_schema_drift(_VERIFIED, [{"A": "1"}, {"B": "2"}])
    check_schema_drift(_VERIFIED, [])


def test_warn_mode_warns_and_logs_every_time(caplog):
    with caplog.at_level(logging.WARNING, logger="opinet"):
        for _ in range(2):
            with pytest.warns(OpinetSchemaDriftWarning):
                check_schema_drift(_VERIFIED, [{"A": "1"}], mode="warn")

    assert caplog.text.count("b(B|B2)") == 2


def test_only_unverified_missing_warns_even_in_raise_mode():
    schema = ResponseSchema(endpoint="x.do", required={"a": ("A",), "b": ("B",)}, unverified=frozenset({"b"}))

    with pytest.warns(OpinetSchemaDriftWarning, match=r"b\(B\)\[미검증\]"):
        check_schema_drift(schema, [{"A": "1"}])


def test_verified_and_unverified_missing_together_raise_with_marks():
    schema = ResponseSchema(endpoint="x.do", required={"a": ("A",), "b": ("B",)}, unverified=frozenset({"b"}))

    with pytest.raises(OpinetSchemaDriftError) as captured:
        check_schema_drift(schema, [{"C": "1"}])

    assert captured.value.unverified_fields == ("b",)
    assert "[미검증]" in str(captured.value)


def test_unknown_keys_are_bounded_and_clipped():
    row = {f"NEW_{index:02d}": "v" for index in range(20)}
    row["X" * 100] = "v"
    with pytest.raises(OpinetSchemaDriftError) as captured:
        check_schema_drift(_VERIFIED, [row])
    assert len(captured.value.unknown_keys) == 10
    assert all(len(key) <= 64 for key in captured.value.unknown_keys)


def test_schema_rejects_unverified_names_outside_table():
    with pytest.raises(ValueError):
        ResponseSchema(endpoint="x.do", required={"a": ("A",)}, unverified=frozenset({"z"}))


def test_invalid_schema_drift_mode_is_rejected():
    with pytest.raises(ValueError, match="schema_drift"):
        OpinetClient("test-key", schema_drift="ignore")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="schema_drift"):
        OpinetBrowserCollector(schema_drift="off")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "schema",
    [_AVG_PRICE_SCHEMA, _LOW_TOP_SCHEMA, _AROUND_SCHEMA, _DETAIL_SCHEMA, _OIL_PRICE_SCHEMA, _AREA_CODE_SCHEMA],
    ids=lambda schema: schema.endpoint,
)
def test_official_api_tables_are_unverified_until_live_sample(schema):
    # 2026-12-02 라이브 표본을 뜨지 못했다. 표본을 남기고 승격하면 이 시험을 고친다.
    assert schema.verified is False


# ── 공식 API(미검증 표: 경고만, 파싱은 계속) ────────────────────────────────────


async def test_avg_price_renamed_field_warns_and_keeps_parsing(client, load_fixture, mock_opinet, caplog):
    payload = load_fixture("avg_all_price.json")
    _rename(payload["RESULT"]["OIL"], "PRODNM", "PROD_NAME")
    mock_opinet.add("avgAllPrice.do", json=payload)

    with caplog.at_level(logging.WARNING, logger="opinet"):
        with pytest.warns(OpinetSchemaDriftWarning) as recorded:
            parsed = await client.get_national_average_price()

    assert len(parsed) == 5
    message = str(recorded[0].message)
    assert "product_name(PRODNM)[미검증]" in message and "PROD_NAME" in message
    # 값(제품명)은 메시지에 싣지 않는다.
    assert "휘발유" not in message
    assert "PROD_NAME" in caplog.text


async def test_sparse_and_blank_fields_are_not_drift(client, load_fixture, mock_opinet, recwarn):
    payload = load_fixture("avg_all_price.json")
    rows = payload["RESULT"]["OIL"]
    del rows[0]["PRODNM"]  # 일부 행에만 없는 키는 희소 필드다.
    rows[1]["PRODNM"] = ""  # 값이 빈 것은 정상이다.
    mock_opinet.add("avgAllPrice.do", json=payload)

    parsed = await client.get_national_average_price()

    assert [row.product_name for row in parsed[:2]] == ["", ""]
    assert not [item for item in recwarn if issubclass(item.category, OpinetSchemaDriftWarning)]


async def test_around_all_does_not_require_addresses(client, load_fixture, mock_opinet, recwarn):
    payload = load_fixture("around_all_gangnam.json")
    for row in payload["RESULT"]["OIL"]:
        row.pop("VAN_ADR", None)
        row.pop("NEW_ADR", None)
    mock_opinet.add("aroundAll.do", json=payload)

    stations = await client.search_stations_around(lon=127.0276, lat=37.4979, radius_m=1000)

    assert stations and all(station.address_road is None for station in stations)
    assert not [item for item in recwarn if issubclass(item.category, OpinetSchemaDriftWarning)]


async def test_low_top_missing_road_address_warns(client, load_fixture, mock_opinet):
    payload = load_fixture("low_top10_B027.json")
    _rename(payload["RESULT"]["OIL"], "NEW_ADR", "ROAD_ADDR")
    mock_opinet.add("lowTop10.do", json=payload)

    with pytest.warns(OpinetSchemaDriftWarning, match=r"address_road\(NEW_ADR\)\[미검증\]") as recorded:
        stations = await client.get_lowest_price_top20("B027")

    assert all(station.address_road is None for station in stations)
    assert "test-key" not in str(recorded[0].message)


@pytest.mark.parametrize(
    ("old", "new", "field"),
    [("MAINT_YN", "MAINT_FLAG", "has_maintenance"), ("OIL_PRICE", "OIL_PRICES", "prices")],
)
async def test_detail_renamed_field_warns(client, load_fixture, mock_opinet, old, new, field):
    payload = load_fixture("detail_by_id_A0010207.json")
    oil = payload["RESULT"]["OIL"]
    _rename(oil if isinstance(oil, list) else [oil], old, new)
    mock_opinet.add("detailById.do", json=payload)

    with pytest.warns(OpinetSchemaDriftWarning, match=field):
        await client.get_station_detail("A0010207")


async def test_detail_nested_price_rename_warns(client, load_fixture, mock_opinet):
    payload = load_fixture("detail_by_id_A0010207.json")
    oil = payload["RESULT"]["OIL"]
    row = oil[0] if isinstance(oil, list) else oil
    prices = row["OIL_PRICE"] if isinstance(row["OIL_PRICE"], list) else [row["OIL_PRICE"]]
    _rename(prices, "PRICE", "SALE_PRICE")
    mock_opinet.add("detailById.do", json=payload)

    with pytest.warns(OpinetSchemaDriftWarning, match=r"detailById\.do OIL_PRICE"):
        detail = await client.get_station_detail("A0010207")

    assert all(price.price is None for price in detail.prices)


# ── 브라우저 수집기(미검증 표: transport 유가 수집을 추측으로 멈추지 않는다) ──────────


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


def test_browser_search_table_is_unverified():
    assert browser_module._SEARCH_ROW_SCHEMA.verified is False


def test_browser_json_renamed_address_warns_and_keeps_collecting(region, caplog):
    rows = [_browser_row(), _browser_row(UNI_ID="A0000002")]
    for row in rows:
        row["ROAD_ADDR"] = row.pop("RD_ADDR")

    with caplog.at_level(logging.INFO, logger="opinet"):
        with pytest.warns(OpinetSchemaDriftWarning) as recorded:
            stations = parse_browser_response(
                {"list": rows, "list2": []}, region=region, station_kind="station", query_level="sigungu"
            )

    assert len(stations) == 2 and all(station.address is None for station in stations)
    message = str(recorded[0].message)
    assert "searRgCircleAjax.do" in message and "RD_ADDR(RD_ADDR)[미검증]" in message
    assert "ROAD_ADDR" in message and "테스트로" not in message
    # 지역마다 부르는 미검증 표라 실응답 표본을 남길 때까지 INFO로만 남긴다.
    drift_records = [record for record in caplog.records if "searRgCircleAjax.do" in record.getMessage()]
    assert drift_records and all(record.levelno == logging.INFO for record in drift_records)


def test_browser_search_table_logs_info_and_other_tables_warning():
    assert browser_module._SEARCH_ROW_SCHEMA.unverified_log_level == logging.INFO
    assert _AVG_PRICE_SCHEMA.unverified_log_level == logging.WARNING


def test_recorded_region_search_used_dom_path_not_json():
    import json
    from pathlib import Path

    path = Path(__file__).parent / "fixtures" / "schema-drift" / "searRgSelect_seoul_jongno_20261202.json"
    recorded = json.loads(path.read_text(encoding="utf-8"))

    assert recorded["stations"] > 0
    assert all(item["url_path"] == "searRgSelect.do" for item in recorded["responses"])
    # DOM 경로가 만든 행 키는 fn_osPop 인자 목록과 같다.
    assert set(recorded["dom_station_raw_keys"]) == set(browser_module._OS_POP_FIELDS)


def test_browser_json_optional_fields_may_be_absent(region, recwarn):
    row = _browser_row()
    del row["RGN_FRCS_YN"]
    del row["LPG_YN"]
    payload = {"selectVO": {"LPG_YN": "N"}, "list": [row]}

    stations = parse_browser_response(payload, region=region, station_kind="station", query_level="sigungu")

    assert stations[0].is_region_franchise is None
    assert not [item for item in recwarn if issubclass(item.category, OpinetSchemaDriftWarning)]


def test_browser_json_brand_alias_and_sparse_rows(region, recwarn):
    first = _browser_row()
    first["POLL_DIV_CO"] = first.pop("POLL_DIV_CD")
    second = _browser_row(UNI_ID="A0000002")
    del second["PHN_NO"]  # 한 행에만 없는 키는 희소 필드다.

    stations = parse_browser_response(
        {"list": [first, second]}, region=region, station_kind="station", query_level="sigungu"
    )

    assert len(stations) == 2
    assert not [item for item in recwarn if issubclass(item.category, OpinetSchemaDriftWarning)]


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


async def test_browser_dom_unknown_link_function_warns(region, caplog):
    page = _DomPage([_dom_record("javascript:fn_osPopup('A0000001', 'x')")] * 2)

    with caplog.at_level(logging.WARNING, logger="opinet"):
        with pytest.warns(OpinetSchemaDriftWarning, match=r"station_link.*\[미검증\]") as recorded:
            stations = await OpinetBrowserCollector()._read_dom_stations(
                page, region=region, station_kind="station"
            )

    assert stations == ()
    assert "fn_osPopup" in str(recorded[0].message)
    assert "A0000001" not in str(recorded[0].message)
    assert "fn_osPopup" in caplog.text


async def test_browser_dom_empty_result_row_is_not_drift(region, recwarn):
    page = _DomPage([_dom_record(""), _dom_record("javascript:void(0)")])

    assert await OpinetBrowserCollector()._read_dom_stations(page, region=region, station_kind="station") == ()
    assert not [item for item in recwarn if issubclass(item.category, OpinetSchemaDriftWarning)]
