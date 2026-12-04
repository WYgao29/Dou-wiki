"""Search explanations, recovery, evidence navigation and batch quality warnings."""

from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.async_api import expect

from douyin_wiki.models import CaptureRequest, JobStatus
from douyin_wiki.webapp.app import create_app
from scripts.verify_readwise_reader import png
from scripts.verify_review_web_races import block, browser_fixture, entered
from tests.support.web import _web_fixture, local_client


@pytest.mark.parametrize(
    ("query", "match", "field", "approximate"),
    [
        ("缓存", "缓存", "body", False),
        ("STRASSE", "Straße", "body", False),
        ("测文", "", "title", True),
    ],
)
def test_keyword_results_explain_literal_and_fuzzy_matches(
    tmp_path, query, match, field, approximate
):
    config, service = _web_fixture(tmp_path)
    source = config.vault_path / "wiki/sources/测试文章_123.md"
    original = source.read_text() + "\n## 方法\n\n😀 Straße 的离线缓存可以重复使用。\n"
    source.write_text(original)
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        item = client.get("/api/library", params={"q": query, "fuzzy": True}).json()["items"][0]
        explanation = item["search_match"]
        assert explanation["field"] == field
        assert explanation["match"] == match
        assert explanation["approximate"] is approximate
        snippet = explanation["before"] + explanation["match"] + explanation["after"]
        assert len(snippet) <= 162
        if field == "body":
            assert "## 方法" not in snippet
        assert "body_markdown" not in item
        assert "search_match" not in client.get("/api/library").json()["items"][0]
    assert source.read_text() == original


async def test_command_search_distinguishes_wait_error_retry_and_empty():
    async with browser_fixture() as (page, _topics, gates):
        gate = block(gates, "/api/library?q=%E6%B5%8B%E8%AF%95&limit=8&fuzzy=true", status=500)
        await page.get_by_role("button", name="全局搜索", exact=True).click()
        query = page.get_by_role("combobox", name="搜索文章、博主、标签或灵感", exact=True)
        await query.fill("测试")
        await entered(gate)
        status = page.locator("#command-status")
        await expect(status).to_have_text("正在搜索文章…")
        await expect(page.locator("#command-results")).to_have_attribute("aria-busy", "true")
        gate["release"].set()
        await expect(status).to_contain_text("暂时无法搜索文章，请重试。")
        await expect(query).to_have_value("测试")
        gate["status"] = None
        await page.get_by_role("button", name="重试搜索", exact=True).click()
        await expect(page.locator("#command-results .command-result")).to_have_count(1)
        await expect(status).to_be_hidden()
        await expect(page.locator("#command-results .result-title mark")).to_have_text("测试")
        await query.fill("绝不存在的资料")
        await expect(status).to_have_text("没有找到匹配的文章或命令。")
        await query.press("Escape")
        await expect(page.locator("#sidebar-search")).to_be_focused()


def _record_fuzzy_queries(page):
    queries = []

    def remember(request):
        parts = urlsplit(request.url)
        if parts.path != "/api/library":
            return
        params = parse_qs(parts.query)
        if params.get("fuzzy") == ["true"]:
            queries.extend(params.get("q", []))

    page.on("request", remember)
    return queries


async def test_late_command_close_does_not_cancel_a_reopened_search():
    async with browser_fixture() as (page, _topics, _gates):
        queries = _record_fuzzy_queries(page)
        observed = await page.evaluate(
            """async () => {
              const command = document.querySelector("#command-dialog");
              const shortcuts = document.querySelector("#shortcuts-dialog");
              const input = document.querySelector("#command-input");
              const seen = {commandOpenAtClose: null, shortcutsClosed: false};
              const pending = new Set(["command-dialog", "shortcuts-dialog"]);
              const bothClosed = new Promise((resolve) => {
                const onClose = (event) => {
                  if (!pending.delete(event.target.id)) return;
                  if (event.target.id === "command-dialog") {
                    seen.commandOpenAtClose = event.target.open;
                  }
                  if (event.target.id === "shortcuts-dialog") seen.shortcutsClosed = true;
                  if (!pending.size) resolve();
                };
                command.addEventListener("close", onClose);
                shortcuts.addEventListener("close", onClose);
              });
              await openCommandMenu();
              input.value = ">快捷键";
              input.dispatchEvent(new InputEvent("input", {bubbles: true}));
              document.querySelector("[data-command-id='shortcuts']").click();
              shortcuts.close();
              await openCommandMenu();
              input.value = ">对话";
              input.dispatchEvent(new InputEvent("input", {bubbles: true}));
              const scheduled = {
                status: state.commandStatus,
                token: state.commandSearch,
                open: command.open,
                shortcutsOpen: shortcuts.open,
              };
              await bothClosed;
              return {
                seen,
                scheduled,
                after: {
                  status: state.commandStatus,
                  token: state.commandSearch,
                  open: command.open,
                  shortcutsOpen: shortcuts.open,
                },
              };
            }"""
        )
        assert observed["seen"]["commandOpenAtClose"] is True
        assert observed["seen"]["shortcutsClosed"] is True
        assert observed["scheduled"]["status"] == "loading"
        assert observed["scheduled"]["open"] is True
        assert observed["scheduled"]["shortcutsOpen"] is False
        assert observed["after"] == observed["scheduled"]
        await expect(page.locator("#command-status")).to_have_text("没有找到匹配的文章或命令。")
        await expect(page.locator("#command-status")).to_have_attribute("data-state", "ready")
        assert await page.locator("#command-dialog").evaluate("dialog => dialog.open")
        assert not await page.locator("#shortcuts-dialog").evaluate("dialog => dialog.open")
        assert queries == ["对话"]


