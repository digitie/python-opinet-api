"""외부 통신 없이 실제 Chromium의 응답 대기 실패를 재현한다."""

import asyncio
import html
import json
from collections import Counter
from contextlib import AsyncExitStack
from urllib.parse import parse_qs

import pytest

from opinet.exceptions import OpinetIncompleteRegionsError, OpinetServerError
from opinet.experimental import browser as browser_module
from opinet.experimental.browser import BrowserRegion, OpinetBrowserCollector, OpinetBrowserThrottle, _OS_POP_FIELDS, _collection_resource_policy


@pytest.mark.asyncio
async def test_page_close_drains_an_inflight_visual_block(monkeypatch):
    api = pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    async with api.async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        release = asyncio.Event()
        entered = asyncio.Event()
        try:
            page = await browser.new_page()
            session = await page.context.new_cdp_session(page)
            send = session.send
            async def delayed_send(method, params=None):
                if method == "Fetch.failRequest":
                    entered.set()
                    await release.wait()
                return await send(method, params)
            monkeypatch.setattr(session, "send", delayed_send)
            async def existing_session(_page):
                return session
            monkeypatch.setattr(page.context, "new_cdp_session", existing_session)
            async with _collection_resource_policy(page):
                await page.set_content('<img src="http://127.0.0.1/unused.png">', wait_until="domcontentloaded")
                await asyncio.wait_for(entered.wait(), 3)
                await page.close()
                release.set()
            assert page.is_closed()
        finally:
            release.set()
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("block_visual", [False, True])
async def test_visual_blocking_preserves_http_cache_across_form_posts(block_visual):
    api = pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    requests = Counter()
    bodies = {
        "/": ("text/html", b'<script src="/app.js"></script><link rel="stylesheet" href="/app.css">'
              b'<form method="POST" action="/"><button>next</button></form><img src="/image.png">'),
        "/app.js": ("application/javascript", b'window.scriptLoaded=true;fetch("/data").then(r=>r.json()).then(v=>window.price=v.price)'),
        "/app.css": ("text/css", b'body { color: rgb(1, 2, 3); }'),
        "/data": ("application/json", b'{"price":1800}'),
        "/image.png": ("image/png", b""),
    }

    async def respond(reader, writer):
        try:
            header = (await reader.readuntil(b"\r\n\r\n")).decode("latin1")
            path = header.split(" ")[1]
            length = next((int(line.split(":", 1)[1]) for line in header.split("\r\n")
                           if line.lower().startswith("content-length:")), 0)
            if length:
                await reader.readexactly(length)
            requests[path] += 1
            content_type, body = bodies.get(path, ("text/plain", b""))
            cache = "public, max-age=3600, immutable" if path in ("/app.js", "/app.css") else "no-store"
            writer.write((f"HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\nCache-Control: {cache}\r\n"
                          f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(respond, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with api.async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            try:
                page = await browser.new_page()
                failed_images = []
                page.on("requestfailed", lambda request: failed_images.append(request.resource_type))
                async with AsyncExitStack() as policies:
                    if block_visual:
                        await policies.enter_async_context(_collection_resource_policy(page))
                    for navigation in range(3):
                        if navigation == 0:
                            await page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                        else:
                            async with page.expect_navigation(wait_until="load"):
                                await page.locator("button").click()
                        await page.wait_for_function("window.price === 1800")
                        assert await page.evaluate("window.scriptLoaded") is True
                        assert await page.evaluate("getComputedStyle(document.body).color") == "rgb(1, 2, 3)"
                assert requests["/"] == requests["/data"] == 3
                assert requests["/app.js"] == requests["/app.css"] == 1
                assert requests["/image.png"] == (0 if block_visual else 3)
                assert failed_images.count("image") == (3 if block_visual else 0)
                # 정책 종료 뒤에도 페이지를 재사용할 수 있고 차단도 해제된다.
                await page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                assert requests["/image.png"] == (1 if block_visual else 4)
            finally:
                await browser.close()


@pytest.mark.asyncio
async def test_tab_get_response_mismatch_reports_phase_without_retry():
    api = pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    requests = []
    async with api.async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            page = await browser.new_page()

            async def respond(route):
                requests.append(route.request.method)
                await route.fulfill(content_type="text/html", body=(
                    '<button id="LPG_BTN" onclick="fetch(\'/searRgSelect.do?certkey=secret\')">LPG</button>'
                ))

            await page.route("**/*", respond)
            await page.goto("https://www.opinet.co.kr/searRgSelect.do")
            collector = OpinetBrowserCollector(
                timeout_ms=500,
                throttle=OpinetBrowserThrottle(action_min_seconds=0, action_max_seconds=0),
            )
            with pytest.raises(OpinetServerError) as raised:
                await collector._activate_tab(page, station_kind="lpg", selector="#LPG_BTN")
            message = str(raised.value)
            assert "phase=tab:lpg" in message
            assert "cause=TimeoutError" in message
            assert "response:GET:searRgSelect.do:200" in message
            assert "secret" not in message
            assert requests == ["GET", "GET"]
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("block_visual", [False, True])
@pytest.mark.parametrize("mode", ["server", "dynamic", "mixed", "empty", "wrong-region", "wrong-tab", "empty-wrong-region", "empty-wrong-tab"])
async def test_html_results_wait_for_data_instead_of_unrelated_image(mode, block_visual):
    api = pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    region = BrowserRegion(sido_value="11", sido_name="서울", sigungu_value="110", sigungu_name="테스트구")
    row = {"UNI_ID": "A0000001", "OS_NM": "테스트", "B027_P": "1800", "GIS_X_COOR": "321217", "GIS_Y_COOR": "525868"}
    href = "javascript:fn_osPop(" + ",".join("'" + row.get(name, "") + "'" for name in _OS_POP_FIELDS) + ");"
    link = '<tr><td><a href="' + html.escape(href, quote=True) + '">테스트</a></td></tr>'

    def document(*, result=False):
        wrong_region = result and mode.endswith("wrong-region")
        controls = ('<select id="SIDO_NM0"><option value="11">서울</option></select>'
                    '<select id="SIGUNGU_NM0"><option value="' + ("999" if wrong_region else "110") + '">구</option></select>'
                    '<select id="DONG_NM"><option value="">전체</option></select>'
                    '<button id="OS_BTN" class="' + ("" if result and mode.endswith("wrong-tab") else "on") + '">주유소</button>')
        body = link if result and mode != "dynamic" and not mode.startswith("empty") else ""
        extra_link = link.replace("A0000001", "A0000002")
        dynamic = ('<script>window.addEventListener("load", () => { document.querySelector("tbody").innerHTML += '
                   + json.dumps(extra_link if mode == "mixed" else link) + '; });</script>') if result and mode in ("dynamic", "mixed") else ""
        return (controls + '<form method="post" action="/searRgSelect.do"><a href="#" '
                'onclick="this.closest(\'form\').submit(); return false;">조회</a></form>'
                '<table class="tbl_type10"><tbody>' + body + '</tbody></table>' + dynamic
                + ('<img src="/slow-image.png">' if result else ""))

    release_image = asyncio.Event()
    image_requested = asyncio.Event()
    async with api.async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            context = await browser.new_context()
            page = await context.new_page()

            async def respond(route):
                if route.request.url.endswith("/slow-image.png"):
                    image_requested.set()
                    if block_visual:
                        # 모의 문서 응답과의 대기 계약. 실제 CDP 차단·캐시는 별도 HTTP 테스트로 확인한다.
                        await route.abort("blockedbyclient")
                        return
                    await release_image.wait()
                    await route.fulfill(content_type="image/png", body=b"")
                else:
                    await route.fulfill(content_type="text/html; charset=utf-8", body=document(result=route.request.method == "POST"))

            await page.route("**/*", respond)
            await page.goto("https://www.opinet.co.kr/searRgSelect.do")
            collector = OpinetBrowserCollector(timeout_ms=1500)
            task = asyncio.create_task(collector._search_region(page, region, station_kind="station"))
            try:
                await asyncio.wait_for(image_requested.wait(), 3)
            except TimeoutError:
                if task.done():
                    task.result()
                raise
            if not block_visual:
                await asyncio.sleep(0.1)
                assert not task.done()
                release_image.set()
            if "wrong" in mode:
                with pytest.raises(Exception, match="Timeout"):
                    await task
            else:
                stations = await asyncio.wait_for(task, 2)
                expected = 0 if mode == "empty" else (2 if mode == "mixed" else 1)
                assert len(stations) == expected
                assert await page.evaluate("document.readyState") == "complete"
                assert release_image.is_set() is not block_visual
        finally:
            release_image.set()
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["late", "replace", "clear-late", "empty", "empty-noop"])
async def test_region_selection_waits_for_actual_child_options(mode):
    api = pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    empty = mode.startswith("empty")
    parent = "SIDO_NM0"
    child = "SIGUNGU_NM0"
    endpoint = "sigunguGisSelect.do"
    options = '<option value="">전체</option>' if empty else '<option value="220">220</option>'
    apply_options = "" if mode == "empty-noop" else (
        "document.getElementById(child).outerHTML = '<select id=\"' + child + '\">' + options + '</select>';"
        if mode == "replace" else "document.getElementById(child).innerHTML = options;"
    )
    clear = "document.getElementById(child).innerHTML = '<option value=\"\">전체</option>';" if mode in ("clear-late", "empty-noop") else ""
    source = ('<meta charset="utf-8"><select id="' + parent + '"><option value="11">이전</option>'
              '<option value="22">다음</option></select><select id="' + child + '">'
              '<option value="110">이전 지역</option></select><script>'
              'const child = ' + json.dumps(child) + '; const options = ' + json.dumps(options) + ';'
              'document.getElementById(' + json.dumps(parent) + ').onchange = () => { ' + clear
              + 'fetch("/common/' + endpoint + '", {method:"POST"}).then(r=>r.json()).then(()=>setTimeout(()=>{'
              + apply_options + '}, 200)); }; </script>')
    async with api.async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            page = await browser.new_page()
            async def respond(route):
                if route.request.method == "POST":
                    await route.fulfill(content_type="application/json", body=json.dumps({"result": [] if empty else [{"SIGUNGU_NM": "220"}]}))
                else:
                    await route.fulfill(content_type="text/html; charset=utf-8", body=source)
            await page.route("**/*", respond)
            await page.goto("https://www.opinet.co.kr/searRgSelect.do")
            collector = OpinetBrowserCollector(timeout_ms=700, query_level="dong")
            await collector._select_value(page, "#" + parent, "22")
            assert await collector._read_options(page, "#" + child) == (() if empty else (("220", "220"),))
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,filtered,same_region", [("station", False, False), ("lpg", False, False),
                                                      ("station", True, False), ("station", False, True)])
