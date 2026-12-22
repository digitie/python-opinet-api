"""프로세스 간 지역 재개·저장 재전달과 호출 예산을 검증한다."""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from opinet.experimental import browser as module
from opinet.experimental._browser_checkpoint import BrowserCheckpoint
from opinet import OpinetCheckpointBusyError, OpinetIncompleteRegionsError
from opinet.exceptions import OpinetServerError
from test_experimental_browser import _FakeRegionPage, _FakeTabPage, _row, _scripted_search_collector, _wrapped_timeout, region


@pytest.mark.asyncio
async def test_resume_skips_completed_regions_and_replays_complete_without_browser(tmp_path, monkeypatch, region):
    first = replace(region, dong_value=None, dong_name=None)
    second = replace(first, sigungu_value="other")
    station = module.parse_browser_response({"list": [_row()]}, region=first,
                                          station_kind="station", query_level="sigungu")[0]
    path = tmp_path / "progress.sqlite3"
    collector, calls, _ = _scripted_search_collector(monkeypatch, [(station,), RuntimeError("process stopped")])
    collector.checkpoint_path = path
    monkeypatch.setattr(collector, "_discover_regions", AsyncMock(return_value=[first, second]))
    with pytest.raises(RuntimeError, match="stopped"):
        await collector.collect_page(_FakeTabPage())
    assert len(calls) == 2

    # 새 collector는 지역 탐색과 첫 성공 지역을 모두 건너뛴다. 정상 빈 결과도 완료로 보존한다.
    resumed, calls, _ = _scripted_search_collector(monkeypatch, [(), (), ()])
    resumed.checkpoint_path = path
    discovery = AsyncMock(side_effect=AssertionError("must not rediscover"))
    monkeypatch.setattr(resumed, "_discover_regions", discovery)
    snapshot = await resumed.collect_page(_FakeTabPage())
    assert len(calls) == 3 and snapshot.stations == (station,)
    discovery.assert_not_called()

    monkeypatch.setattr(module, "_load_playwright", lambda: pytest.fail("must not launch browser"))
    replay = await module.OpinetBrowserCollector(checkpoint_path=path, min_sido_count=1).collect_once()
    assert replay.collected_at == snapshot.collected_at
    assert replay.stations == snapshot.stations
    assert await resumed.pending_snapshot() == replay
    resumed.acknowledge_snapshot(replay)
    assert await resumed.pending_snapshot() is None


def test_checkpoint_single_writer_and_request_budget_survive_reopen(tmp_path):
    path = tmp_path / "progress.sqlite3"
    kwargs = dict(url="https://www.opinet.co.kr/searRgSelect.do", query_level="sigungu", max_age=timedelta(hours=12))
    checkpoint = BrowserCheckpoint(path, **kwargs)
    try:
        checkpoint.reserve_request(1)
        with pytest.raises(OpinetCheckpointBusyError, match="already in use"):
            BrowserCheckpoint(path, **kwargs)
    finally:
        checkpoint.close()
    checkpoint = BrowserCheckpoint(path, **kwargs)
    try:
        with pytest.raises(OpinetServerError, match="budget exhausted"):
            checkpoint.reserve_request(1)
    finally:
        checkpoint.close()


@pytest.mark.asyncio
async def test_pending_snapshot_reports_real_writer_contention_with_typed_error(tmp_path):
    path = tmp_path / "progress.sqlite3"
    collector = module.OpinetBrowserCollector(checkpoint_path=path, min_sido_count=1)
    owner = BrowserCheckpoint(path, url=collector.url, query_level=collector.query_level,
                              max_age=collector.checkpoint_max_age)
    try:
        with pytest.raises(OpinetCheckpointBusyError, match="already in use"):
            await collector.pending_snapshot()
    finally:
        owner.close()
    assert await collector.pending_snapshot() is None


@pytest.mark.parametrize("code", [5, 6, 261, 262, 10, 11, 26, None])
def test_checkpoint_only_sqlite_busy_and_locked_are_ownership_conflicts(tmp_path, monkeypatch, code):
    import sqlite3
    from opinet.experimental import _browser_checkpoint as checkpoint_module
    from unittest.mock import Mock

    error = sqlite3.OperationalError("disk unavailable")
    if code is not None:
        error.sqlite_errorcode = code
    lock = Mock()
    lock.execute.side_effect = error
    monkeypatch.setattr(checkpoint_module.sqlite3, "connect", Mock(return_value=lock))
    expected = OpinetCheckpointBusyError if code is not None and code & 0xFF in (5, 6) else sqlite3.OperationalError
    with pytest.raises(expected):
        BrowserCheckpoint(tmp_path / "progress.sqlite3", url="https://www.opinet.co.kr/searRgSelect.do",
                          query_level="sigungu", max_age=timedelta(hours=12))
    lock.close.assert_called_once()