async def test_closing_command_palette_cancels_unsent_search():
    async with browser_fixture() as (page, _topics, _gates):
        queries = _record_fuzzy_queries(page)
        observed = await page.evaluate(
            """async () => {
              const command = document.querySelector("#command-dialog");
              const shortcuts = document.querySelector("#shortcuts-dialog");
              await openCommandMenu();
              const input = document.querySelector("#command-input");
              input.value = "未发出检索";
              input.dispatchEvent(new InputEvent("input", {bubbles: true}));
              const before = {status: state.commandStatus, token: state.commandSearch};
              const closed = new Promise((resolve) => {
                command.addEventListener("close", () => resolve(command.open), {once: true});
              });
              input.dispatchEvent(new KeyboardEvent("keydown", {
                key: "Escape", bubbles: true, cancelable: true,
              }));
              const openAtClose = await closed;
              return {
                before,
                openAtClose,
                shortcutsOpen: shortcuts.open,
                open: command.open,
                status: state.commandStatus,
                token: state.commandSearch,
              };
            }"""
        )
        assert observed["before"] == {"status": "loading", "token": observed["token"] - 1}
        assert observed["openAtClose"] is False
        assert observed["shortcutsOpen"] is False
        assert observed["open"] is False
        assert observed["status"] == "idle"
        await page.wait_for_timeout(400)
        assert await page.evaluate("state.commandStatus") == "idle"
        assert queries == []


async def test_command_search_ignores_a_failed_older_query():
    async with browser_fixture() as (page, _topics, gates):
        old = block(gates, "/api/library?q=%E6%B5%8B%E8%AF%95&limit=8&fuzzy=true", status=500)
        await page.locator("#sidebar-search").click()
        query = page.locator("#command-input")
        await query.fill("测试")
        await entered(old)
        await query.fill("另一篇")
        await expect(page.locator("#command-results .command-result strong")).to_have_text(
            "另一篇文章"
        )
        old["release"].set()
        await page.wait_for_load_state("networkidle")
        await expect(page.locator("#command-status")).to_be_hidden()
        await expect(page.locator("#command-results .command-result strong")).to_have_text(
            "另一篇文章"
        )


async def test_keyword_match_is_visible_in_gallery_and_command_without_html_execution():
    def prepare(config, _service):
        source = config.vault_path / "wiki/sources/测试文章_123.md"
        source.write_text(
            source.read_text() + "\n正文含有 <script>缓存</script>，仅作为文字展示。\n"
        )

    async with browser_fixture(prepare=prepare) as (page, _topics, _gates):
        await page.get_by_role("searchbox", name="筛选当前资料", exact=True).fill("缓存")
        await expect(page.locator("#library-results .search-match mark")).to_have_text("缓存")
        await page.locator("#view-gallery").click()
        await expect(page.locator(".gallery-copy .search-match")).to_contain_text("<script>")
        assert await page.locator(".search-match script").count() == 0
        await page.locator("#sidebar-search").click()
        await expect(page.locator("#command-results .search-match mark")).to_have_text("缓存")
        assert await page.locator("#command-results script").count() == 0


async def test_waiting_for_agent_group_can_copy_the_correct_job_without_opening_it():
    def prepare(_config, service):
        job = service.database.create_job(
            CaptureRequest(share_text="https://www.douyin.com/video/7000000000000000200"),
            status=JobStatus.AWAITING_AGENT_ANALYSIS,
        )
        job_ids.append(job.id)

    job_ids = []
    async with browser_fixture(prepare=prepare) as (page, _topics, _gates):
        await page.goto("http://testserver/jobs")
        await page.evaluate("""() => Object.defineProperty(navigator, "clipboard", {
            value: {writeText: async (text) => { window.copiedHandoff = text; }}
        })""")
        group = page.get_by_role("heading", name="等待 Agent")
        await expect(group).to_be_visible()
        row = group.locator("xpath=following-sibling::*[1]")
        await expect(row).to_have_attribute("data-job-id", job_ids[0])
        await row.get_by_role("button", name="复制接续指令").click()
        assert job_ids[0] in await page.evaluate("window.copiedHandoff")
        await expect(page).to_have_url("http://testserver/jobs")