async def test_sigungu_auto_query_is_reused_only_for_the_same_unfiltered_request(kind, filtered, same_region):
    api = pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    region = BrowserRegion(sido_value="11", sido_name="서울", sigungu_value="110", sigungu_name="구")
    row = {"UNI_ID": "A0000001", "OS_NM": "테스트", "B027_P": "1800", "GIS_X_COOR": "321217", "GIS_Y_COOR": "525868"}
    href = "javascript:fn_osPop(" + ",".join("'" + row.get(name, "") + "'" for name in _OS_POP_FIELDS) + ");"
    posts = []
    def document(fields):
        hidden = {"SIDO_NM": "11", "SIGUNGU_NM": fields.get("SIGUNGU_NM0", "0"), "SEARCH_MOD": "addr",
                  "BTN_DIV": "lpg_btn" if kind == "lpg" else "os_btn", "LPG_YN": "Y" if kind == "lpg" else ""}
        return ('<meta charset="utf-8"><form method="POST" action="/searRgSelect.do">'
                + ''.join('<input type="hidden" id="' + key + '" name="' + key + '" value="' + value + '">' for key, value in hidden.items())
                + '<input id="OS_NM" name="OS_NM" value="' + fields.get("OS_NM", "") + '">'
                + '<input id="OS_ADDR" name="OS_ADDR" value="">'
                + '<select id="SIDO_NM0" name="SIDO_NM0"><option value="11">서울</option></select>'
                + '<select id="SIGUNGU_NM0" name="SIGUNGU_NM0" onchange="document.getElementById(\'SIGUNGU_NM\').value=this.value;this.form.submit()">'
                + '<option value="' + fields.get("SIGUNGU_NM0", "0") + '">현재</option><option value="110">구</option></select>'
                + '<select id="DONG_NM" name="DONG_NM"><option value="">전체</option></select>'
                + '<ul><li class="sel"><a id="' + ("LPG_BTN" if kind == "lpg" else "OS_BTN") + '">탭</a></li></ul>'
                + '<a href="#" onclick="document.getElementById(\'OS_NM\').value=\'\';document.getElementById(\'OS_ADDR\').value=\'\';this.closest(\'form\').submit();return false;">조회</a>'
                + '<table class="tbl_type10"><tbody><tr><td><a href="' + html.escape(href, quote=True) + '">가격</a></td></tr></tbody></table></form>')
    async with api.async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            page = await browser.new_page()
            async def respond(route):
                fields = {"SIGUNGU_NM0": "110" if same_region else "0", "OS_NM": "필터" if filtered else ""}
                if route.request.method == "POST":
                    parsed = parse_qs(route.request.post_data or "", keep_blank_values=True)
                    posts.append(parsed)
                    fields = {key: values[0] for key, values in parsed.items()}
                await route.fulfill(content_type="text/html; charset=utf-8", body=document(fields))
            await page.route("**/*", respond)
            await page.goto("https://www.opinet.co.kr/searRgSelect.do")
            stations = await OpinetBrowserCollector(timeout_ms=1500)._search_region(page, region, station_kind=kind)
            assert [station.station_id for station in stations] == ["A0000001"]
            assert len(posts) == (2 if filtered and not same_region else 1)
            assert posts[-1]["OS_NM"] == [""]
            assert posts[-1]["SIGUNGU_NM0"] == ["110"]
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_resource_policy_drains_visual_command_before_disabling_fetch(monkeypatch):
    """실제 CDP에서 body 종료와 늦은 차단 명령이 겹쳐도 Fetch를 먼저 끄지 않는다."""
    api = pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    async with api.async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        entered = asyncio.Event()
        release = asyncio.Event()
        try:
            page = await browser.new_page()
            new_session = page.context.new_cdp_session
            session = await new_session(page)
            original_send = session.send
            commands = []
            blocked = []
            page.on("requestfailed", lambda request: blocked.append(request.failure))

            async def delayed_send(method, params=None):
                if method == "Fetch.failRequest":
                    entered.set()
                    await release.wait()
                result = await original_send(method, params)
                commands.append(method)
                return result

            monkeypatch.setattr(session, "send", delayed_send)

            async def existing_session(_page):
                return session

            monkeypatch.setattr(page.context, "new_cdp_session", existing_session)
            async with _collection_resource_policy(page):
                await page.set_content(
                    '<img src="http://127.0.0.1:1/unused.png">',
                    wait_until="domcontentloaded",
                )
                await asyncio.wait_for(entered.wait(), 3)
                # 정책 종료와 겹치는 실제 protocol roundtrip만 지연한다.
                asyncio.get_running_loop().call_later(0.05, release.set)
            assert commands.index("Fetch.failRequest") < commands.index("Fetch.disable")
            await page.wait_for_timeout(20)
            assert any(reason and "ERR_BLOCKED_BY_CLIENT" in reason for reason in blocked)
            assert not page.is_closed()
            # 정리 후 같은 페이지에서 새 CDP session을 붙였다 떼어도 정상이다.
            next_session = await new_session(page)
            await next_session.send("Fetch.enable", {"patterns": []})
            await next_session.send("Fetch.disable")
            await next_session.detach()
        finally:
            release.set()
            await browser.close()