@pytest.mark.asyncio
async def test_completed_checkpoint_corruption_fails_before_network(tmp_path, monkeypatch, region):
    import sqlite3
    path = tmp_path / "progress.sqlite3"
    collector, _, _ = _scripted_search_collector(monkeypatch, [(), ()])
    collector.checkpoint_path = path
    monkeypatch.setattr(collector, "_discover_regions", AsyncMock(return_value=[region]))
    await collector.collect_page(_FakeTabPage())
    with sqlite3.connect(path) as db:
        db.execute("UPDATE results SET payload='[]x'")
    with pytest.raises(OpinetServerError, match="checksum"):
        await collector.pending_snapshot()


def test_process_death_releases_lock_and_preserves_request_budget(tmp_path):
    import subprocess
    import sys
    path = tmp_path / "progress.sqlite3"
    script = """
import os,sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from opinet.experimental._browser_checkpoint import BrowserCheckpoint
checkpoint=BrowserCheckpoint(Path(sys.argv[1]),url='https://www.opinet.co.kr/searRgSelect.do',query_level='sigungu',max_age=timedelta(hours=12))
checkpoint.reserve_request(10)
os._exit(7)
"""
    assert subprocess.run([sys.executable, "-c", script, str(path)], timeout=15).returncode == 7
    checkpoint = BrowserCheckpoint(path, url="https://www.opinet.co.kr/searRgSelect.do",
                                   query_level="sigungu", max_age=timedelta(hours=12))
    try:
        assert checkpoint.meta["requests"] == 1
    finally:
        checkpoint.close()


@pytest.mark.asyncio
async def test_replay_preserves_retries_ignores_new_request_limit_and_read_does_not_start_cycle(tmp_path, monkeypatch, region):
    import json
    import sqlite3
    path = tmp_path / "progress.sqlite3"
    collector, _, _ = _scripted_search_collector(monkeypatch, [_wrapped_timeout(), (), ()])
    collector.checkpoint_path = path
    monkeypatch.setattr(collector, "_discover_regions", AsyncMock(return_value=[region]))
    snapshot = await collector.collect_page(_FakeTabPage())
    assert snapshot.region_retry_count == 1
    limited = module.OpinetBrowserCollector(checkpoint_path=path, min_sido_count=1,
        throttle=module.OpinetBrowserThrottle(max_search_requests=1))
    assert await limited.pending_snapshot() == snapshot
    limited.acknowledge_snapshot(snapshot)
    with sqlite3.connect(path) as db:
        before = db.execute("SELECT payload FROM metadata").fetchone()[0]
        assert json.loads(before)["acknowledged"]
    assert await limited.pending_snapshot() is None
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT payload FROM metadata").fetchone()[0] == before


def test_alias_cannot_bypass_single_writer_or_lose_budget(tmp_path):
    path = tmp_path / "progress.sqlite3"
    kwargs = dict(url="https://www.opinet.co.kr/searRgSelect.do", query_level="sigungu", max_age=timedelta(hours=12))
    checkpoint = BrowserCheckpoint(path, **kwargs)
    alias = tmp_path / "alias.sqlite3"
    alias.symlink_to(path)
    try:
        with pytest.raises(OpinetServerError, match="already in use"):
            BrowserCheckpoint(alias, **kwargs)
    finally:
        checkpoint.close()


