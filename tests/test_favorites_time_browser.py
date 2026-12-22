"""No live browser profile or remote requests in these checks."""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import playwright.async_api
import pytest
from playwright.async_api import async_playwright

from douyin_wiki.adapters.favorites import DouyinFavoritesAdapter
from douyin_wiki.adapters.favorites_time_browser import PATH, TimeBrowserReader, open_time_reader
from douyin_wiki.favorites_time import MINUTE, ReadError
from scripts import verify_favorites_time as probe
from tests.test_favorites_time import ZONE, Reader, T


async def test_probe_opt_in_precedes_config_or_disk(monkeypatch, tmp_path):
    monkeypatch.delenv("DOUYIN_WIKI_RUN_LIVE", raising=False)
    monkeypatch.setattr(probe, "load_config", lambda: pytest.fail("touched real config"))
    with pytest.raises(ValueError, match="显式"):
        await probe.verify(tmp_path / "missing", tmp_path)
    assert not list(tmp_path.iterdir())


async def test_borrowed_profile_blocks_prefetch_and_is_removed_on_error(
    service, monkeypatch, tmp_path
):
    profile = tmp_path / "private/profile"
    monkeypatch.setenv("DOUYIN_WIKI_BROWSER_PROFILE", str(profile))
    source = profile / "Default/Preferences"
    source.parent.mkdir(parents=True)
    source.write_text("original")
    (profile / "History").write_text("ignored")
    page = SimpleNamespace(
        url="https://www.douyin.com/user/self",
        main_frame=object(),
        is_closed=lambda: False,
        goto=AsyncMock(),
        wait_for_timeout=AsyncMock(),
        on=Mock(),
    )
    context = SimpleNamespace(
        new_page=AsyncMock(return_value=page), route=AsyncMock(), close=AsyncMock()
    )
    launch = AsyncMock(return_value=context)

    @asynccontextmanager
    async def local_browser():
        yield SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))

    monkeypatch.setattr(playwright.async_api, "async_playwright", local_browser)
    monkeypatch.setattr(DouyinFavoritesAdapter, "_assert_account", AsyncMock())
    monkeypatch.setattr(
        DouyinFavoritesAdapter,
        "_read_initial_account",
        AsyncMock(return_value={"account_id": "fake"}),
    )
    with pytest.raises(ReadError, match="simulated"):
        async with open_time_reader(service.config, "temporary") as reader:
            assert page.goto.await_args.kwargs["wait_until"] == "load"
            page.wait_for_timeout.assert_awaited_once()
            options = launch.await_args.kwargs
            assert options["service_workers"] == "block" and not options["accept_downloads"]
            copy = Path(options["user_data_dir"])
            assert copy != profile and not (copy / "History").exists()
            assert (copy / "Default/Preferences").read_text() == "original"
            (copy / "Default/Preferences").write_text("discard")
            intercept = context.route.await_args.args[1]
            request = SimpleNamespace(
                url="https://www.douyin.com" + PATH,
                method="POST",
                frame=page.main_frame,
                redirected_from=None,
                post_data=f"cursor={T}&count=1",
                resource_type="xhr",
            )
            route = SimpleNamespace(request=request, abort=AsyncMock(), continue_=AsyncMock())
            await intercept(route)
            reader.expected = T, 1
            request.resource_type = "media"
            await intercept(route)
            request.resource_type = "xhr"
            request.post_data = f"cursor={T}&count=10"
            await intercept(route)
            route.continue_.assert_not_awaited()
            request.post_data = f"cursor={T}&count=1"
            await intercept(route)
            await intercept(route)
            assert route.abort.await_count == 4
            route.continue_.assert_awaited_once()
            raise ReadError("simulated")
    assert reader.closed and not copy.exists()
    context.close.assert_awaited_once()
    assert source.read_text() == "original"


async def test_mixed_list_report_is_redacted_and_one_at_a_time():
    reader = Reader(T + MINUTE, T, T - MINUTE, T - 20 * MINUTE)
    reader.notes.add(T)
    reader.account = "private-account"
    sample = probe.Samples(
        account=reader.account,
        timezone=ZONE,
        midnight="2026-12-22",
        samples=[
            probe.Click(
                work_id=str(t),
                clicked_us=t - 25,
                uncertainty_us=1000,
                grouped=t > T,
                retained=True,
            )
            for t in [T - MINUTE, T + MINUTE]
        ],
    )
    report = await probe.observe(reader, sample, now=lambda: T + 15 * MINUTE)
    assert report["mixed"] and report["delta_us_by_position"] == [25, 25]
    assert reader.account not in json.dumps(report) and str(T - MINUTE) not in json.dumps(report)
    assert [n for _, n, _ in reader.requests] == [0, 1, 1, 1]
    reader.times.remove(T - MINUTE)
    second = await probe.observe(reader, sample, now=lambda: T + 120 * MINUTE)
    assert second["missing"] == 1 and second["delta_us_by_position"] == [None, 25]
    sample.samples[0].clicked_us = T - 1
    with pytest.raises(ValueError, match="跨日"):
        await probe.observe(reader, sample)


@pytest.mark.parametrize("case", ["ok", "duplicate", "wrong_cursor", "redirect", "cache"])
async def test_native_request_binding_with_synthetic_page(case):
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        context = await browser.new_context(service_workers="block")
        count = []

        async def route(r):
            if r.request.url.endswith("/user/self"):
                await r.fulfill(content_type="text/html", body="<html><body>offline</body></html>")
            elif r.request.url.endswith(PATH):
                count.append(r.request.post_data)
                if case == "redirect":
                    await r.fulfill(status=307, headers={"Location": "/other"})
                else:
                    await r.fulfill(
                        content_type="application/json", body='{"aweme_id":7672717300746907078}'
                    )
            else:
                await r.fulfill(status=200, body="{}")

        await context.route("**/*", route)
        try:
            page = await context.new_page()
            await page.goto("https://www.douyin.com/user/self")
            await page.evaluate(
                """caseName => {
              async function fetchUserCollection({maxCursor,count}) {
                const path = '/aweme/v1/web/aweme/listcollection/';
                const cursor = caseName === "wrong_cursor" ? '3' : maxCursor;
                const request = () => fetch(path, {
                  method:"POST",body:new URLSearchParams({cursor, count})
                }).then(r => r.json());
                if (caseName === "cache") return {};
                if (caseName === "duplicate") await request();
                return request();
              }
              window.webpackChunkdouyin_web=[];
              const req = () => ({fetchUserCollection});
              req.m = {1:fetchUserCollection};
              window.webpackChunkdouyin_web.push = () => req;
            }""",
                case,
            )
            adapter = SimpleNamespace(_assert_account=AsyncMock())
            client = TimeBrowserReader(page, adapter, "offline", "1")
            if case == "ok":
                reply = await client.read(T, 1, "this-page")
                assert count == [f"cursor={T}&count=1"]
                assert reply.body == {"aweme_id": 7672717300746907078}
                assert adapter._assert_account.await_count == 2
                with pytest.raises(ReadError):
                    await client.read(T, 1, "this-page")
                with pytest.raises(ReadError):
                    await client.read(T, 0, "invalid")
            else:
                with pytest.raises(ReadError):
                    await client.read(T, 1, "this-page")
        finally:
            await browser.close()