@pytest.mark.asyncio
async def test_resource_policy_real_session_detach_stops_before_region_crawl(monkeypatch):
    """분리된 CDP session은 정책 자체가 깨진 것이다. 원인 chain과 함께 첫 안전 경계에서 실패한다."""
    api = pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    async with api.async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        entered = asyncio.Event()
        release = asyncio.Event()
        caught = []
        discovered = []
        try:
            page = await browser.new_page()
            session = await page.context.new_cdp_session(page)
            send = session.send

            async def delayed_send(method, params=None):
                if method == "Fetch.failRequest":
                    entered.set()
                    await release.wait()
                try:
                    return await send(method, params)
                except Exception as error:
                    if method == "Fetch.failRequest":
                        caught.append(error)
                    raise

            monkeypatch.setattr(session, "send", delayed_send)

            async def existing_session(_page):
                return session

            monkeypatch.setattr(page.context, "new_cdp_session", existing_session)
            collector = OpinetBrowserCollector()

            async def forbidden_discovery(_page):
                discovered.append(True)
                raise AssertionError("policy 실패 뒤 지역 crawl을 시작하면 안 된다")

            monkeypatch.setattr(collector, "_discover_regions", forbidden_discovery)
            with pytest.raises(OpinetServerError, match="command=Fetch.failRequest cause=") as raised:
                async with _collection_resource_policy(page) as check:
                    await page.set_content(
                        '<img src="http://127.0.0.1:1/unused.png">',
                        wait_until="domcontentloaded",
                    )
                    await asyncio.wait_for(entered.wait(), 3)
                    await session.detach()
                    release.set()
                    await collector._collect_page(page, None, resource_check=check)
            assert caught and raised.value.__cause__ is caught[0]
            assert "Invalid InterceptionId" not in str(caught[0])
            assert discovered == []
            assert not page.is_closed()
        finally:
            release.set()
            await browser.close()