def test_metadata_corruption_does_not_reset_budget_or_delete_results(tmp_path):
    import sqlite3
    path = tmp_path / "progress.sqlite3"
    kwargs = dict(url="https://www.opinet.co.kr/searRgSelect.do", query_level="sigungu", max_age=timedelta(hours=12))
    checkpoint = BrowserCheckpoint(path, **kwargs)
    checkpoint.save("test", ())
    checkpoint.reserve_request(5)
    checkpoint.close()
    with sqlite3.connect(path) as db:
        db.execute("UPDATE metadata SET payload=replace(payload, '\"version\": 1', '\"version\": 0')")
    with pytest.raises(OpinetServerError, match="metadata checksum"):
        BrowserCheckpoint(path, **kwargs)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM results").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_checkpoint_with_partial_sidos_is_neither_resumed_nor_replayed(tmp_path, monkeypatch, region):
    """예전 버전이 일부 시도만 저장한 진행분·완료분은 버리고 지역 목록부터 다시 읽는다."""
    path = tmp_path / "progress.sqlite3"
    old, _, _ = _scripted_search_collector(monkeypatch, [(), ()])
    old.checkpoint_path = path
    monkeypatch.setattr(old, "_discover_regions", AsyncMock(return_value=[region]))
    await old.collect_page(_FakeTabPage())
    assert await old.pending_snapshot() is not None

    other = replace(region, sido_value="26", sido_name="부산")
    collector, calls, _ = _scripted_search_collector(monkeypatch, [(), (), (), ()])
    collector.checkpoint_path, collector.min_sido_count = path, 2
    assert await collector.pending_snapshot() is None
    discovery = AsyncMock(return_value=[region, other])
    monkeypatch.setattr(collector, "_discover_regions", discovery)
    snapshot = await collector.collect_page(_FakeTabPage())
    discovery.assert_awaited_once()
    assert snapshot.regions == (region, other) and len(calls) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("level,expected", [("sido", 16), ("sigungu", 2)])
async def test_incomplete_regions_stop_before_requests_and_checkpoint(tmp_path, monkeypatch, level, expected):
    path = tmp_path / "progress.sqlite3"
    collector, calls, _ = _scripted_search_collector(monkeypatch, [])
    collector.checkpoint_path = path
    setattr(collector, f"min_{level}_count", expected)
    page = _FakeRegionPage()
    with pytest.raises(OpinetIncompleteRegionsError) as raised:
        await collector.collect_page(page)
    assert (raised.value.level, raised.value.found, raised.value.expected) == (level, 1, expected)
    assert calls == []
    checkpoint = BrowserCheckpoint(path, url=collector.url, query_level=collector.query_level,
                                   max_age=collector.checkpoint_max_age)
    try:
        assert checkpoint.regions() is None and checkpoint.meta["requests"] == 0
    finally:
        checkpoint.close()


@pytest.mark.asyncio
async def test_failure_before_the_region_list_does_not_age_the_next_collection(tmp_path, monkeypatch, region):
    """목록에서 실패한 시각을 이어받으면 11시간 뒤의 정상 수집이 도중에 12시간을 넘겨 버려진다."""
    path = tmp_path / "progress.sqlite3"
    collector, _, _ = _scripted_search_collector(monkeypatch, [])
    collector.checkpoint_path, collector.min_sigungu_count = path, 2
    with pytest.raises(OpinetIncompleteRegionsError):
        await collector.collect_page(_FakeRegionPage())
    kwargs = dict(url=collector.url, query_level=collector.query_level, max_age=collector.checkpoint_max_age)
    checkpoint = BrowserCheckpoint(path, **kwargs)
    checkpoint.meta["started_at"] = (datetime.now(timezone.utc) - timedelta(hours=11)).isoformat()
    with checkpoint.db:
        checkpoint._save_meta()
    checkpoint.close()

    checkpoint = BrowserCheckpoint(path, **kwargs)
    try:
        assert datetime.now(timezone.utc) - datetime.fromisoformat(checkpoint.meta["started_at"]) < timedelta(minutes=1)
        # 목록을 저장한 진행분은 시작 시각과 함께 이어받는다.
        checkpoint.save_regions([region])
        started = checkpoint.meta["started_at"]
    finally:
        checkpoint.close()
    checkpoint = BrowserCheckpoint(path, **kwargs)
    try:
        assert checkpoint.regions() == [region] and checkpoint.meta["started_at"] == started
    finally:
        checkpoint.close()


@pytest.mark.asyncio
async def test_missing_sigungus_are_logged_per_sido(tmp_path, monkeypatch, region, caplog):
    collector, calls, _ = _scripted_search_collector(monkeypatch, [])
    collector.min_sigungu_count = 4
    monkeypatch.setattr(collector, "_discover_regions", AsyncMock(return_value=[
        region, replace(region, sigungu_value="other"), replace(region, sido_value="26", sido_name="부산")]))
    with pytest.raises(OpinetIncompleteRegionsError, match="level=sigungu found=3 expected>=4"):
        await collector.collect_page(_FakeTabPage())
    line = next(r.getMessage() for r in caplog.records if "incomplete sigungu list" in r.getMessage())
    assert json.loads(line.partition(": ")[2]) == {region.sido_name: 2, "부산": 1} and calls == []