async def test_evidence_directory_opens_and_locates_collapsed_materials():
    def prepare(config, service):
        entry = service.database.get_entry("dy-123")
        data = service.database.get_entry_data("dy-123")
        data["transcript_corrected"] = [
            {"id": index, "start_ms": index * 1000, "end_ms": (index + 1) * 1000, "text": text}
            for index, text in enumerate(["第一段原文", "第二段原文"])
        ]
        frames = config.vault_path / "raw/assets/123/frames"
        frames.mkdir()
        frame = frames / "frame-0000000000.png"
        frame.write_bytes(png(80, 60))
        data["frames"] = [{"path": "raw/assets/123/frames/" + frame.name, "timestamp_ms": 0}]
        data["frame_manifest_version"] = 1
        service.database.upsert_entry(entry, data)

    async with browser_fixture(prepare=prepare) as (page, _topics, _gates):
        await page.locator('#library-results a[href="/articles/dy-123"]').click()
        transcript = page.locator(".article-transcript")
        frames = page.locator(".article-keyframes")
        await expect(transcript).not_to_have_attribute("open", "")
        await page.get_by_role("link", name="逐字稿 · 2段", exact=True).click()
        await expect(transcript).to_have_attribute("open", "")
        await expect(page.get_by_role("link", name="逐字稿 · 2段", exact=True)).to_have_attribute(
            "aria-current", "location"
        )
        await expect(transcript.get_by_text("第一段原文", exact=True)).to_be_in_viewport()
        await expect(transcript.locator("summary")).to_be_focused()
        await page.get_by_role("link", name="关键帧 · 1张", exact=True).click()
        await expect(frames).to_have_attribute("open", "")
        await expect(page.get_by_role("link", name="关键帧 · 1张", exact=True)).to_have_attribute(
            "aria-current", "location"
        )
        await expect(frames.locator("img")).to_be_in_viewport()
        await transcript.locator("summary").click()
        await page.get_by_role("link", name="逐字稿 · 2段", exact=True).click()
        await expect(transcript).to_have_attribute("open", "")


async def test_batch_warning_filter_counts_all_pages_and_keeps_failure_distinct():
    created = {}

    def prepare(_config, service):
        children = []
        for index in range(53):
            warning = index in {0, 51, 52}
            status = JobStatus.FAILED if index == 17 else (
                JobStatus.COMPLETED_WITH_WARNINGS if warning else JobStatus.COMPLETED
            )
            child = service.database.create_job(
                CaptureRequest(share_text=f"https://www.douyin.com/video/{1000 + index}"),
                status=status,
                progress=1,
            )
            service.database.update_job(
                child.id,
                result={"warnings": ["逐字稿仅有粗略窗口时间"] if warning else []},
                unlock=True,
            )
            children.append(child.id)
        parent = service.database.create_job(
            CaptureRequest(share_text="https://www.douyin.com/user/quality-check"),
            kind="creator_import",
            status=JobStatus.COMPLETED_WITH_WARNINGS,
            progress=1,
        )
        service.database.update_job(
            parent.id, result={"child_job_ids": children, "creator_name": "质量检查"}, unlock=True
        )
        created["parent"] = parent.id

    async with browser_fixture(prepare=prepare) as (page, _topics, _gates):
        await page.goto("http://testserver/jobs/" + created["parent"])
        await expect(page.locator(".job-children-header")).to_contain_text("有提示 3")
        await expect(page.locator(".job-warnings")).to_contain_text("不等于导入失败")
        assert await page.locator(".job-warnings").evaluate(
            "e => Boolean(e.compareDocumentPosition(document.querySelector('#job-children')) & 4)"
        )
        await page.get_by_role("button", name="下一页子任务", exact=True).click()
        await expect(page.locator(".job-child")).to_have_count(3)
        await page.locator("#job-children select").select_option("warnings")
        await expect(page.locator(".job-child")).to_have_count(3)
        await expect(page.locator("#job-children .fav-pager")).to_contain_text("1 / 1 页")
        await page.locator("#job-children select").select_option("failed")
        await expect(page.locator(".job-child")).to_have_count(1)
        await expect(page.locator(".job-child")).to_contain_text("失败")
