"""The creator page keeps confirm disabled until a selection save finishes."""

import asyncio
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.async_api import async_playwright, expect


@pytest.fixture
async def creator_ui():
    root = Path(__file__).parents[1] / "src/douyin_wiki/webapp"
    template = (root / "templates/app.html").read_text()
    begin = template.index('<section id="imports-creators-view"')
    end = template.index('<section id="imports-collections-view"', begin)
    html = '<meta charset="utf-8"><div id="toast"></div>' + template[begin:end]
    for name in ("shared.js", "imports-creators.js"):
        html += "<script>" + (root / "static" / name).read_text() + "</script>"
    html += (
        "<script>dispatchEvent(new CustomEvent('douku:route',"
        "{detail:{path:location.pathname}}));</script>"
    )
    items = [
        {
            "ordinal": 1,
            "is_new": True,
            "work": {
                "work_id": "w1",
                "title": "作品一",
                "decision": "selected",
                "source_kind": "video",
                "entry_id": None,
            },
        },
        {
            "ordinal": 2,
            "is_new": False,
            "work": {
                "work_id": "w2",
                "title": "作品二",
                "decision": "selected",
                "source_kind": "video",
                "entry_id": None,
            },
        },
    ]
    calls = []
    gate = {"hold": None}

    def payload():
        selected = sum(
            item["work"]["decision"] == "selected" and not item["work"]["entry_id"]
            for item in items
        )
        return {
            "job_id": "parent",
            "status": "needs_selection",
            "partial": False,
            "page": 1,
            "summary": {
                "selected": selected,
                "total": len(items),
                "not_imported": len(items),
                "imported": 0,
            },
            "items": items,
        }

    async def handler(route):
        request = route.request
        url = urlsplit(request.url)
        body = request.post_data_json if request.method == "POST" else None
        calls.append({"method": request.method, "path": url.path, "body": body})
        if url.path == "/imports/creators":
            await route.fulfill(body=html, content_type="text/html")
            return
        if url.path == "/api/system/health":
            await route.fulfill(json={"worker": {"running": True}})
            return
        if url.path == "/api/creators":
            await route.fulfill(json={"items": []})
            return
        if url.path == "/api/creator-imports/parent/selection":
            hold = gate["hold"]
            if hold is not None:
                hold["started"].set()
                await hold["release"].wait()
            decision = body["decision"]
            work_ids = body.get("work_ids")
            for item in items:
                if work_ids is None or item["work"]["work_id"] in work_ids:
                    item["work"]["decision"] = decision
            await route.fulfill(json={"job_id": "parent", "changed": 1})
            return
        if url.path == "/api/creator-imports/parent":
            await route.fulfill(json=payload())
            return
        await route.abort()

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        context = await browser.new_context()
        await context.route("**/*", lambda route: route.abort())
        await context.route("http://fixture.test/**", handler)
        page = await context.new_page()
        page.set_default_timeout(3000)
        yield page, calls, gate
        await browser.close()


async def test_confirm_stays_disabled_until_creator_selection_returns(creator_ui):
    page, calls, gate = creator_ui
    await page.goto("http://fixture.test/imports/creators?job=parent")
    confirm = page.locator("#creator-confirm")
    select_all = page.locator("#creator-select-all")
    exclude_all = page.locator("#creator-exclude-all")
    await expect(confirm).to_be_enabled()

    async def during_save(action):
        hold = {"started": asyncio.Event(), "release": asyncio.Event()}
        gate["hold"] = hold
        try:
            await action()
            await asyncio.wait_for(hold["started"].wait(), 3)
            await expect(confirm).to_be_disabled()
            await expect(select_all).to_be_disabled()
            await expect(exclude_all).to_be_disabled()
        finally:
            hold["release"].set()
            gate["hold"] = None

    await during_save(lambda: page.locator("#creator-items input").first.click())
    await expect(confirm).to_be_enabled()
    selection_posts = [call for call in calls if call["path"].endswith("/selection")]
    assert selection_posts[-1]["body"]["decision"] == "skipped"
    assert selection_posts[-1]["body"]["work_ids"] == ["w1"]

    await during_save(lambda: select_all.click())
    await expect(confirm).to_be_enabled()
    assert [call for call in calls if call["path"].endswith("/selection")][-1]["body"] == {
        "decision": "selected"
    }

    await during_save(lambda: exclude_all.click())
    assert [call for call in calls if call["path"].endswith("/selection")][-1]["body"] == {
        "decision": "skipped"
    }
    await expect(confirm).to_be_disabled()
