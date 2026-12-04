"""User-visible copy for a parent with failed children and an empty recent library."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from playwright.async_api import async_playwright, expect

from douyin_wiki.models import CaptureRequest, JobStatus
from douyin_wiki.webapp.app import create_app
from tests.support.web import _web_fixture, local_client


async def test_failed_parent_label_and_recent_empty_copy(tmp_path):
    config, service = _web_fixture(tmp_path)
    parent = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/user/batch"),
        kind="creator_import",
        status=JobStatus.COMPLETED_WITH_WARNINGS,
        progress=1,
    )
    child = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/video/1"),
        status=JobStatus.FAILED,
        progress=0.15,
    )
    service.database.update_job(
        parent.id,
        result={
            "warnings": [],
            "child_job_ids": [child.id],
            "child_status_counts": {"completed": 3, "failed": 1},
            "creator_name": "失败批次",
        },
        unlock=True,
    )
    warned = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/user/warnings"),
        kind="creator_import",
        status=JobStatus.COMPLETED_WITH_WARNINGS,
        progress=1,
    )
    service.database.update_job(
        warned.id,
        result={
            "warnings": ["字幕有缺口"],
            "child_status_counts": {"completed_with_warnings": 1},
            "creator_name": "提示批次",
        },
        unlock=True,
    )
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            page = await browser.new_page(viewport={"width": 1440, "height": 900})
            page.set_default_timeout(8000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.add_init_script(
                "window.EventSource = class extends EventTarget { close() {} };"
            )

            async def route_handler(route):
                request = route.request
                url = urlsplit(request.url)
                assert url.hostname == "testserver", request.url
                response = await asyncio.to_thread(
                    client.request,
                    request.method,
                    url.path + (f"?{url.query}" if url.query else ""),
                    content=request.post_data,
                    headers={
                        key: value
                        for key, value in request.headers.items()
                        if key in {"content-type", "x-douku-client"}
                    },
                )
                await route.fulfill(
                    status=response.status_code,
                    body=response.content,
                    headers={"content-type": response.headers.get("content-type", "")},
                )

            await page.route("**/*", route_handler)
            await page.goto("http://testserver/jobs")
            failed_row = page.locator(f"[data-job-id='{parent.id}']")
            warned_row = page.locator(f"[data-job-id='{warned.id}']")
            await expect(failed_row.locator(".status-pill")).to_have_text("完成 · 有失败")
            await expect(failed_row.locator("p")).to_contain_text(
                "有 1 个子任务失败，打开后可以查看。"
            )
            await expect(warned_row.locator(".status-pill")).to_have_text("完成 · 有提示")
            assert await failed_row.locator(".status-pill").get_attribute("data-state") == (
                "completed_with_warnings"
            )
            assert await warned_row.locator(".status-pill").get_attribute("data-state") == (
                "completed_with_warnings"
            )

            await page.goto(f"http://testserver/jobs/{parent.id}")
            await expect(page.locator(".job-detail-summary .status-pill")).to_have_text(
                "完成 · 有失败"
            )
            await expect(page.locator(".job-detail-summary > div > p")).to_have_text(
                "已结束，但有 1 个子任务失败。"
            )
            await page.goto(f"http://testserver/jobs/{warned.id}")
            await expect(page.locator(".job-detail-summary .status-pill")).to_have_text(
                "完成 · 有提示"
            )
            await expect(page.locator(".job-detail-summary > div > p")).to_have_text(
                "已结束，但有需要留意的提示。"
            )

            await page.goto("http://testserver/?section=recent")
            await expect(page.locator("#empty-results h2")).to_have_text("近 7 天没有新加入的资料")
            await expect(page.locator("#empty-results-copy")).to_be_hidden()
            await expect(page.locator("#empty-clear")).to_be_hidden()
            await expect(page.locator("#view-title")).to_have_text("最近加入")

            await page.goto("http://testserver/?q=没有这篇文章xyz")
            await expect(page.locator("#empty-results-copy")).to_have_text(
                "没有包含“没有这篇文章xyz”的文章。请调整关键词或清除筛选。"
            )
            await expect(page.locator("#empty-results h2")).to_have_text("没有匹配的资料")
            await expect(page.locator("#empty-clear")).to_be_visible()

            await page.goto("http://testserver/?section=favorite")
            await expect(page.locator("#empty-results-copy")).to_have_text(
                "还没有库内收藏。打开一篇资料，点「库内收藏」，视频会永久留在本机。"
            )
            await expect(page.locator("#empty-results h2")).to_have_text("没有匹配的资料")
            await expect(page.locator("#empty-clear")).to_be_hidden()

            await page.evaluate(
                "state.favoritesJob = 'batch-demo'; renderLibraryEmptyState([]);"
            )
            await expect(page.locator("#empty-results-copy")).to_have_text(
                "还没有库内收藏。打开一篇资料，点「库内收藏」，视频会永久留在本机。"
            )
            await expect(page.locator("#empty-results h2")).to_have_text("没有匹配的资料")
            await expect(page.locator("#empty-clear")).to_be_visible()

            await page.goto("http://testserver/?section=favorite&author=没有这位")
            await expect(page.locator("#empty-results-copy")).to_have_text(
                "当前筛选条件没有匹配文章。请调整或清除筛选。"
            )
            await expect(page.locator("#empty-results h2")).to_have_text("没有匹配的资料")
            await expect(page.locator("#empty-clear")).to_be_visible()
            await browser.close()
    assert not errors, errors