@pytest.mark.asyncio
async def test_resource_policy_logs_ignored_stale_interceptions_on_normal_exit(monkeypatch, caplog):
    """정상 종료 경로에서는 무시한 무효 차단 횟수를 진단 로그로 남기고 실패하지 않는다."""
    api = pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    async with api.async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        entered = asyncio.Event()
        release = asyncio.Event()
        caught = []
        try:
            page = await browser.new_page()
            session = await page.context.new_cdp_session(page)
            send = session.send

            async def delayed_send(method, params=None):
                if method == "Fetch.failRequest":
                    entered.set()
                    await release.wait()
                try:
                    return await send(method, params)
                except Exception as error:
                    if method == "Fetch.failRequest":
                        caught.append(error)
                    raise

            monkeypatch.setattr(session, "send", delayed_send)

            async def existing_session(_page):
                return session

            monkeypatch.setattr(page.context, "new_cdp_session", existing_session)
            caplog.set_level("INFO", logger="opinet.experimental.browser")
            async with _collection_resource_policy(page):
                await page.set_content(
                    '<img src="http://127.0.0.1:1/unused-2.png">',
                    wait_until="domcontentloaded",
                )
                await asyncio.wait_for(entered.wait(), 3)
                await page.goto("about:blank")
                release.set()
            assert caught and "Invalid InterceptionId" in str(caught[0])
            assert "ignored stale interceptions=1" in caplog.text
            assert not page.is_closed()
        finally:
            release.set()
            await browser.close()


@pytest.mark.asyncio
async def test_resource_policy_navigation_invalidated_block_continues_crawl(monkeypatch):
    """문서 이동이 먼저 폐기한 시각 요청의 Invalid InterceptionId는 수집을 멈추지 않는다.

    운영(2026-11-11~23) 유가 수집 실패의 대부분이 LPG 탭 전환·지역 검색 이동과 겹친 이 경합이었다.
    요청은 Request 단계에서 멈춘 채 버려져 네트워크로 나가지 않았으므로 차단 목적은 달성됐다.
    """
    api = pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    async with api.async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        entered = asyncio.Event()
        release = asyncio.Event()
        caught = []
        discovered = []
        try:
            page = await browser.new_page()
            session = await page.context.new_cdp_session(page)
            send = session.send

            async def delayed_send(method, params=None):
                if method == "Fetch.failRequest":
                    entered.set()
                    await release.wait()
                try:
                    return await send(method, params)
                except Exception as error:
                    if method == "Fetch.failRequest":
                        caught.append(error)
                    raise

            monkeypatch.setattr(session, "send", delayed_send)

            async def existing_session(_page):
                return session

            monkeypatch.setattr(page.context, "new_cdp_session", existing_session)
            collector = OpinetBrowserCollector()

            class Reached(Exception):
                pass

            async def discovery_reached(_page):
                discovered.append(True)
                raise Reached

            monkeypatch.setattr(collector, "_discover_regions", discovery_reached)
            with pytest.raises(Reached):
                async with _collection_resource_policy(page) as check:
                    await page.set_content(
                        '<img src="http://127.0.0.1:1/unused.png">',
                        wait_until="domcontentloaded",
                    )
                    await asyncio.wait_for(entered.wait(), 3)
                    await page.goto("about:blank")
                    release.set()
                    await collector._collect_page(page, None, resource_check=check)
            assert caught and "Invalid InterceptionId" in str(caught[0])
            assert discovered == [True]
            assert not page.is_closed()
        finally:
            release.set()
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["late", "stuck", "repeated"])
async def test_sido_list_waits_for_every_option_or_fails(mode, caplog):
    """문서는 다 왔는데 시도가 9개뿐이면 나머지를 기다리고, 끝내 안 오면 일부로 진행하지 않는다."""
    api = pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    script = ("<script>window.addEventListener('load', () => setTimeout(() => { for (let i = 10; i <= 16; i++) "
              "document.getElementById('SIDO_NM0').add(new Option('시도' + i, String(i))); }, 300));</script>")
    source = ('<meta charset="utf-8"><select id="SIDO_NM0"><option value="">시/도</option>'
              + "".join(f'<option value="{i:02d}">시도{i}</option>' for i in range(1, 10))
              + ('<option value="09">시도9</option>' * 7 if mode == "repeated" else "")
              + "</select>" + (script if mode == "late" else ""))
    async with api.async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            page = await browser.new_page()

            async def respond(route):
                await route.fulfill(content_type="text/html; charset=utf-8", body=source)

            await page.route("**/*", respond)
            collector = OpinetBrowserCollector(timeout_ms=5000 if mode == "late" else 1000)
            await collector._open_search_page(page)
            if mode == "late":
                assert len(await collector._read_sidos(page)) == 16
            else:
                with pytest.raises(OpinetIncompleteRegionsError, match="level=sido found=9 expected>=16"):
                    await collector._read_sidos(page)
                lines = [r.getMessage() for r in caplog.records if "incomplete sido list" in r.getMessage()]
                assert [line.partition(": ")[0].rpartition(" ")[2] for line in lines] == ["(page)", "(server)"]
                shown, served = (json.loads(line.partition(": ")[2]) for line in lines)
                names = [f"시도{i}" for i in range(1, 10)] + ["시도9"] * (7 if mode == "repeated" else 0)
                assert (shown["count"], shown["names"]) == (served["count"], served["names"]) == (len(names), names)
                assert shown["distinct"] == served["distinct"] == 9
                assert shown["ready"] == "complete" and shown["sigungu_options"] is None
                assert served["select_closed"] is True and served["document_closed"] is False
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_sido_list_is_read_after_the_document_is_complete():
    """옵션이 16개여도 문서가 아직 오는 중이면 기다린다. 화면은 load 때 목록을 고칠 수 있다."""
    api = pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    source = ('<meta charset="utf-8"><select id="SIDO_NM0">'
              + "".join(f'<option value="{i:02d}">시도{i}</option>' for i in range(1, 17)) + "</select><img src='/slow.png'>"
              + "<script>addEventListener('load', () => document.getElementById('SIDO_NM0').add(new Option('시도17', '17')));</script>")
    async with api.async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            page = await browser.new_page()

            async def respond(route):
                if route.request.url.endswith("/slow.png"):
                    await asyncio.sleep(1)
                    await route.fulfill(status=404)
                else:
                    await route.fulfill(content_type="text/html; charset=utf-8", body=source)

            await page.route("**/*", respond)
            await page.goto("https://www.opinet.co.kr/searRgSelect.do", wait_until="domcontentloaded")
            assert len(await OpinetBrowserCollector(timeout_ms=5000)._read_sidos(page)) == 17
        finally:
            await browser.close()


@pytest.mark.asyncio
async def test_visual_resources_are_never_requested(monkeypatch):
    """그림과 웹 글꼴은 요청하지도, 하나씩 막지도 않는다. 읽는 값(`alt`)과 나머지 자원은 그대로다."""
    pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    requested = []
    document = ('<meta charset="utf-8"><style>@font-face{font-family:t;src:url(/f.woff2)} body{font-family:t;'
                'background:url(/b.png)}</style><script src="/a.js"></script>시험'
                + "".join(f'<img src="/i{index}.png" alt="상표{index}">' for index in range(30))).encode()

    async def respond(reader, writer):
        try:
            while request := await reader.readuntil(b"\r\n\r\n"):
                path = request.split()[1].decode()
                requested.append(path)
                body, kind = ((document, "text/html") if path == "/searRgSelect.do" else (b"window.ran = 1", "text/javascript"))
                writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    commands = []
    policy = browser_module._collection_resource_policy

    def observed_policy(page):
        create = page.context.new_cdp_session

        async def new_session(target):
            session = await create(target)
            send = session.send

            async def recorded(method, params=None):
                commands.append(method)
                return await send(method, params)

            session.send = recorded
            return session

        monkeypatch.setattr(page.context, "new_cdp_session", new_session)
        return policy(page)

    monkeypatch.setattr(browser_module, "_collection_resource_policy", observed_policy)
    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    origin = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    collector = OpinetBrowserCollector(throttle=browser_module.OpinetBrowserThrottle(action_min_seconds=0, action_max_seconds=0))
    collector.url = f"{origin}/searRgSelect.do"
    monkeypatch.setattr(browser_module, "_is_allowed_opinet_url", lambda value: value.startswith(origin))
    try:
        async with collector._browser_page() as (page, check):
            await page.wait_for_load_state("load")
            await page.evaluate("document.fonts.ready.then(() => 1)")
            await check()
            assert await page.evaluate("[window.ran, document.images.length, document.images[29].alt]") == [1, 30, "상표29"]
    finally:
        server.close()
    assert sorted(requested) == ["/a.js", "/searRgSelect.do"]
    assert "Fetch.failRequest" not in commands


@pytest.mark.asyncio
async def test_launch_options_keep_the_pointer_defaults():
    """그림을 끄는 옵션이 Playwright의 기본 마우스 값을 덮지 않는다."""
    api = pytest.importorskip("playwright.async_api", reason="browser extra가 필요한 검증")
    query = "['(hover:hover)', '(any-hover:hover)', '(pointer:fine)', '(any-pointer:fine)'].map(q => matchMedia(q).matches)"
    seen = []
    async with api.async_playwright() as playwright:
        for args in ([], list(browser_module._VISUAL_RESOURCE_ARGS)):
            browser = await playwright.chromium.launch(args=args)
            try:
                seen.append(await (await browser.new_page()).evaluate(query))
            finally:
                await browser.close()
    assert seen[0] == seen[1]
