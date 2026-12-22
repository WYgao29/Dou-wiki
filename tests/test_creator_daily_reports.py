import asyncio
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Event, current_thread, main_thread
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from douyin_wiki import daily_report_file, daily_reports, mcp_server
from douyin_wiki.adapters.creator import DouyinCreatorAdapter, _daily_post_page
from douyin_wiki.daily_report_render import _excerpts
from douyin_wiki.errors import BrowserAuthRequiredError, InvalidShareTextError, JobStateError
from douyin_wiki.models import (
    CaptureOptions,
    CreatorInventoryResult,
    CreatorInventoryWork,
    CreatorProfile,
    CreatorWorkDecision,
    GatewayContext,
    JobStatus,
    RetentionPolicy,
    SourceKind,
    TranscriptCorrection,
)
from douyin_wiki.webapp.app import create_app
from douyin_wiki.worker import Worker
from tests.support.gateway import complete_gateway_job, gateway_analysis
from tests.support.web import local_client
from tests.test_creator import DirectResolver

ALICE = "https://www.douyin.com/user/creator-alice"
BOB = "https://www.douyin.com/user/creator-bob"
CUTOFF = datetime(2026, 11, 25, 1, tzinfo=UTC)  # 09:00 in Shanghai


def work(number, published, *, kind=SourceKind.VIDEO, pinned=False):
    work_id = str(7612345678900000000 + number)
    url = f"https://www.douyin.com/video/{work_id}"
    return CreatorInventoryWork(
        work_id=work_id, source_kind=kind, title=f"视频 {number}",
        canonical_url=url, original_url=url, published_at=published, is_pinned=pinned,
    )


def feed(url, name, works, *, complete=True):
    return CreatorInventoryResult(
        profile=CreatorProfile(
            sec_uid=url.rsplit("/", 1)[1], canonical_url=url, original_url=url, nickname=name,
        ),
        works=works, complete=complete,
        warnings=[] if complete else ["分页未完成"],
    )


@pytest.fixture
def daily(service, monkeypatch):
    now = [CUTOFF - timedelta(minutes=1)]
    monkeypatch.setattr(daily_reports, "utc_now", lambda: now[0])
    feeds = {}

    async def inventory(url, target_dir, *, published_since=None):
        value = feeds[url]
        if isinstance(value, Exception):
            raise value
        return value

    service.creator_adapter = SimpleNamespace(inventory=inventory)
    service.resolver = DirectResolver()
    monkeypatch.setattr(mcp_server, "_SERVICE", service)
    return service, feeds, now


async def test_scheduled_report_from_mcp_to_obsidian_and_gateway_analysis(daily):
    service, feeds, now = daily
    new = work(1, CUTOFF - timedelta(days=1))
    second = work(2, CUTOFF - timedelta(minutes=10))
    old = work(3, CUTOFF - timedelta(days=8), pinned=True)
    next_day = work(4, CUTOFF)
    photo = work(5, CUTOFF - timedelta(hours=1), kind=SourceKind.IMAGE_NOTE)
    feeds[ALICE] = feed(ALICE, "甲博主", [old, new, next_day, photo])
    feeds[BOB] = feed(BOB, "乙博主", [second])
    configure = await mcp_server.mcp.call_tool("configure_creator_daily_report", {
        "sources": [ALICE, BOB, ALICE + "?from=profile"], "daily_time": "09:00",
        "gateway_context": {"gateway": "daily-test", "conversation_id": "reports"},
    })
    assert not configure.is_error
    assert mcp_server.get_creator_daily_report_schedule()["sources"] == [ALICE, BOB]
    worker = Worker(service)
    assert await worker.run_once() is None
    assert service.daily_reports.get()["path"] is None

    now[0] = CUTOFF
    for _ in range(2):
        parent = await worker.run_once()
        assert parent.status == JobStatus.MONITORING
        assert parent.result["report_date"] == "2026-11-25"
        assert len(parent.result["child_job_ids"]) == 1
        assert parent.result["selection"]["selected"] == 1
        assert parent.result["selection"]["pending"] == 0
    children = []
    for _ in range(2):
        child = await worker.run_once()
        assert child.status == JobStatus.AWAITING_AGENT_ANALYSIS
        assert child.request.gateway_context.conversation_id == "reports"
        children.append(child)
    assert await worker.run_once() is None
    report = service.daily_reports.get()
    assert report["status"] == "completed"
    assert set(report["awaiting_analysis_job_ids"]) == {child.id for child in children}
    assert report["topic_candidates"] == []
    path = service.config.vault_path / report["path"]
    raw = path.read_text()
    assert raw == report["markdown"]
    assert "2 位博主，已发现 2 条新视频" in raw
    for item in (new, second):
        assert raw.count(item.canonical_url) == 1
    assert not any(item.canonical_url in raw for item in (old, next_day, photo))
    assert "## 甲博主" in raw and "## 乙博主" in raw
    assert "自动转写摘录 00:05" in raw and "一手证据" in raw

    for child in children:
        await complete_gateway_job(service, child.id)
    result = await mcp_server.mcp.call_tool("get_creator_daily_report", {
        "report_date": "2026-11-25",
    })
    assert result.structured_content["path"] == report["path"]
    assert result.structured_content["awaiting_analysis_job_ids"] == []
    assert [row["entry_id"] for row in result.structured_content["topic_candidates"]] == [
        f"dy-{new.work_id}", f"dy-{second.work_id}",
    ]
    assert [row["work_id"] for row in result.structured_content["topic_candidates"]] == [
        new.work_id, second.work_id,
    ]
    enriched = path.read_text()
    assert enriched == result.structured_content["markdown"]
    assert "信息源质量比数量重要" in enriched and "自动转写摘录" not in enriched
    for line in enriched.splitlines():
        if "[资料笔记](" in line:
            relative = line.split("[资料笔记](")[1].removesuffix(")")
            assert (path.parent / unquote(relative)).is_file()
    assert enriched.count("[资料笔记]") == 2
    app = create_app(service.config, service=service, start_watcher=False)
    with local_client(app) as client:
        response = client.get("/api/reports/creators?report_date=2026-11-25")
        assert response.status_code == 200
        web = response.json()
        assert web["dates"] == {"latest": "2026-11-25", "previous": None, "next": None}
        assert web["report"]["status_label"] == "已完成"
        html = web["report"]["html"]
        for item in (new, second):
            assert f'href="/articles/dy-{item.work_id}"' in html
            assert f'href="{item.canonical_url}"' in html

    now[0] += timedelta(days=1)
    await worker.run_once()
    await worker.run_once()
    latest = service.daily_reports.get()["markdown"]
    assert next_day.canonical_url in latest and new.canonical_url not in latest
    assert second.canonical_url not in latest and "本期没有发布新视频" in latest
    assert path.read_text() == enriched


async def test_reuse_entry_and_active_capture_without_changing_other_works(daily):
    service, feeds, now = daily
    saved, active = work(7, CUTOFF - timedelta(hours=2)), work(8, CUTOFF - timedelta(hours=1))
    worker = Worker(service)
    capture = service.capture_douyin(saved.canonical_url)
    await worker.run_once()
    await complete_gateway_job(service, capture.id)
    active_job = service.capture_douyin(active.canonical_url)
    await worker.run_once()
    assert service.downloader.calls == 2
    service.daily_reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲博主", [saved, active])
    now[0] = CUTOFF
    parent = await worker.run_once()
    assert parent.result["child_job_ids"] == [active_job.id]
    assert len(service.database.list_jobs(limit=None)) == 3
    digest = service.daily_reports.get()
    assert digest["markdown"].count("[资料笔记]") == 1
    assert digest["awaiting_analysis_job_ids"] == [active_job.id]
    assert service.downloader.calls == 2
    known = service.database.get_creator(parent.artifacts["creator_id"])
    assert known.last_synced_at is None
    service.daily_reports.configure([known.id])
    assert service.daily_reports.settings()["sources"] == [ALICE]
    feeds[ALICE] = feed(ALICE, "甲博主", [])
    now[0] += timedelta(days=1)
    await worker.run_once()
    assert service.database.get_creator_work(known.id, saved.work_id).missing_sync_count == 0


def test_source_validation_and_empty_profile(daily):
    service, _, _ = daily
    service.daily_reports.configure([ALICE])
    original = service.daily_reports.settings()
    for invalid in ("同名博主", "https://v.douyin.com/", "https://other.invalid/user/creator-x"):
        with pytest.raises(InvalidShareTextError):
            service.daily_reports.configure([BOB, invalid])
        assert service.daily_reports.settings() == original
    assert _daily_post_page(
        {"aweme_list": None, "has_more": 0, "status_code": 0}, "profile-1", "profile-1"
    ) == ([], True)
    assert _daily_post_page(
        {"aweme_list": [], "has_more": 0, "status_code": 1}, "profile-1", "profile-1"
    ) is None


def test_restart_catchup_concurrent_ticks_change_time_and_pause(daily):
    service, _, now = daily
    digest = service.daily_reports
    assert not digest.settings()["enabled"]
    assert not digest.get(date(2026, 11, 24))["path"]
    with pytest.raises(JobStateError, match="HH:MM"):
        digest.configure([ALICE], "25:00")
    digest.configure([ALICE])
    now[0] = CUTOFF + timedelta(days=2, minutes=10)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: daily_reports.CreatorDailyReports(service).tick(), range(2)))
    assert len(service.database.list_jobs(limit=None)) == 3
    prior = None
    for day in (25, 26, 27):
        report = digest.get(date(2026, 11, day))
        assert len(report["sources"]) == 1
        if prior:
            assert report["window_start"] == prior["window_end"]
        prior = report
    settings = digest.configure([BOB], "11:30")
    assert settings["next_run_at"] == "2026-11-28T03:30:00+00:00"
    assert digest.configure([BOB]) == settings
    now[0] = datetime.fromisoformat(settings["next_run_at"])
    digest.tick()
    latest = digest.get()
    assert latest["window_start"] == prior["window_end"]
    assert [row["source"] for row in latest["sources"]] == [BOB]
    assert not digest.configure([])["enabled"]
    digest.tick(now[0] + timedelta(days=2))
    assert digest.get() == latest


async def test_source_failure_empty_and_partial_keep_separate_and_retry(daily):
    service, feeds, now = daily
    feeds[ALICE] = BrowserAuthRequiredError("博主主页需要登录")
    feeds[BOB] = feed(BOB, "乙博主", [])
    service.daily_reports.configure([ALICE, BOB])
    now[0] = CUTOFF
    worker = Worker(service)
    failed = await worker.run_once()
    assert failed.status == JobStatus.NEEDS_AUTH
    await worker.run_once()
    report = service.daily_reports.get()
    assert report["status"] == "completed_with_warnings"
    assert "主页检查未完成。博主主页需要登录" in report["markdown"]
    assert report["markdown"].count("本期没有发布新视频") == 1
    undated = work(6, None)
    feeds[ALICE] = feed(ALICE, "甲博主", [undated], complete=False)
    service.retry_job(failed.id)
    assert (await worker.run_once()).status == JobStatus.COMPLETED_WITH_WARNINGS
    report = service.daily_reports.get()
    assert "分页未完成" in report["markdown"] and "1 条视频缺少发布时间" in report["markdown"]
    assert undated.canonical_url not in report["markdown"] and "需要登录" not in report["markdown"]
    assert report["markdown"].count("本期没有发布新视频") == 1


def test_publication_write_failure_can_resume_without_duplicate_jobs(daily, monkeypatch):
    service, _, now = daily
    digest = service.daily_reports
    digest.configure([ALICE])
    now[0] = CUTOFF + timedelta(days=1)
    write = service.vault.write_creator_daily_report

    def interrupted(day, markdown, **kwargs):
        path = write(day, markdown, **kwargs)
        if day == CUTOFF.date():
            raise OSError("interrupted")
        return path

    monkeypatch.setattr(service.vault, "write_creator_daily_report", interrupted)
    with pytest.raises(OSError, match="interrupted"):
        digest.tick()
    path = service.config.vault_path / service.vault.creator_daily_report_path(CUTOFF.date())
    assert not path.exists()
    assert path.with_name(f"{now[0].date()}.md").is_file()
    monkeypatch.setattr(service.vault, "write_creator_daily_report", write)
    digest.tick()
    assert path.is_file() and len(service.database.list_jobs()) == 2


def test_excerpt_keeps_window_precision_and_reads_ocr_if_transcript_is_blank():
    assert _excerpts({
        "transcript_raw": [{
            "start_ms": 4000, "end_ms": 5000, "text": "示例",
            "timestamp_precision": "window", "timestamp_start_ms": 0, "timestamp_end_ms": 9000,
        }],
    }) == ["  - 自动转写摘录 约 00:00–00:09（时间未经精确对齐）　示例"]
    assert _excerpts({
        "transcript_raw": [{"text": "  "}],
        "ocr": [{"timestamp_ms": 1000, "text": "画面中的说明"}],
    }) == ["  - 画面文字 00:01　画面中的说明"]


@pytest.mark.parametrize(("cursors", "tail_terminal", "complete"), [
    ([0, 11, 22], False, True),
    ([22], True, False),
    ([22], False, False),
    ([0, "failed", 22], True, False),
    ([22, 0, 11], False, True),
    ([0, "failed", 22, 11], True, True),
    ([0, 0, 11, 22], False, True),
])
async def test_recent_profile_feed_requires_connected_pages_and_ignores_old_pins(
    config, tmp_path, cursors, tail_terminal, complete,
):
    target_id = ALICE.rsplit("/", 1)[1]
    newer = int(CUTOFF.timestamp())
    older = int((CUTOFF - timedelta(days=3)).timestamp())

    def post(number, published, *, author=target_id, **extra):
        return {
            "aweme_id": str(number), "author": {"sec_uid": author}, "create_time": published,
            "video": {"duration": 2000, "cover": {"url_list": ["https://example.invalid/cover"]}},
            **extra,
        }

    pages = {
        0: [post(1, older, is_top=True), post(2, newer, related=post(95, newer))],
        11: [post(3, newer), post(99, newer, author="someone-else"),
             post(98, newer, video=None, share_url="https://www.douyin.com/article/98")],
        22: [post(4, older)],
    }

    class Page:
        url = ALICE
        callback = None
        page_index = 0

        def on(self, event, callback):
            self.callback = callback

        async def goto(self, *_args, **_kwargs):
            return SimpleNamespace(status=200)

        def locator(self, _):
            return self

        async def inner_text(self, **_kwargs):
            return "作品"

        async def evaluate(self, _):
            self.page_index += 1

        async def wait_for_timeout(self, _):
            if self.page_index >= len(cursors):
                return
            cursor = cursors[self.page_index]

            async def payload():
                if cursor == "failed":
                    return {"status_code": 1}
                return {
                    "aweme_list": pages[cursor],
                    "has_more": int(cursor != 22 or not tail_terminal),
                    "max_cursor": cursor + 11,
                }
            await self.callback(SimpleNamespace(
                url=(f"https://www.douyin.com/aweme/post/?sec_user_id={target_id}"
                     f"&max_cursor={11 if cursor == 'failed' else cursor}"),
                headers={"content-type": "application/json"}, json=payload,
            ))

    adapter = DouyinCreatorAdapter(config.media, tmp_path, DirectResolver())
    page = Page()
    inventory = await adapter._inventory_profile(
        None, page, ALICE, original_url=ALICE, target_dir=Path(tmp_path),
        published_since=CUTOFF - timedelta(days=1),
    )
    expected = {"4"}
    if 0 in cursors:
        expected.update({"1", "2"})
    if 11 in cursors:
        expected.add("3")
    assert {w.work_id for w in inventory.works} == expected
    assert inventory.complete is complete
    if complete:
        assert page.page_index == len(cursors) - 1
    else:
        assert any("分页" in warning for warning in inventory.warnings)


@pytest.mark.parametrize("acknowledge", [False, True])
async def test_preserves_same_name_note_and_edits_on_later_publication(daily, acknowledge):
    service, feeds, now = daily
    reports = service.daily_reports
    reader = GatewayContext(gateway="g", conversation_id="reader")
    reports.configure([ALICE], gateway_context=reader)
    item = work(21, CUTOFF - timedelta(hours=1))
    feeds[ALICE] = feed(ALICE, "甲", [item])
    day = CUTOFF.date()
    existing = service.config.vault_path / service.vault.creator_daily_report_path(day)
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_bytes("我已经写好的日报\r\n".encode())
    now[0] = CUTOFF
    reports.tick()
    managed = service.config.vault_path / reports.get()["path"]
    assert managed != existing
    prefix, suffix = b"---\ntags: [reading]\n---\n", "\n我的补充\r\n".encode()
    managed.write_bytes(prefix + managed.read_bytes() + suffix)
    worker = Worker(service)
    await worker.run_once()
    child = await worker.run_once()
    assert managed.read_bytes() == prefix + reports.get()["markdown"].encode() + suffix
    ready_event, = [event for event in service.list_job_events()
                    if event.result.get("event_type") == "creator_daily_report_ready"]
    original_path = ready_event.result["path"]
    if acknowledge:
        service.acknowledge_job_event(ready_event.id)

    modified = managed.read_bytes().replace("自动转写摘录".encode(), "我核过的引文".encode(), 1)
    managed.write_bytes(modified)
    await complete_gateway_job(service, child.id)
    latest = reports.get()
    replacement = service.config.vault_path / latest["path"]
    assert replacement not in {managed, existing}
    assert replacement.read_text() == latest["markdown"] and "[资料笔记]" in latest["markdown"]
    assert managed.read_bytes() == modified
    assert existing.read_bytes() == "我已经写好的日报\r\n".encode()
    assert daily_reports.CreatorDailyReports(service).get()["path"] == latest["path"]
    ready, = service.database.list_jobs(kinds={"creator_daily_report"})
    assert ready.result["path"] == latest["path"]
    [event] = [event for event in service.list_job_events(unacknowledged_only=False)
               if event.result.get("event_type") == "creator_daily_report_ready"]
    assert event.id == ready_event.id
    assert event.result["path"] == (original_path if acknowledge else latest["path"])


@pytest.mark.parametrize("move", [False, True])
async def test_daily_report_missing_path_preserves_user_move_or_deletion(daily, move):
    service, feeds, now = daily
    reports, worker = service.daily_reports, Worker(service)
    reports.configure([ALICE], gateway_context=GatewayContext(gateway="g", conversation_id="owner"))
    item = work(22, CUTOFF - timedelta(minutes=4))
    feeds[ALICE] = feed(ALICE, "甲", [item])
    now[0] = CUTOFF
    await worker.run_once()
    child = await worker.run_once()
    first = reports.get()
    old = service.config.vault_path / first["path"]
    moved = old.with_name("我重命名的日报.md")
    original = old.read_bytes() + b"\nMy annotation\n"
    old.write_bytes(original)
    if move:
        old.rename(moved)
    else:
        old.unlink()

    ready = [event for event in service.list_job_events()
             if event.result.get("event_type") == "creator_daily_report_ready"]
    assert len(ready) == 1 and ready[0].result["path"] is None
    missing = reports.get()
    assert missing["path"] is None and "移动或删除" in missing["message"]
    assert item.canonical_url in missing["markdown"]
    assert service.get_job(ready[0].job_id).result["path"] is None

    await complete_gateway_job(service, child.id)
    reports = daily_reports.CreatorDailyReports(service)
    updated = reports.get()
    assert updated["path"] is None and "[资料笔记]" in updated["markdown"]
    assert not old.exists()
    assert list(old.parent.glob("*.md")) == ([moved] if move else [])
    if move:
        assert moved.read_bytes() == original
        moved.rename(old)
        restored = reports.get()
        assert restored["path"] == first["path"]
        assert old.read_bytes() == updated["markdown"].encode() + b"\nMy annotation\n"
        ready = [event for event in service.list_job_events()
                 if event.result.get("event_type") == "creator_daily_report_ready"]
        assert len(ready) == 1 and ready[0].result["path"] == restored["path"]


@pytest.mark.parametrize("profile_order", [
    "first", "later", "missing", "empty_with_count", "two_identifiers", "unknown_type",
])
async def test_daily_feed_checks_numeric_uid_and_article_type(config, tmp_path, profile_order):
    target = ALICE.rsplit("/", 1)[1]

    def post(id_, **changes):
        return {
            "aweme_id": id_, "author": {"uid": "321"}, "create_time": int(CUTOFF.timestamp()),
            "video": {"duration": 1000}, **changes,
        }

    posts = {"has_more": 0, "aweme_list": [
        post("1"), post("2", author={"uid": "987"}), post("3", author={"sec_uid": "foreign"}),
        post("4", video={}, share_url="https://www.douyin.com/article/4"),
        post("5", share_url="https://www.douyin.com/article/5?from=profile"),
        post("6", video={}, share_url="https://www.douyin.com/video/6"),
        post("7", images=[{"url_list": ["https://example.invalid/photo.jpg"]}]),
    ]}
    profile = {"user": {"sec_uid": target, "uid": "321", "nickname": "甲", "aweme_count": 5}}
    if profile_order == "empty_with_count":
        posts["aweme_list"] = []
    elif profile_order == "two_identifiers":
        profile = {"preview": {"sec_uid": target}, **profile}
    elif profile_order == "unknown_type":
        posts["aweme_list"].append(post("8", video={}, share_url="https://example.org/video/8"))

    class Page:
        url = ALICE
        callback = None
        scrolls = 0

        def on(self, _, callback):
            self.callback = callback

        async def emit(self, route, data):
            async def json():
                return data
            await self.callback(SimpleNamespace(
                url="https://www.douyin.com/" + route,
                headers={"content-type": "application/json"}, json=json,
            ))

        async def goto(self, *args, **kwargs):
            if profile_order in {"first", "empty_with_count", "two_identifiers", "unknown_type"}:
                await self.emit("user/profile/", profile)
            await self.emit(f"aweme/post/?sec_user_id={target}", posts)
            return SimpleNamespace(status=200)

        def locator(self, _):
            return self

        async def inner_text(self, **kwargs):
            return "作品"

        async def evaluate(self, _):
            self.scrolls += 1
            if profile_order == "later" and self.scrolls == 5:
                await self.emit("user/profile/", profile)

        async def wait_for_timeout(self, _):
            pass

        async def title(self):
            return "甲的抖音 - 抖音"

    adapter = DouyinCreatorAdapter(config.media, tmp_path, DirectResolver())
    result = await adapter._inventory_profile(
        None, Page(), ALICE, original_url=ALICE, target_dir=tmp_path,
        published_since=CUTOFF - timedelta(days=1),
    )
    if profile_order == "missing":
        assert not result.complete and "作者身份" in " ".join(result.warnings)
        assert not result.works
    elif profile_order == "empty_with_count":
        assert not result.complete and "实际取得 0 条" in " ".join(result.warnings)
    elif profile_order == "unknown_type":
        assert not result.complete and "作品类型" in " ".join(result.warnings)
        assert [w.work_id for w in result.works] == ["1", "6", "7"]
    else:
        assert result.complete and result.profile.uid == "321"
        assert [(w.work_id, w.source_kind) for w in result.works] == [
            ("1", SourceKind.VIDEO), ("6", SourceKind.VIDEO), ("7", SourceKind.IMAGE_NOTE),
        ]


async def test_partial_scan_resumes_original_window_and_keeps_children(daily):
    service, feeds, now = daily
    reports = service.daily_reports
    first = work(31, CUTOFF - timedelta(hours=4))
    recovered = work(32, CUTOFF - timedelta(hours=3))
    reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [first], complete=False)
    now[0] = CUTOFF
    worker = Worker(service)
    parent = await worker.run_once()
    first_child = await worker.run_once()
    assert await worker.run_once() is None
    assert parent.artifacts["daily_retry_at"] == (CUTOFF + timedelta(minutes=15)).isoformat()
    before = reports.get()
    assert first.canonical_url in before["markdown"] and before["status"] == "monitoring"
    assert before["sources"][0]["next_retry_at"] == parent.artifacts["daily_retry_at"]
    # The worker was offline overnight. Today's feed exposes a different subset.
    now[0] += timedelta(days=1)
    feeds[ALICE] = feed(ALICE, "甲", [recovered])
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: reports.tick(), range(2)))
    assert service.get_job(parent.id).artifacts["daily_retry_count"] == 1
    queued = reports.get(CUTOFF.date())
    assert first.canonical_url in queued["markdown"]
    for _ in range(6):
        if await worker.run_once() is None:
            break
    fixed = reports.get(CUTOFF.date())
    assert fixed["window_start"] == before["window_start"]
    assert fixed["window_end"] == before["window_end"]
    assert first_child.id in fixed["awaiting_analysis_job_ids"]
    assert len(fixed["awaiting_analysis_job_ids"]) == 2
    assert all(fixed["markdown"].count(w.canonical_url) == 1 for w in (first, recovered))
    assert fixed["status"] == "completed" and "分页未完成" not in fixed["markdown"]
    assert recovered.canonical_url not in reports.get()["markdown"]
    assert service.downloader.calls == 2


async def test_empty_partial_scan_limits_automatic_retries_and_supports_manual_retry(daily):
    service, feeds, now = daily
    worker = Worker(service)
    short = "https://v.douyin.com/dailyProfile/"
    service.daily_reports.configure([short])
    feeds[short] = feeds[ALICE] = feed(ALICE, "甲", [], complete=False)
    now[0] = CUTOFF
    parent = await worker.run_once()
    del feeds[short]
    service.daily_reports.configure([])
    now[0] += timedelta(minutes=15)
    assert await worker.run_once() is None
    paused = service.daily_reports.get()
    assert paused["status"] == "completed_with_warnings"
    assert "next_retry_at" not in paused["sources"][0]
    service.daily_reports.configure([short])
    for delay in (0, 60, 240):
        now[0] += timedelta(minutes=delay)
        assert (await worker.run_once()).id == parent.id
    now[0] += timedelta(hours=1)
    assert await worker.run_once() is None
    assert service.get_job(parent.id).artifacts["daily_retry_at"] is None
    exhausted = service.daily_reports.get()
    assert exhausted["status"] == "completed_with_warnings"
    assert "next_retry_at" not in exhausted["sources"][0]
    recovered = work(33, CUTOFF - timedelta(hours=1))
    feeds[ALICE] = feed(ALICE, "甲", [recovered])
    assert mcp_server.retry_job(parent.id)["status"] == "queued"
    assert (await worker.run_once()).id == parent.id
    assert recovered.canonical_url in service.daily_reports.get()["markdown"]


async def test_daily_conflict_affects_only_one_video(daily):
    service, feeds, now = daily
    conflict, other = (work(i, CUTOFF - timedelta(hours=1)) for i in (41, 42))
    worker = Worker(service)
    owner = service.capture_douyin(
        conflict.canonical_url, options=CaptureOptions(retention=RetentionPolicy.KEEP)
    )
    await worker.run_once()
    service.daily_reports.configure([ALICE])
    now[0] = CUTOFF
    feeds[ALICE] = feed(ALICE, "甲", [conflict, other])
    parent = await worker.run_once()
    assert parent.result["capture_conflicts"] == [conflict.work_id]
    child = await worker.run_once()
    assert parent.result["child_job_ids"] == [child.id] and child.id != owner.id
    report = service.daily_reports.get()
    assert report["status"] == "completed_with_warnings"
    assert all(w.canonical_url in report["markdown"] for w in (conflict, other))
    assert "不同处理选项" in report["markdown"] and "自动转写摘录" in report["markdown"]
    assert service.get_job(owner.id).request.options.retention == RetentionPolicy.KEEP
    await complete_gateway_job(service, owner.id)
    report = service.daily_reports.get()
    assert "不同处理选项" not in report["markdown"] and "[资料笔记]" in report["markdown"]
    assert service.downloader.calls == 2


async def test_automatic_selection_leaves_manual_skip_intact(daily):
    service, feeds, now = daily
    video = work(51, CUTOFF - timedelta(hours=1))
    feeds[ALICE] = feed(ALICE, "甲", [video])
    worker = Worker(service)
    manual = service.capture_douyin_creator(ALICE)
    assert (await worker.run_once()).status == JobStatus.NEEDS_SELECTION
    service.set_creator_work_selection(
        manual.id, CreatorWorkDecision.SKIPPED, work_ids=[video.work_id]
    )
    service.daily_reports.configure([ALICE])
    now[0] = CUTOFF
    auto = await worker.run_once()
    for job, expected in (
        (auto, CreatorWorkDecision.SELECTED), (manual, CreatorWorkDecision.SKIPPED),
    ):
        inventory = service.get_creator_inventory(job.id, decision=expected)
        assert inventory["total"] == inventory["summary"][expected] == 1
        assert inventory["items"][0]["work"]["decision"] == expected
    assert service.confirm_creator_import(manual.id).result["child_job_ids"] == []


def test_pause_then_past_clock_keeps_the_previous_cutoff(daily):
    service, _, now = daily
    reports = service.daily_reports
    now[0] = datetime(2026, 11, 24, 9, tzinfo=UTC)
    reports.configure([ALICE], "18:00")
    window_end = datetime(2026, 11, 24, 10, tzinfo=UTC)
    with service.database.connect() as conn:
        conn.execute(
            "INSERT INTO creator_daily_reports"
            "(day,window_start,window_end,timezone,status,dirty) VALUES (?,?,?,?, 'completed', 0)",
            (
                "2026-11-24",
                (window_end - timedelta(days=1)).isoformat(),
                window_end.isoformat(),
                "Asia/Shanghai",
            ),
        )
    now[0] = datetime(2026, 11, 25, 3, tzinfo=UTC)
    assert not reports.configure([])["enabled"]
    reports.configure([ALICE], "08:00")
    with service.database.connect() as conn:
        row = conn.execute(
            "SELECT window_start, next_run_at FROM creator_daily_schedule"
        ).fetchone()
    assert row["window_start"] == window_end.isoformat()
    assert row["next_run_at"] == datetime(2026, 11, 26, 0, tzinfo=UTC).isoformat()


def test_pause_across_a_skipped_day_does_not_backfill(daily):
    service, _, now = daily
    reports = service.daily_reports
    now[0] = datetime(2026, 11, 23, 9, tzinfo=UTC)
    reports.configure([ALICE], "18:00")
    window_end = datetime(2026, 11, 23, 10, tzinfo=UTC)
    with service.database.connect() as conn:
        conn.execute(
            "INSERT INTO creator_daily_reports"
            "(day,window_start,window_end,timezone,status,dirty) VALUES (?,?,?,?, 'completed', 0)",
            (
                "2026-11-23",
                (window_end - timedelta(days=1)).isoformat(),
                window_end.isoformat(),
                "Asia/Shanghai",
            ),
        )
    now[0] = datetime(2026, 11, 25, 3, tzinfo=UTC)
    assert not reports.configure([])["enabled"]
    reports.configure([ALICE], "08:00")
    with service.database.connect() as conn:
        row = conn.execute(
            "SELECT window_start, next_run_at FROM creator_daily_schedule"
        ).fetchone()
    assert row["next_run_at"] == datetime(2026, 11, 26, 0, tzinfo=UTC).isoformat()
    assert row["window_start"] == datetime(2026, 11, 25, 0, tzinfo=UTC).isoformat()


def test_pause_then_later_clock_keeps_the_previous_cutoff(daily):
    service, _, now = daily
    reports = service.daily_reports
    now[0] = datetime(2026, 11, 25, 0, tzinfo=UTC)
    reports.configure([ALICE], "09:00")
    window_end = datetime(2026, 11, 25, 1, tzinfo=UTC)
    with service.database.connect() as conn:
        conn.execute(
            "INSERT INTO creator_daily_reports"
            "(day,window_start,window_end,timezone,status,dirty) VALUES (?,?,?,?, 'completed', 0)",
            (
                "2026-11-25",
                (window_end - timedelta(days=1)).isoformat(),
                window_end.isoformat(),
                "Asia/Shanghai",
            ),
        )
    now[0] = datetime(2026, 11, 25, 3, tzinfo=UTC)
    assert not reports.configure([])["enabled"]
    reports.configure([ALICE], "18:00")
    with service.database.connect() as conn:
        row = conn.execute(
            "SELECT window_start, next_run_at FROM creator_daily_schedule"
        ).fetchone()
    assert row["window_start"] == window_end.isoformat()
    assert row["next_run_at"] == datetime(2026, 11, 26, 10, tzinfo=UTC).isoformat()


def test_skipped_dst_hour_uses_the_next_valid_minute():
    from zoneinfo import ZoneInfo

    spring = daily_reports._slot(date(2026, 3, 8), "02:30", ZoneInfo("America/New_York"))
    local = spring.astimezone(ZoneInfo("America/New_York"))
    assert (local.hour, local.minute) == (3, 0)
    assert local.utcoffset() == timedelta(hours=-4)
    shanghai = daily_reports._slot(date(2026, 3, 8), "02:30", ZoneInfo("Asia/Shanghai"))
    shanghai_local = shanghai.astimezone(ZoneInfo("Asia/Shanghai"))
    assert (shanghai_local.hour, shanghai_local.minute) == (2, 30)
    fall = daily_reports._slot(date(2026, 11, 1), "01:30", ZoneInfo("America/New_York"))
    fall_local = fall.astimezone(ZoneInfo("America/New_York"))
    assert (fall_local.hour, fall_local.minute) == (1, 30)
    assert fall_local.utcoffset() == timedelta(hours=-4)


async def test_rescheduling_before_first_report_checks_previous_new_cutoff(daily):
    service, feeds, now = daily
    now[0] = CUTOFF + timedelta(hours=3)
    reports = service.daily_reports
    reports.configure([ALICE], "09:00")
    now[0] += timedelta(minutes=1)
    settings = reports.configure([ALICE], "18:00")
    now[0] = datetime.fromisoformat(settings["next_run_at"])
    evening = work(61, now[0] - timedelta(hours=22))
    too_old = work(62, now[0] - timedelta(hours=25))
    feeds[ALICE] = feed(ALICE, "甲", [evening, too_old])
    await Worker(service).run_once()
    result = reports.get()
    assert datetime.fromisoformat(result["window_start"]) == now[0] - timedelta(days=1)
    assert evening.canonical_url in result["markdown"]
    assert too_old.canonical_url not in result["markdown"]

    reports.configure([])
    now[0] += timedelta(days=10, hours=2)
    reports.configure([ALICE], "09:00")
    settings = reports.configure([ALICE], "22:00")
    now[0] = datetime.fromisoformat(settings["next_run_at"])
    reports.tick()
    assert datetime.fromisoformat(reports.get()["window_start"]) == now[0] - timedelta(days=1)


async def test_ocr_preview_stays_pending_until_transcription_finishes(daily, monkeypatch):
    service, feeds, now = daily
    service.daily_reports.configure([ALICE])
    now[0] = CUTOFF
    feeds[ALICE] = feed(ALICE, "甲", [work(71, now[0] - timedelta(hours=1))])
    worker = Worker(service)
    await worker.run_once()
    started, release = asyncio.Event(), asyncio.Event()
    transcribe = service.transcriber.transcribe

    async def slow_transcribe(*args, **kwargs):
        started.set()
        await release.wait()
        return await transcribe(*args, **kwargs)

    monkeypatch.setattr(service.transcriber, "transcribe", slow_transcribe)
    task = asyncio.create_task(worker.run_once())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        preview = service.daily_reports.get()
    finally:
        release.set()
        child = await task
    assert "画面文字" in preview["markdown"] and preview["status"] == "monitoring"
    assert not preview["awaiting_analysis_job_ids"]
    ready = service.daily_reports.get()
    assert ready["status"] == "completed" and ready["awaiting_analysis_job_ids"] == [child.id]
    assert "自动转写摘录" in ready["markdown"]


async def test_trashed_reused_entry_finishes_with_a_warning_and_restores(daily):
    service, feeds, now = daily
    saved, fresh = (work(i, CUTOFF - timedelta(hours=1)) for i in (81, 82))
    worker = Worker(service)
    capture = service.capture_douyin(saved.canonical_url)
    await worker.run_once()
    published = await complete_gateway_job(service, capture.id)
    service.daily_reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [saved, fresh])
    now[0] = CUTOFF
    await worker.run_once()
    trash = service.trash_entry(published.result["entry_id"], confirmed=True)
    child = await worker.run_once()
    await complete_gateway_job(service, child.id)
    missing = service.daily_reports.get()
    assert missing["status"] == "completed_with_warnings"
    assert "资料笔记已不可用" in missing["markdown"] and "正在采集" not in missing["markdown"]
    assert not missing["awaiting_analysis_job_ids"]
    assert [row["entry_id"] for row in missing["topic_candidates"]] == [f"dy-{fresh.work_id}"]
    with pytest.raises(ValueError, match="这期日报"):
        service.create_topic("误选", [published.result["entry_id"]], report_date=CUTOFF.date())
    service.restore_trashed_entry(trash["trash_id"], confirmed=True)
    restored = service.daily_reports.get()
    assert restored["status"] == "completed" and restored["markdown"].count("[资料笔记]") == 2
    assert len(restored["topic_candidates"]) == 2


async def test_delete_daily_import_history_preserves_source_while_other_creator_updates(daily):
    service, feeds, now = daily
    saved, fresh = (work(i, CUTOFF - timedelta(hours=1)) for i in (91, 92))
    worker = Worker(service)
    capture = service.capture_douyin(saved.canonical_url)
    await worker.run_once()
    published = await complete_gateway_job(service, capture.id)
    service.daily_reports.configure([ALICE, BOB])
    feeds.update({ALICE: feed(ALICE, "甲", [saved]), BOB: feed(BOB, "乙", [fresh])})
    now[0] = CUTOFF
    done = await worker.run_once()
    await worker.run_once()
    before = service.daily_reports.get()
    app = create_app(service.config, service=service, start_watcher=False)
    with local_client(app) as client:
        url = f"/api/imports/{done.id}"
        assert client.request("DELETE", url, json={"confirmed": False}).json()["preview"]
        assert client.get(f"/api/jobs/{done.id}").status_code == 200
        response = client.request("DELETE", url, json={"confirmed": True})
        assert response.status_code == 200 and response.json()["executed"]
        assert client.get(f"/api/jobs/{done.id}").status_code == 404
        assert client.get(f"/api/articles/{published.result['entry_id']}").status_code == 200
    assert service.daily_reports.get()["markdown"] == before["markdown"]
    child = await worker.run_once()
    await complete_gateway_job(service, child.id)
    final = service.daily_reports.get()
    assert final["sources"][0] == {"source": ALICE, "job_id": None, "archived_job_id": done.id}
    assert [row["author"] for row in final["topic_candidates"]] == ["甲", "乙"]
    assert final["markdown"].count("[资料笔记]") == 2 and final["status"] == "completed"
    assert all(w.canonical_url in final["markdown"] for w in (saved, fresh))
    with service.database.connect() as conn:
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


async def test_upgrade_preserves_existing_daily_file_and_rechecks_its_state(daily):
    service, feeds, now = daily
    service.daily_reports.configure([ALICE])
    now[0] = CUTOFF
    feeds[ALICE] = feed(ALICE, "甲", [])
    await Worker(service).run_once()
    report = service.daily_reports.get()
    path = service.config.vault_path / report["path"]
    path.write_text(path.read_text() + "\n自己的备注\n")
    with service.database.connect() as conn:
        conn.execute("ALTER TABLE creator_daily_reports DROP COLUMN file_index")
        conn.execute("UPDATE creator_daily_reports SET status='monitoring',dirty=0")
    service.database.initialize()
    refreshed = service.daily_reports.get()
    assert refreshed["status"] == "completed" and refreshed["path"] == report["path"]
    assert path.read_text() == report["markdown"] + "\n自己的备注\n"
    assert refreshed["sources"] == report["sources"]


@pytest.mark.parametrize("still_listed", [False, True])
async def test_rescan_keeps_trashed_reused_entry_in_trash(daily, still_listed):
    service, feeds, now = daily
    reports, worker = service.daily_reports, Worker(service)
    saved = work(101, CUTOFF - timedelta(hours=2))
    original = service.capture_douyin(saved.canonical_url)
    await worker.run_once()
    published = await complete_gateway_job(service, original.id)
    reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [saved], complete=False)
    now[0] = CUTOFF
    scan = await worker.run_once()
    assert not scan.result["child_job_ids"]
    trash = service.trash_entry(published.result["entry_id"], confirmed=True)
    feeds[ALICE] = feed(ALICE, "甲", [saved] if still_listed else [])
    now[0] += timedelta(minutes=15)
    retried = await worker.run_once()
    assert retried.id == scan.id and not retried.result["child_job_ids"]
    assert await worker.run_once() is None and service.downloader.calls == 1
    assert service.database.find_entry_by_video_id(saved.work_id) is None
    missing = reports.get()
    assert missing["status"] == "completed_with_warnings"
    assert "资料笔记已不可用" in missing["markdown"]
    service.restore_trashed_entry(trash["trash_id"], confirmed=True)
    assert "[资料笔记]" in reports.get()["markdown"]


async def test_first_network_failure_retries_the_original_window_after_restart(daily):
    service, feeds, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    now[0] = CUTOFF
    feeds[ALICE] = TimeoutError("主页请求超时")
    failed = await Worker(service).run_once()
    assert failed.status == JobStatus.FAILED and failed.error_code == "creator_scan_network"
    before = reports.get()
    assert before["sources"][0]["next_retry_at"] == (CUTOFF + timedelta(minutes=15)).isoformat()
    assert before["status"] == "monitoring" and "主页请求超时" in before["markdown"]
    original = work(102, CUTOFF - timedelta(minutes=30))
    today = work(103, CUTOFF)
    feeds[ALICE] = feed(ALICE, "甲", [original, today])
    now[0] += timedelta(days=1)
    worker = Worker(service)
    for _ in range(4):
        assert await worker.run_once() is not None
    assert await worker.run_once() is None
    prior, current = reports.get(CUTOFF.date()), reports.get()
    assert prior["status"] == current["status"] == "completed"
    assert (prior["window_start"], prior["window_end"]) == (
        before["window_start"], before["window_end"],
    )
    for report, included, excluded in ((prior, original, today), (current, today, original)):
        assert included.canonical_url in report["markdown"]
        assert excluded.canonical_url not in report["markdown"]


async def test_retry_tick_rechecks_pause_inside_the_write_transaction(daily, monkeypatch):
    service, feeds, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    now[0] = CUTOFF
    feeds[ALICE] = feed(ALICE, "甲", [], complete=False)
    scan = await Worker(service).run_once()
    now[0] += timedelta(minutes=15)
    before_writer, resume = Event(), Event()
    connect = service.database.connect

    class Connection:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            if sql == "BEGIN IMMEDIATE" and not before_writer.is_set():
                before_writer.set()
                assert resume.wait(10)
            return self.conn.execute(sql, *args)

    @contextmanager
    def connections():
        with connect() as conn:
            yield conn if current_thread() is main_thread() else Connection(conn)

    monkeypatch.setattr(service.database, "connect", connections)
    with ThreadPoolExecutor(1) as pool:
        ticking = pool.submit(reports.tick)
        try:
            assert before_writer.wait(10)
            reports.configure([])
        finally:
            resume.set()
        ticking.result(timeout=10)
    assert service.get_job(scan.id).status == scan.status
    assert "daily_retry_count" not in service.get_job(scan.id).artifacts
    assert "next_retry_at" not in reports.get()["sources"][0]
    assert await Worker(service).run_once() is None


async def test_partial_daily_profile_preserves_fields_missing_from_response(daily):
    service, feeds, now = daily
    profile = feed(ALICE, "资料完整的博主", [])
    profile.profile.signature = "历史简介"
    profile.profile.reported_work_count = 98
    feeds[ALICE] = profile
    worker = Worker(service)
    service.capture_douyin_creator(ALICE)
    creator_id = (await worker.run_once()).artifacts["creator_id"]
    service.daily_reports.configure([ALICE])
    now[0] = CUTOFF
    feeds[ALICE] = feed(ALICE, "抖音博主", [], complete=False)
    await worker.run_once()
    stored = service.database.get_creator(creator_id)
    assert (stored.nickname, stored.signature, stored.reported_work_count) == (
        "资料完整的博主", "历史简介", 98,
    )
    assert stored.nickname in service.daily_reports.get()["markdown"]
    changed = feed(ALICE, "新昵称", [])
    changed.profile.signature = ""
    changed.profile.reported_work_count = 0
    feeds[ALICE] = changed
    now[0] += timedelta(minutes=15)
    await worker.run_once()
    stored = service.database.get_creator(creator_id)
    assert (stored.nickname, stored.signature, stored.reported_work_count) == ("新昵称", "", 0)


@pytest.mark.parametrize("archive", [False, True])
async def test_correction_and_reanalysis_refresh_daily_note(daily, archive):
    service, feeds, now = daily
    reports, worker = service.daily_reports, Worker(service)
    saved = work(104, CUTOFF - timedelta(hours=1))
    reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [saved], complete=not archive)
    now[0] = CUTOFF
    scan = await worker.run_once()
    child = await worker.run_once()
    assert "自动转写摘录" in reports.get()["markdown"]
    if archive:
        now[0] += timedelta(minutes=15)
        feeds[ALICE] = TimeoutError("补抓时断网")
        assert (await worker.run_once()).status == JobStatus.FAILED
        app = create_app(service.config, service=service, start_watcher=False)
        with local_client(app) as client:
            response = client.request("DELETE", f"/api/imports/{scan.id}", json={"confirmed": True})
            assert response.status_code == 200
    raw = child.artifacts["transcript_raw"]
    service.submit_transcript_correction(
        child.id, [TranscriptCorrection(id=s["id"], text="本期新校正引文") for s in raw],
        producer="回归测试",
    )
    corrected = reports.get()
    assert "校正稿摘录" in corrected["markdown"] and "本期新校正引文" in corrected["markdown"]
    if archive:
        assert corrected["sources"][0]["archived_job_id"] == scan.id
    else:
        assert corrected["sources"][0]["job_id"] == scan.id
    published = await complete_gateway_job(service, child.id)
    assert "信息源质量比数量重要" in reports.get()["markdown"]
    job = service.reanalyze_entry(published.result["entry_id"], force=True)
    waiting = await worker.run_once()
    assert waiting.id == job.id
    analysis = gateway_analysis(waiting)
    analysis["one_liner"] = "重新分析后核实的新结论"
    await complete_gateway_job(service, job.id, analysis=analysis)
    updated = reports.get()
    assert "重新分析后核实的新结论" in updated["markdown"]
    assert (service.config.vault_path / updated["path"]).read_text() == updated["markdown"]


async def test_report_ready_event_routes_once_when_another_conversation_owns_capture(daily):
    service, feeds, now = daily
    reports, worker = service.daily_reports, Worker(service)
    saved = work(105, CUTOFF - timedelta(hours=1))
    owner = GatewayContext(gateway="agent", conversation_id="作品分析")
    subscriber = GatewayContext(gateway="agent", conversation_id="日报订阅")
    next_subscriber = GatewayContext(gateway="agent", conversation_id="新订阅会话")
    child = service.capture_douyin(saved.canonical_url, gateway_context=owner)
    await worker.run_once()
    reports.configure([ALICE], gateway_context=subscriber)
    feeds[ALICE] = feed(ALICE, "甲", [saved])
    now[0] = CUTOFF
    reports.tick()
    reports.configure([ALICE], gateway_context=next_subscriber)
    scan = await worker.run_once()
    assert scan.result["child_job_ids"] == [child.id]
    assert reports.get()["awaiting_analysis_job_ids"] == [child.id]

    def ready_events():
        return [event for event in service.list_job_events(unacknowledged_only=False)
                if event.result.get("event_type") == "creator_daily_report_ready"]

    event, = ready_events()
    assert event.gateway_context == subscriber and event.job_id not in {child.id, scan.id}
    assert event.result["path"] == reports.get()["path"]
    assert event.result["report_date"] == CUTOFF.date().isoformat()
    assert mcp_server.get_job(event.job_id, gateway_protocol=2)["result"]["event_type"] == (
        "creator_daily_report_ready"
    )
    assert service.get_job(child.id).request.gateway_context == owner
    assert service.acknowledge_job_event(event.id).acknowledged_at is not None
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: reports.tick(), range(2)))
    await complete_gateway_job(service, child.id)
    assert "[资料笔记]" in reports.get()["markdown"] and len(ready_events()) == 1
    now[0] += timedelta(days=1)
    await worker.run_once()
    assert [e.result["report_date"] for e in ready_events()] == [
        CUTOFF.date().isoformat(), now[0].date().isoformat(),
    ]
    assert [e.gateway_context for e in ready_events()] == [subscriber, next_subscriber]
    assert any(e.result.get("event_type") == "creator_daily_scan_status"
               for e in service.list_job_events(unacknowledged_only=False))
    assert service.downloader.calls == 1


async def test_upgrade_recovers_reused_entries_and_unnotified_ready_report(daily):
    service, feeds, now = daily
    reports, worker = service.daily_reports, Worker(service)
    saved, active = (work(i, CUTOFF - timedelta(hours=1)) for i in (106, 107))
    capture = service.capture_douyin(saved.canonical_url)
    await worker.run_once()
    await complete_gateway_job(service, capture.id)
    child = service.capture_douyin(
        active.canonical_url, gateway_context=GatewayContext(gateway="other", conversation_id="1"),
    )
    await worker.run_once()
    subscriber = GatewayContext(gateway="subscriber", conversation_id="2")
    reports.configure([ALICE], gateway_context=subscriber)
    feeds[ALICE] = feed(ALICE, "甲", [saved, active])
    now[0] = CUTOFF
    scan = await worker.run_once()
    original = reports.get()
    assert original["status"] == "completed" and scan.result["child_job_ids"] == [child.id]
    with service.database.connect() as conn:
        # Reproduce the older schema, which had no per-report delivery or per-item reuse receipt.
        conn.execute("DROP TABLE creator_daily_deliveries")
        conn.execute("DROP TABLE creator_daily_reused_entries")
        conn.execute("DELETE FROM jobs_v17 WHERE kind='creator_daily_report'")
    service.database.initialize()
    assert reports.get() == original
    with service.database.connect() as conn:
        rows = conn.execute("SELECT job_id,work_id FROM creator_daily_reused_entries").fetchall()
        assert [tuple(r) for r in rows] == [(scan.id, saved.work_id)]
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    service.database.initialize()
    reports.tick()
    deliveries = [e for e in service.list_job_events(unacknowledged_only=False)
                  if e.result.get("event_type") == "creator_daily_report_ready"]
    assert len(deliveries) == 1 and deliveries[0].gateway_context == subscriber


async def test_deleting_failed_scan_in_task_center_refreshes_report(daily):
    service, feeds, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    feeds[ALICE] = TimeoutError("临时断网")
    now[0] = CUTOFF
    scan = await Worker(service).run_once()
    assert reports.get()["status"] == "monitoring" and "计划于" in reports.get()["markdown"]
    app = create_app(service.config, service=service, start_watcher=False)
    with local_client(app) as client:
        assert client.delete(f"/api/jobs/{scan.id}").status_code == 200
    after = reports.get()
    assert after["status"] == "completed_with_warnings" and "计划于" not in after["markdown"]
    assert "next_retry_at" not in after["sources"][0]
    now[0] += timedelta(minutes=30)
    assert await Worker(service).run_once() is None


@pytest.mark.parametrize("interleaving", [
    "append_before_move", "replace_before_move", "at_install", "after_install",
])
async def test_concurrent_editor_save_preserves_annotation_and_report_path(
    daily, monkeypatch, interleaving,
):
    service, feeds, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [])
    now[0] = CUTOFF
    reports.tick()
    path = service.config.vault_path / reports.get()["path"]
    old = path.read_bytes()
    annotation = "\r\n我在 Obsidian 中刚写的批注。\r\n".encode()
    saved = False
    rename, link = Path.rename, daily_report_file._install

    def editor_save():
        nonlocal saved
        saved = True
        if interleaving == "append_before_move":
            with path.open("ab") as handle:
                handle.write(annotation)
        else:
            temp = path.with_suffix(".tmp")
            temp.write_bytes(old + annotation)
            temp.replace(path)

    def move(source, dest):
        if not saved and source == path and dest.name == "prior" and interleaving.endswith("move"):
            editor_save()
        return rename(source, dest)

    def install(source, dest, *args, **kwargs):
        if not saved and dest == path and interleaving == "at_install":
            editor_save()
        result = link(source, dest, *args, **kwargs)
        if not saved and dest == path and interleaving == "after_install":
            editor_save()
        return result

    monkeypatch.setattr(Path, "rename", move)
    monkeypatch.setattr(daily_report_file, "_install", install)
    await Worker(service).run_once()
    updated = reports.get()
    assert saved and updated["status"] == "completed"
    assert "本期没有发布新视频" in updated["markdown"]
    assert list(path.parent.glob("*.md")) == [path]
    assert path.read_bytes() == updated["markdown"].encode() + annotation


@pytest.mark.parametrize("atomic_save", [False, True])
def test_write_error_rollback_keeps_new_editor_changes(daily, monkeypatch, atomic_save):
    service, _, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    now[0] = CUTOFF
    write = service.vault.write_creator_daily_report
    annotation = "\n更新出错时的批注\r\n".encode()

    def interrupted(*args, **kwargs):
        path, _ = write(*args, **kwargs)
        if atomic_save:
            temp = path.with_suffix(".tmp")
            temp.write_bytes(path.read_bytes() + annotation)
            temp.replace(path)
        else:
            with path.open("ab") as handle:
                handle.write(annotation)
        raise OSError("编辑器保存后中断")

    monkeypatch.setattr(service.vault, "write_creator_daily_report", interrupted)
    with pytest.raises(OSError, match="编辑器保存后中断"):
        reports.tick()
    monkeypatch.setattr(service.vault, "write_creator_daily_report", write)
    report = reports.get()
    path = service.config.vault_path / report["path"]
    assert path.read_bytes() == report["markdown"].encode() + annotation
    assert list(path.parent.glob("*.md")) == [path]


@pytest.mark.parametrize("stage", [
    "after_link", "after_link_atomic_save", "after_write", "foreign_identical", "during_update",
    "before_update_link", "during_portable_copy", "after_portable_copy",
    "portable_editor_first", "portable_editor_update", "after_portable_open",
    "after_portable_open_update", "foreign_empty_portable",
])
def test_process_exit_during_publication_resumes_without_extra_daily_note(daily, stage):
    service, _, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    now[0] = CUTOFF
    path = service.config.vault_path / service.vault.creator_daily_report_path(CUTOFF.date())
    annotation = b"\r\nMy annotation.\r\n"
    updating = stage in {"during_update", "before_update_link", "portable_editor_update",
                         "after_portable_open_update"}
    if updating:
        reports.tick()
        with path.open("ab") as handle:
            handle.write(annotation)
        source = reports.get()["sources"][0]
        service.database.update_job(source["job_id"], status=JobStatus.FAILED, error_message="中断")
    script = """
import os
import sys
from pathlib import Path
from tests.conftest import config, service, FakeReminderAdapter
from tests.test_creator_daily_reports import CUTOFF
instance = service.__wrapped__(config.__wrapped__(Path(sys.argv[1])), FakeReminderAdapter())
stage = sys.argv[2]
from douyin_wiki import daily_report_file
if "portable" in stage:
    import errno
    from types import SimpleNamespace
    daily_report_file.ctypes.CDLL = lambda *a, **kw: SimpleNamespace()
    def unsupported_link(*args, **kwargs):
        raise OSError(errno.ENOTSUP, "no hard links")
    os.link = unsupported_link
if stage.startswith("after_portable_open") or stage == "foreign_empty_portable":
    original_open = os.open
    relative = instance.vault.creator_daily_report_path(CUTOFF.date())
    report_path = instance.config.vault_path / relative
    def exit_at_exclusive_open(path, flags, mode=0o777, *, dir_fd=None):
        if Path(path) == report_path and flags & os.O_EXCL:
            if stage == "foreign_empty_portable":
                mode = 0o644
            original_open(path, flags, mode, dir_fd=dir_fd)
            os._exit(73)
        return original_open(path, flags, mode, dir_fd=dir_fd)
    os.open = exit_at_exclusive_open
if stage == "during_portable_copy":
    def crash_in_copy(source, dest, *args, **kwargs):
        dest.write(source.read(19))
        dest.flush()
        os.fsync(dest.fileno())
        os._exit(73)
    daily_report_file.shutil.copyfileobj = crash_in_copy
if stage.startswith("portable_editor_"):
    copy = daily_report_file.shutil.copyfileobj
    def exit_after_both_saves(source, dest, *args, **kwargs):
        prior = Path(source.name).with_name("prior")
        cached = prior.read_bytes() if prior.exists() else b""
        with open(dest.name, "r+b", buffering=0) as editor:
            editor.write(cached + b"Editor's saved bytes.")
            os.fsync(editor.fileno())
        copy(source, dest, *args, **kwargs)
        dest.flush()
        os.fsync(dest.fileno())
        os._exit(73)
    daily_report_file.shutil.copyfileobj = exit_after_both_saves
link = daily_report_file._install
def crash_at_link(source, target, *args, **kwargs):
    if Path(source).name == "output":
        if stage == "foreign_identical":
            # A separate inode at the same name, even with identical generated text.
            Path(target).write_bytes(Path(source).read_bytes())
            os._exit(73)
        if stage == "before_update_link":
            os._exit(73)
        if stage in {"after_link", "after_link_atomic_save", "after_portable_copy"}:
            link(source, target, *args, **kwargs)
            os._exit(73)
    return link(source, target, *args, **kwargs)
daily_report_file._install = crash_at_link
write = instance.vault.write_creator_daily_report
def crash_after_write(*args, **kwargs):
    write(*args, **kwargs)
    os._exit(73)
instance.vault.write_creator_daily_report = crash_after_write
instance.daily_reports.tick(CUTOFF)
"""
    child = subprocess.run(
        [sys.executable, "-B", "-c", script, str(service.config.vault_path.parent), stage],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert child.returncode == 73, child.stderr
    if stage == "during_portable_copy":
        assert len(path.read_bytes()) == 19
    if stage.startswith("after_portable_open") or stage == "foreign_empty_portable":
        assert path.stat().st_size == 0
    if stage in {"after_write", "after_link", "after_link_atomic_save", "after_portable_copy"}:
        if stage != "after_link":
            temp = path.with_suffix(".tmp")
            temp.write_bytes(path.read_bytes() + annotation)
            temp.replace(path)
        else:
            with path.open("ab") as handle:
                handle.write(annotation)
    report = reports.get()
    managed = service.config.vault_path / report["path"]
    if stage in {"foreign_identical", "foreign_empty_portable"}:
        assert managed != path
        assert managed.read_bytes() == report["markdown"].encode()
        assert path.read_bytes() == (managed.read_bytes() if stage == "foreign_identical" else b"")
        assert len(list(path.parent.glob("*.md"))) == 2
    else:
        assert managed == path
        expected = report["markdown"].encode()
        if stage == "portable_editor_first":
            expected = b"Editor's saved bytes." + expected
        elif stage == "portable_editor_update":
            expected += annotation + b"Editor's saved bytes."
        elif stage not in {"during_portable_copy", "after_portable_open"}:
            expected += annotation
        assert path.read_bytes() == expected
        assert list(path.parent.glob("*.md")) == [path]
    assert report["status"] == ("completed_with_warnings" if updating else "monitoring")
    assert len(service.database.list_jobs()) == 1
    assert not list((service.config.vault_path / ".douyin-wiki/daily-publications").iterdir())


@pytest.mark.parametrize("when", ["open_handle", "before_commit", "after_commit_restart"])
async def test_editor_late_save_updates_one_ready_note(daily, monkeypatch, when):
    service, feeds, now = daily
    reports = service.daily_reports
    reports.configure([ALICE], gateway_context=GatewayContext(gateway="g", conversation_id="owner"))
    feeds[ALICE] = feed(ALICE, "甲", [])
    now[0] = CUTOFF
    reports.tick()
    path = service.config.vault_path / reports.get()["path"]
    old = path.read_bytes()
    annotation = b"\r\nLate editor annotation.\r\n"

    def save_cached():
        editor = path.with_suffix(".tmp")
        editor.write_bytes(old + annotation)
        editor.replace(path)

    notify = reports._notify_ready
    calls = []

    def save_before_commit(*args):
        notify(*args)
        if not calls:
            calls.append(True)
            save_cached()

    with path.open("ab", buffering=0) as handle:
        if when == "before_commit":
            monkeypatch.setattr(reports, "_notify_ready", save_before_commit)
        await Worker(service).run_once()
        if when == "open_handle":
            handle.write(annotation)
            os.fsync(handle.fileno())
        elif when == "after_commit_restart":
            save_cached()
        reports = daily_reports.CreatorDailyReports(service)
        reports.tick()
        result = reports.get()
    assert result["status"] == "completed" and "本期没有发布新视频" in result["markdown"]
    assert path.read_bytes() == result["markdown"].encode() + annotation
    assert list(path.parent.glob("*.md")) == [path]
    events = service.list_job_events(unacknowledged_only=False)
    assert sum(e.result.get("event_type") == "creator_daily_report_ready" for e in events) == 1


@pytest.mark.parametrize("when", ["at_install", "after_install", "after_commit_restart"])
async def test_two_acknowledged_editor_saves_remain_visible(daily, monkeypatch, when):
    service, feeds, now = daily
    reports = service.daily_reports
    reports.configure([ALICE], gateway_context=GatewayContext(gateway="g", conversation_id="owner"))
    now[0] = CUTOFF
    reports.tick()
    path = service.config.vault_path / reports.get()["path"]
    first = path.read_bytes()
    a, b = b"\nEditor A saved.\n", b"\nEditor B saved.\n"
    path.write_bytes(first + a)
    assert path.read_bytes().endswith(a)
    saved = False
    original_install = daily_report_file._install

    def save_cached_edition():
        nonlocal saved
        editor = path.with_suffix(".editor")
        editor.write_bytes(first + b)
        editor.replace(path)
        assert path.read_bytes().endswith(b)
        saved = True

    def during_install(source, dest, *args, **kwargs):
        collide = not saved and dest == path and source.name == "output"
        if collide and when == "at_install":
            save_cached_edition()
        result = original_install(source, dest, *args, **kwargs)
        if collide and when == "after_install":
            save_cached_edition()
        return result

    feeds[ALICE] = feed(ALICE, "甲", [])
    monkeypatch.setattr(daily_report_file, "_install", during_install)
    await Worker(service).run_once()
    if when == "after_commit_restart":
        save_cached_edition()
    reports = daily_reports.CreatorDailyReports(service)
    for _ in range(2):
        result = reports.get()
        assert saved and result["status"] == "completed"
        assert result["markdown"].encode() in path.read_bytes() and b in path.read_bytes()
        visible = [p.read_bytes() for p in path.parent.glob("*.md")]
        assert sum(a in note for note in visible) == 1
        assert sum(b in note for note in visible) == 1
    assert sum(event.result.get("event_type") == "creator_daily_report_ready"
               for event in service.list_job_events()) == 1


async def test_late_annotation_is_not_deduplicated_as_a_substring(daily):
    service, feeds, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    now[0] = CUTOFF
    reports.tick()
    path = service.config.vault_path / reports.get()["path"]
    feeds[ALICE] = feed(ALICE, "甲", [])
    with path.open("ab", buffering=0) as old_editor:
        await Worker(service).run_once()
        with path.open("ab") as editor:
            editor.write(b"redraft\n")
        old_editor.write(b"draft\n")
    for _ in range(2):
        report = daily_reports.CreatorDailyReports(service).get()
        assert path.read_bytes() == report["markdown"].encode() + b"redraft\ndraft\n"


@pytest.mark.parametrize("legacy", [False, True])
def test_idle_daily_revision_check_reads_one_summary_and_still_finds_old_edit(
    daily, monkeypatch, legacy,
):
    service, _, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    now[0] = CUTOFF
    reports.tick()
    first = reports.get()
    path = service.config.vault_path / first["path"]
    publication = daily_report_file.DailyReportPublication(service.vault, CUTOFF.date())
    with path.open("ab", buffering=0) as old_editor:
        for version in range(40):
            service.database.update_job(
                first["sources"][0]["job_id"], error_message=f"遇到第 {version} 个错误",
                status=JobStatus.MONITORING if version % 2 else JobStatus.FAILED,
            )
            reports.get()
        assert len(list(publication.revisions.glob("0/*/note"))) == 40
        if legacy:
            (publication.revisions / "0" / "stamps.json").unlink(missing_ok=True)
            daily_reports.CreatorDailyReports(service).get()
        reads = []
        read_bytes = Path.read_bytes

        def count_reads(file):
            if publication.revisions in file.parents:
                reads.append(file.name)
            return read_bytes(file)

        with monkeypatch.context() as counter:
            counter.setattr(Path, "read_bytes", count_reads)
            daily_reports.CreatorDailyReports(service).get()
        assert reads == ["stamps.json"]
        annotation = b"\nSaved from a much older revision.\n"
        old_editor.write(annotation)
    latest = daily_reports.CreatorDailyReports(service).get()
    assert path.read_bytes() == latest["markdown"].encode() + annotation


@pytest.mark.parametrize("purged", [False, True])
async def test_first_discovery_after_trash_does_not_reimport(daily, purged):
    service, feeds, now = daily
    reports, worker = service.daily_reports, Worker(service)
    saved = work(122, CUTOFF - timedelta(hours=1))
    capture = service.capture_douyin(saved.canonical_url)
    await worker.run_once()
    entry = await complete_gateway_job(service, capture.id)
    reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [], complete=False)
    now[0] = CUTOFF
    scan = await worker.run_once()
    trash = service.trash_entry(entry.result["entry_id"], confirmed=True)
    if purged:
        service.permanently_delete_trashed_entry(trash["trash_id"], confirmed=True)
    feeds[ALICE] = feed(ALICE, "甲", [saved])
    now[0] += timedelta(minutes=15)
    retry = await worker.run_once()
    assert retry.id == scan.id and not retry.result["child_job_ids"]
    assert await worker.run_once() is None and service.downloader.calls == 1
    assert "资料笔记已不可用" in reports.get()["markdown"]
    if not purged:
        service.restore_trashed_entry(trash["trash_id"], confirmed=True)
        assert "[资料笔记]" in reports.get()["markdown"]


class ReportProfilePage:
    """Deliver profile and post responses independently, as the browser does."""
    url = ALICE

    def __init__(self, pages, *, profile=None, delayed=False, scroll_error=None):
        self.pages = iter(pages)
        self.profile = profile
        self.delayed = delayed
        self.scroll_error = scroll_error
        self.gate = asyncio.Event()

    def on(self, event, callback):
        self.receive = callback

    async def emit(self, route, data, *, wait=False):
        async def json_body():
            if wait:
                await self.gate.wait()
            return data
        await self.receive(SimpleNamespace(
            url="https://www.douyin.com/" + route, headers={"content-type": "application/json"},
            json=json_body,
        ))

    async def goto(self, *_args, **_kwargs):
        if self.profile is not None:
            if self.delayed:
                task = asyncio.create_task(self.emit("user/profile/", self.profile, wait=True))
                asyncio.get_running_loop().call_later(0.02, self.gate.set)
                self.pending = task
            else:
                await self.emit("user/profile/", self.profile)
        await self.next_page()
        return SimpleNamespace(status=200)

    async def next_page(self):
        page = next(self.pages, None)
        if page:
            cursor, data = page
            await self.emit(f"aweme/post/?sec_user_id=creator-alice&max_cursor={cursor}", data)

    def locator(self, _):
        return self

    async def inner_text(self, **_kwargs):
        return "作品"

    async def evaluate(self, _):
        if self.scroll_error:
            raise self.scroll_error
        await self.next_page()

    async def wait_for_timeout(self, _):
        await asyncio.sleep(0)

    async def title(self):
        return "甲的抖音 - 抖音"


def video_post(work_id, **fields):
    return {"aweme_id": work_id, "author": {"sec_uid": "creator-alice"},
            "video": {"duration": 2000}, "create_time": int(CUTOFF.timestamp()) - 8, **fields}


def serve_pages(service, pages):
    adapter = DouyinCreatorAdapter(service.config.media, service.config.work_dir, DirectResolver())

    async def inventory(url, folder, *, published_since):
        return await adapter._inventory_profile(
            None, next(pages), url, original_url=url, target_dir=folder,
            published_since=published_since,
        )
    service.creator_adapter = SimpleNamespace(inventory=inventory)


@pytest.mark.parametrize("delayed", [True, False])
async def test_empty_post_page_waits_for_known_profile_count(daily, delayed):
    service, _, now = daily
    page = ReportProfilePage([(0, {"has_more": 0, "aweme_list": []})],
                             profile={"user": {"sec_uid": "creator-alice", "aweme_count": 8}},
                             delayed=delayed)
    serve_pages(service, iter([page]))
    service.daily_reports.configure([ALICE])
    now[0] = CUTOFF
    await Worker(service).run_once()
    report = service.daily_reports.get()
    assert "主页显示 8 条作品，实际取得 0 条" in report["markdown"]
    assert report["sources"][0]["next_retry_at"] and "本期没有发布新视频" not in report["markdown"]


async def test_scroll_timeout_keeps_confirmed_video_across_empty_rescan(daily):
    service, _, now = daily
    item = work(123, CUTOFF - timedelta(hours=1))
    page = ReportProfilePage([(0, {"has_more": 1, "max_cursor": 9,
                                   "aweme_list": [video_post(item.work_id)]})],
                             scroll_error=TimeoutError("page 2"))
    empty = ReportProfilePage([(0, {"has_more": 0, "aweme_list": []})],
                              profile={"user": {"sec_uid": "creator-alice", "aweme_count": 0}})
    serve_pages(service, iter([page, empty]))
    reports, worker = service.daily_reports, Worker(service)
    reports.configure([ALICE])
    now[0] = CUTOFF
    scan = await worker.run_once()
    assert scan.artifacts["inventory_partial"] and len(scan.result["child_job_ids"]) == 1
    await worker.run_once()
    now[0] += timedelta(minutes=15)
    retry = await worker.run_once()
    assert retry.result["child_job_ids"] == scan.result["child_job_ids"]
    assert item.canonical_url in reports.get()["markdown"] and service.downloader.calls == 1


@pytest.mark.parametrize("claimed", [False, True])
async def test_pause_revokes_queued_auto_retry_but_allows_manual(daily, claimed):
    service, feeds, now = daily
    reports, worker = service.daily_reports, Worker(service)
    reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [], complete=False)
    now[0] = CUTOFF
    scan = await worker.run_once()
    now[0] += timedelta(minutes=15)
    reports.tick()
    assert service.database.get_job(scan.id).status == JobStatus.QUEUED
    if claimed:
        assert service.database.claim_next_job(worker_id="old-worker").id == scan.id
    reports.configure([])
    assert service.database.get_job(scan.id).status == scan.status
    feeds[ALICE] = feed(ALICE, "甲", [work(125, CUTOFF - timedelta(minutes=3))])
    assert await worker.run_once() is None
    assert "next_retry_at" not in reports.get()["sources"][0]
    service.retry_job(scan.id)
    manual = await worker.run_once()
    assert len(manual.result["child_job_ids"]) == 1


async def test_manual_daily_retry_after_auto_retry_requires_login_and_pause(daily):
    service, feeds, now = daily
    reports, worker = service.daily_reports, Worker(service)
    item = work(126, CUTOFF - timedelta(minutes=3))
    reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [], complete=False)
    now[0] = CUTOFF
    first = await worker.run_once()
    now[0] += timedelta(minutes=15)
    feeds[ALICE] = BrowserAuthRequiredError("请重新登录")
    unauthorized = await worker.run_once()
    assert unauthorized.id == first.id and unauthorized.status == JobStatus.NEEDS_AUTH
    reports.configure([])
    feeds[ALICE] = feed(ALICE, "甲", [item])
    service.retry_job(first.id)
    manual = await worker.run_once()
    assert manual.id == first.id and len(manual.result["child_job_ids"]) == 1
    assert manual.artifacts["window_end"] == first.artifacts["window_end"]
    assert item.canonical_url in reports.get()["markdown"]


async def test_second_page_completes_date_of_pinned_duplicate(daily):
    service, _, now = daily
    item = work(126, CUTOFF - timedelta(minutes=5))
    page = ReportProfilePage([
        (0, {"has_more": 1, "max_cursor": 7, "aweme_list": [
            video_post(item.work_id, is_top=1, create_time=0),
        ]}),
        (7, {"has_more": 0, "aweme_list": [video_post(item.work_id)]}),
    ])
    serve_pages(service, iter([page]))
    service.daily_reports.configure([ALICE])
    now[0] = CUTOFF
    worker = Worker(service)
    job = await worker.run_once()
    assert not job.artifacts["inventory_partial"] and len(job.result["child_job_ids"]) == 1
    await worker.run_once()
    assert item.canonical_url in service.daily_reports.get()["markdown"]
    assert service.downloader.calls == 1


@pytest.mark.parametrize("reverse", [True, False])
async def test_placeholder_uid_does_not_mask_numeric_author(daily, reverse):
    service, _, now = daily
    item = work(127, CUTOFF - timedelta(minutes=5))
    candidates = [{"sec_uid": "creator-alice", "uid": uid} for uid in ("unknown", "321")]
    if reverse:
        candidates.reverse()
    page = ReportProfilePage([(0, {"has_more": 0, "aweme_list": [
        video_post(item.work_id, author={"uid": "321"}),
    ]})], profile={"profiles": candidates})
    serve_pages(service, iter([page]))
    service.daily_reports.configure([ALICE])
    now[0] = CUTOFF
    scan = await Worker(service).run_once()
    assert len(scan.result["child_job_ids"]) == 1 and not scan.artifacts["inventory_partial"]


@pytest.mark.parametrize("images", ["[]", [{}], [{"uri": "photo/one"}]])
def test_untrusted_images_or_contradictory_video_route_cannot_prove_coverage(images):
    post = video_post("1234", video={}, images=images, share_url="https://www.douyin.com/video/1234")
    assert _daily_post_page({"has_more": 0, "aweme_list": [post]},
                            "creator-alice", "creator-alice") == ([], None)


@pytest.mark.parametrize("fields", [
    {"images": [{}], "video": {}},
    {"video": {"unrelated": 1}},
    {"aweme_type": 999, "video": {}, "cover": "https://example.invalid/cover"},
    {"video": {"cover": "https://example.invalid/video-cover", "duration": float("inf")}},
])
def test_empty_media_objects_do_not_identify_work_type(fields):
    post = video_post("1234", **fields)
    assert _daily_post_page(
        {"has_more": 0, "aweme_list": [post]}, "creator-alice", "creator-alice",
    ) == ([], None)


async def test_cover_only_post_stays_unverified_and_queues_no_video(daily):
    service, _, now = daily
    item = work(127, CUTOFF - timedelta(minutes=4))
    post = video_post(item.work_id, video={}, aweme_type=999,
                      cover={"url_list": ["https://example.invalid/cover"]})
    serve_pages(service, iter([ReportProfilePage([(0, {"has_more": 0, "aweme_list": [post]})])]))
    service.daily_reports.configure([ALICE])
    now[0] = CUTOFF
    scan = await Worker(service).run_once()
    report = service.daily_reports.get()
    assert scan.artifacts["inventory_partial"] and not scan.result["child_job_ids"]
    assert "next_retry_at" in report["sources"][0]
    assert item.canonical_url not in report["markdown"]
    assert "本期没有发布新视频" not in report["markdown"]


@pytest.mark.parametrize("status", [429, 503])
async def test_temporary_shortlink_http_error_retries_same_window(daily, status):
    import httpx

    from douyin_wiki.adapters.share import DouyinShareResolver

    service, _, now = daily
    short = "https://v.douyin.com/temporary/"
    resolver = DouyinShareResolver(transport=httpx.MockTransport(lambda _: httpx.Response(status)))
    service.creator_adapter = DouyinCreatorAdapter(service.config.media, service.config.work_dir,
                                                  resolver)
    service.daily_reports.configure([short])
    now[0] = CUTOFF
    job = await Worker(service).run_once()
    assert job.error_code == "creator_scan_network"
    assert service.daily_reports.get()["sources"][0]["next_retry_at"]
    now[0] += timedelta(minutes=15)
    service.daily_reports.tick()
    assert service.database.get_job(job.id).artifacts["window_end"] == CUTOFF.isoformat()
    assert service.database.get_job(job.id).status == JobStatus.QUEUED


async def test_daily_login_retry_reports_the_new_network_failure(daily):
    service, feeds, now = daily
    service.daily_reports.configure(
        [ALICE], gateway_context=GatewayContext(gateway="g", conversation_id="r"),
    )
    feeds[ALICE] = BrowserAuthRequiredError("需要登录")
    now[0] = CUTOFF
    worker = Worker(service)
    auth = await worker.run_once()
    assert auth.status == JobStatus.NEEDS_AUTH and auth.result["auth_scope"] == "creator"
    service.acknowledge_job_event(service.list_job_events()[-1].id)
    queued = service.retry_job(auth.id)
    feeds[ALICE] = TimeoutError("主页连接超时")
    failed = await worker.run_once()
    assert failed.id == auth.id and failed.error_code == "creator_scan_network"
    assert failed.error_message == "主页连接超时"
    event = next(event for event in service.list_job_events() if event.job_id == auth.id)
    assert event.status == JobStatus.FAILED and event.result.get("reason") == "creator_scan_network"
    for result in (queued.result, service.get_job(auth.id).result, event.result):
        assert "auth_scope" not in result and "next_command" not in result
    assert service.daily_reports.get()["sources"][0]["next_retry_at"]


async def test_profile_api_login_error_pauses_for_auth_without_retry(daily):
    service, _, now = daily
    page = ReportProfilePage([(0, {"status_code": 2483, "status_msg": "请重新登录"})])
    serve_pages(service, iter([page]))
    service.daily_reports.configure([ALICE])
    now[0] = CUTOFF
    scan = await Worker(service).run_once()
    assert scan.status == JobStatus.NEEDS_AUTH and scan.result["auth_scope"] == "creator"
    assert "next_retry_at" not in service.daily_reports.get()["sources"][0]


@pytest.mark.parametrize("exclusive_rename", [True, False])
async def test_writable_vault_without_hard_links_preserves_user_files(daily, monkeypatch,
                                                                    exclusive_rename):
    import errno

    def unsupported(*_args, **_kwargs):
        raise OSError(errno.ENOTSUP, "no hard links")

    monkeypatch.setattr(os, "link", unsupported)
    if not exclusive_rename:
        monkeypatch.setattr(daily_report_file.ctypes, "CDLL", lambda *a, **kw: SimpleNamespace())
    service, feeds, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    path = service.config.vault_path / service.vault.creator_daily_report_path(CUTOFF.date())
    path.parent.mkdir(parents=True)
    path.write_text("已有的同名笔记")
    now[0] = CUTOFF
    reports.tick()
    managed = service.config.vault_path / reports.get()["path"]
    assert managed != path
    with managed.open("a") as editor:
        editor.write("批注")
    feeds[ALICE] = feed(ALICE, "甲", [])
    await Worker(service).run_once()
    assert managed.read_text() == reports.get()["markdown"] + "批注"
    assert path.read_text() == "已有的同名笔记"


async def test_refresh_cost_depends_on_changed_creators_and_children(daily, monkeypatch):
    service, feeds, now = daily
    reports, worker = service.daily_reports, Worker(service)
    reports.configure([ALICE, BOB])
    now[0] = CUTOFF
    feeds[ALICE] = feed(ALICE, "甲", [])
    feeds[BOB] = feed(BOB, "乙", [])
    from unittest.mock import Mock

    rebuild = Mock(wraps=service.vault.rebuild_index)
    listing = Mock(wraps=service.database.list_entries)
    monkeypatch.setattr(service.vault, "rebuild_index", rebuild)
    monkeypatch.setattr(service.database, "list_entries", listing)
    await worker.run_once()
    await worker.run_once()
    assert rebuild.call_count == 1
    rebuild.reset_mock()
    listing.reset_mock()
    now[0] += timedelta(days=1)
    await worker.run_once()
    await worker.run_once()
    assert not listing.called and not rebuild.called
    now[0] += timedelta(days=1)
    feeds[ALICE] = feed(ALICE, "甲", [work(130, now[0] - timedelta(hours=1))])
    parent = await worker.run_once()
    await worker.run_once()
    await worker.run_once()
    await worker.run_once()
    assert service.database.get_job(parent.id).status == JobStatus.MONITORING
    before = service.database.get_job(parent.id).updated_at
    for _ in range(2):
        assert await worker.run_once() is None
        assert service.database.get_job(parent.id).updated_at == before


@pytest.mark.parametrize("lock_name", ["entry_operations_locked", "locked"])
async def test_poll_defers_publication_while_vault_is_locked(daily, monkeypatch, lock_name):
    service, _, now = daily
    reports, worker = service.daily_reports, Worker(service)
    ordinary = service.capture_douyin(work(129, CUTOFF).canonical_url)
    started = []

    async def process(job):
        started.append(job.id)
        return job

    monkeypatch.setattr(worker, "_process_with_heartbeat", process)
    reports.configure([ALICE])
    now[0] = CUTOFF
    with getattr(service.vault, lock_name)():
        await asyncio.wait_for(worker.run_once(), timeout=1)
        assert started == [ordinary.id]
    with service.database.connect() as conn:
        assert conn.execute("SELECT dirty FROM creator_daily_reports").fetchone()[0] == 1
    await worker._check_daily_reports()
    assert (service.config.vault_path / reports.get()["path"]).is_file()


async def test_daily_creator_documents_retry_after_restart_without_another_profile_change(
    daily, monkeypatch,
):
    service, feeds, now = daily
    service.daily_reports.configure([ALICE])
    worker = Worker(service)
    feeds[ALICE] = feed(ALICE, "之前的名字", [])
    now[0] = CUTOFF
    await worker.run_once()
    creator, = service.database.list_creators()
    folder = service.config.vault_path / creator.folder_path
    root = service.config.vault_path / "index.md"
    assert "之前的名字" in (folder / "index.md").read_text()
    assert "之前的名字" in root.read_text()

    def disk_unavailable(*args, **kwargs):
        raise OSError("cannot write creator documents")

    now[0] += timedelta(days=1)
    feeds[ALICE] = feed(ALICE, "现在的名字", [])
    with monkeypatch.context() as broken:
        broken.setattr(service.vault, "write_creator", disk_unavailable)
        await worker.run_once()
    assert service.database.get_creator(creator.id).nickname == "现在的名字"
    assert "之前的名字" in (folder / "index.md").read_text()

    service.daily_reports = daily_reports.CreatorDailyReports(service)
    assert await Worker(service).run_once() is None
    assert "现在的名字" in (folder / "index.md").read_text()
    assert "现在的名字" in root.read_text()
    assert "|之前的名字]]" not in root.read_text()
    assert service.downloader.calls == 0


async def test_daily_integration_docs_match_actual_tool_registry():
    names = {tool.name for tool in await mcp_server.mcp.list_tools()}
    daily_tools = {name for name in names if "creator_daily_report" in name}
    assert len(daily_tools) == 3
    root = Path(__file__).resolve().parents[1] / "docs/agents"
    for name in ("README.md", "integration-contract.md"):
        contents = (root / name).read_text()
        assert str(len(names)) + " 个" in contents
        assert all(tool in contents for tool in daily_tools)


async def test_conflicting_numeric_profiles_keep_ownership_unverified(daily):
    service, _, now = daily
    item = work(132, CUTOFF - timedelta(minutes=1))
    page = ReportProfilePage([(0, {"has_more": 0, "aweme_list": [
        video_post(item.work_id, author={"uid": "987"}),
    ]})], profile={"users": [{"sec_uid": "creator-alice", "uid": uid} for uid in ("321", "987")]})
    serve_pages(service, iter([page]))
    service.daily_reports.configure([ALICE])
    now[0] = CUTOFF
    scan = await Worker(service).run_once()
    assert scan.artifacts["inventory_partial"] and not scan.result["child_job_ids"]
    assert "本期没有发布新视频" not in service.daily_reports.get()["markdown"]


async def test_conflicting_late_editor_body_is_saved_verbatim(daily):
    service, feeds, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [])
    now[0] = CUTOFF
    reports.tick()
    path = service.config.vault_path / reports.get()["path"]
    user_body = "我校对过的整篇正文\r\n".encode()
    with path.open("r+b", buffering=0) as handle:
        await Worker(service).run_once()
        handle.write(user_body)
        handle.truncate()
        os.fsync(handle.fileno())
    for _ in range(2):
        result = daily_reports.CreatorDailyReports(service).get()
        assert path.read_text() == result["markdown"]
        backups = list(path.parent.glob("*批注备份*.md"))
        assert len(backups) == 1 and backups[0].read_bytes() == user_body


async def test_pausing_during_retry_discards_late_homepage_response(daily):
    service, feeds, now = daily
    reports, worker = service.daily_reports, Worker(service)
    reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [], complete=False)
    now[0] = CUTOFF
    scan = await worker.run_once()
    entered, resume = asyncio.Event(), asyncio.Event()

    async def inventory(*_args, **_kwargs):
        entered.set()
        await resume.wait()
        return feed(ALICE, "甲", [work(133, CUTOFF - timedelta(hours=1))])

    service.creator_adapter = SimpleNamespace(inventory=inventory)
    now[0] += timedelta(minutes=15)
    pending = asyncio.create_task(worker.run_once())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        reports.configure([])
    finally:
        resume.set()
        outcome = await pending
    assert outcome.id == scan.id and outcome.status == scan.status
    assert not outcome.result["child_job_ids"] and await worker.run_once() is None


def test_rollback_preserves_editor_write_after_last_check(daily, monkeypatch):
    service, _, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    now[0] = CUTOFF
    write = service.vault.write_creator_daily_report
    handles = []
    annotation = b"\r\nLate rollback annotation.\r\n"

    def interrupted(*args, **kwargs):
        path, _ = write(*args, **kwargs)
        handles.append(path.open("ab", buffering=0))
        raise OSError("publication interrupted")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(service.vault, "write_creator_daily_report", interrupted)
            with pytest.raises(OSError, match="publication interrupted"):
                reports.tick()
        handles[0].write(annotation)
        os.fsync(handles[0].fileno())
    finally:
        for handle in handles:
            handle.close()
    restored = daily_reports.CreatorDailyReports(service).get()
    path = service.config.vault_path / restored["path"]
    assert path.read_bytes() == restored["markdown"].encode() + annotation
    assert list(path.parent.glob("*.md")) == [path]


async def test_pause_cannot_split_inventory_and_child_publication(daily, monkeypatch):
    service, feeds, now = daily
    reports, worker = service.daily_reports, Worker(service)
    reports.configure([ALICE])
    now[0] = CUTOFF
    feeds[ALICE] = feed(ALICE, "甲", [], complete=False)
    scan = await worker.run_once()
    feeds[ALICE] = feed(ALICE, "甲", [work(134, CUTOFF - timedelta(minutes=1))])
    now[0] += timedelta(minutes=15)
    dispatch = service.database.dispatch_creator_import
    publishing, pause_entered = Event(), Event()
    lock = service.vault.entry_operations_locked

    @contextmanager
    def observed_lock(*args, **kwargs):
        if current_thread().name.startswith("pause-test"):
            pause_entered.set()
        with lock(*args, **kwargs) as held:
            yield held

    def publish(*args, **kwargs):
        publishing.set()
        assert pause_entered.wait(5)
        return dispatch(*args, **kwargs)

    def pause():
        assert publishing.wait(5)
        return reports.configure([])

    monkeypatch.setattr(service.vault, "entry_operations_locked", observed_lock)
    monkeypatch.setattr(service.database, "dispatch_creator_import", publish)
    with ThreadPoolExecutor(1, thread_name_prefix="pause-test") as pool:
        disabled = pool.submit(pause)
        outcome = await worker.run_once()
        assert not disabled.result(timeout=5)["enabled"]
    assert outcome.id == scan.id and len(outcome.result["child_job_ids"]) == 1
    assert not outcome.artifacts["inventory_partial"]
    assert service.database.get_job(scan.id).result == outcome.result
    assert "next_retry_at" not in reports.get()["sources"][0]


@pytest.mark.parametrize("updating", [False, True])
async def test_portable_publication_keeps_acknowledged_save(daily, monkeypatch, updating):
    import errno

    service, feeds, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    now[0] = CUTOFF
    path = service.config.vault_path / service.vault.creator_daily_report_path(CUTOFF.date())
    previous = b""
    if updating:
        reports.tick()
        previous = path.read_bytes()
    annotation = b"\nSaved by the editor before the first published byte.\n"
    monkeypatch.setattr(daily_report_file.ctypes, "CDLL", lambda *a, **kw: SimpleNamespace())

    def no_link(*_args, **_kwargs):
        raise OSError(errno.ENOTSUP, "hard links unavailable")

    monkeypatch.setattr(os, "link", no_link)
    copy = daily_report_file.shutil.copyfileobj
    saved = []

    def save_then_copy(src, dest, *args, **kwargs):
        if not saved and Path(src.name).name == "output" and Path(dest.name) == path:
            with path.open("r+b", buffering=0) as editor:
                editor.write(previous + annotation)
                os.fsync(editor.fileno())
            saved.append(path.read_bytes())
        return copy(src, dest, *args, **kwargs)

    monkeypatch.setattr(daily_report_file.shutil, "copyfileobj", save_then_copy)
    feeds[ALICE] = feed(ALICE, "甲", [])
    await Worker(service).run_once()
    result = daily_reports.CreatorDailyReports(service).get()
    assert saved == [previous + annotation]
    raw = (service.config.vault_path / result["path"]).read_bytes()
    body = result["markdown"].encode()
    assert raw in (annotation + body, body + annotation)
    assert not previous or previous not in raw
    assert list(path.parent.glob("*.md")) == [path]


@pytest.mark.parametrize("purged", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
async def test_unreadable_deletion_record_keeps_discovery_out_of_library(
    daily, monkeypatch, purged, legacy,
):
    service, feeds, now = daily
    reports, worker = service.daily_reports, Worker(service)
    saved = work(141, CUTOFF - timedelta(hours=1))
    other = work(142, CUTOFF - timedelta(hours=2))
    capture = service.capture_douyin(saved.canonical_url)
    await worker.run_once()
    entry_id = (await complete_gateway_job(service, capture.id)).result["entry_id"]
    reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [], complete=False)
    now[0] = CUTOFF
    parent = await worker.run_once()
    trash = service.trash_entry(entry_id, confirmed=True)
    record = service._entry_trash_root / trash["trash_id"] / "manifest.json"
    if purged:
        service.permanently_delete_trashed_entry(trash["trash_id"], confirmed=True)
        record = service.vault.deleted_entry_receipts_root / f"{entry_id}.json"
    if legacy:
        # Pre-upgrade databases only have the on-disk trash record.
        with service.database.connect() as conn:
            conn.execute("DELETE FROM trashed_entry_videos")
    now[0] += timedelta(minutes=15)
    feeds[ALICE] = feed(ALICE, "甲", [saved, other])
    read = Path.read_text

    def unavailable(path, *args, **kwargs):
        if path == record:
            raise OSError("temporary read error")
        return read(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "read_text", unavailable)
        attempt = await worker.run_once()
    assert attempt.id == parent.id
    assert saved.canonical_url in reports.get()["markdown"]
    if legacy:
        assert not attempt.result.get("child_job_ids")
        assert reports.get()["sources"][0]["next_retry_at"]
        feeds[ALICE] = feed(ALICE, "甲", [])
        now[0] += timedelta(hours=1)
        attempt = await Worker(service).run_once()
    with service.database.connect() as conn:
        mark = conn.execute(
            "SELECT video_id FROM trashed_entry_videos WHERE trash_id=?", (trash["trash_id"],)
        ).fetchone()
    assert mark["video_id"] == saved.work_id
    child_id, = attempt.result["child_job_ids"]
    assert service.get_job(child_id).request.share_text == other.canonical_url
    await worker.run_once()
    await complete_gateway_job(service, child_id)
    assert {e.video_id for e in service.database.list_entries()} == {other.work_id}
    assert service.downloader.calls == 2
    if not purged:
        service.restore_trashed_entry(trash["trash_id"], confirmed=True)
        assert {e.video_id for e in service.database.list_entries()} == {
            saved.work_id, other.work_id,
        }


@pytest.mark.parametrize("separate", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
async def test_conflicting_profile_counts_never_certify_an_empty_window(daily, separate, reverse):
    service, _, now = daily
    identity = {"sec_uid": "creator-alice", "uid": "321"}
    counts = [("preview", {**identity, "aweme_count": 0}),
              ("user", {**identity, "nickname": "甲", "aweme_count": 8})]
    if reverse:
        counts.reverse()

    class Page(ReportProfilePage):
        async def goto(self, *_args, **_kwargs):
            if separate:
                for key, author in counts:
                    route = "user/detail/" if key == "preview" else "user/profile/"
                    await self.emit(route, {"user": author})
            else:
                await self.emit("user/profile/", dict(counts))
            return await super().goto()

    serve_pages(service, iter([Page([(0, {"has_more": 0, "aweme_list": []})])]))
    reports = service.daily_reports
    reports.configure([ALICE])
    now[0] = CUTOFF
    await Worker(service).run_once()
    result = reports.get()
    assert result["status"] == "monitoring" and result["sources"][0]["next_retry_at"]
    assert "作品总数不一致" in result["markdown"] and "本期没有发布新视频" not in result["markdown"]
    assert service.database.find_creator_by_sec_uid("creator-alice").reported_work_count is None


@pytest.mark.parametrize("interruption", ["login", "body_timeout", "navigation_timeout"])
async def test_confirmed_first_page_survives_interruption_and_empty_retry(daily, interruption):
    service, _, now = daily
    item = work(143, CUTOFF - timedelta(minutes=1))

    class Page(ReportProfilePage):
        async def goto(self, *_args, **_kwargs):
            response = await super().goto()
            if interruption == "navigation_timeout":
                raise TimeoutError("navigation waiting for DOM")
            return response

        async def inner_text(self, **kwargs):
            if interruption == "body_timeout":
                raise TimeoutError("body text")
            return await super().inner_text(**kwargs)

    first = Page([(0, {"has_more": 1, "max_cursor": 9, "aweme_list": [video_post(item.work_id)]}),
                  (9, {"status_code": 2483, "status_msg": "请重新登录"})])
    empty = ReportProfilePage([(0, {"has_more": 0, "aweme_list": []})],
                              profile={"user": {"sec_uid": "creator-alice", "aweme_count": 0}})
    serve_pages(service, iter([first, empty]))
    reports = service.daily_reports
    reports.configure([ALICE])
    now[0] = CUTOFF
    worker = Worker(service)
    scan = await worker.run_once()
    initial = reports.get()
    assert item.canonical_url in initial["markdown"]
    assert "本期没有发布新视频" not in initial["markdown"]
    if interruption == "login":
        assert "等待本期主页任务恢复" in initial["markdown"]
        assert scan.status == JobStatus.NEEDS_AUTH and scan.result["auth_scope"] == "creator"
        assert "next_retry_at" not in initial["sources"][0]
        service.retry_job(scan.id)
    else:
        assert initial["sources"][0]["next_retry_at"]
        now[0] += timedelta(minutes=15)
    worker = Worker(service)
    for _ in range(4):
        if await worker.run_once() is None:
            break
    final = reports.get()
    assert (final["window_start"], final["window_end"]) == (
        initial["window_start"], initial["window_end"],
    )
    assert item.canonical_url in final["markdown"] and "本期没有发布新视频" not in final["markdown"]
    assert len(service.get_job(scan.id).result["child_job_ids"]) == 1
    assert service.downloader.calls == 1


@pytest.mark.parametrize(("stage", "numeric"), [("body", False), ("scroll", False), ("body", True)])
async def test_worker_exit_after_verified_response_recovers_video(daily, stage, numeric):
    service, _, now = daily
    item = work(144, CUTOFF - timedelta(minutes=2))
    reports = service.daily_reports
    reports.configure(["https://www.douyin.com/user/123456789" if numeric else ALICE])
    now[0] = CUTOFF
    reports.tick()
    original = reports.get()
    source_id = original["sources"][0]["job_id"]
    script = """
import asyncio, os, sys
from pathlib import Path
from douyin_wiki import daily_reports
from douyin_wiki.worker import Worker
from tests.conftest import config, service, FakeReminderAdapter
from tests.test_creator_daily_reports import CUTOFF, ReportProfilePage, serve_pages, video_post
class Page(ReportProfilePage):
    async def inner_text(self, **kwargs):
        if sys.argv[3] == "body":
            os._exit(73)
        return await super().inner_text(**kwargs)
    async def evaluate(self, *args):
        os._exit(73)
s = service.__wrapped__(config.__wrapped__(Path(sys.argv[1])), FakeReminderAdapter())
daily_reports.utc_now = lambda: CUTOFF
serve_pages(s, iter([Page([(0, {"has_more": 1, "max_cursor": 9,
                               "aweme_list": [video_post(sys.argv[2])]})],
                         profile={"user": {"sec_uid": "creator-alice", "uid": "123456789"}})]))
asyncio.run(Worker(s).run_once())
"""
    child = subprocess.run(
        [sys.executable, "-B", "-c", script, str(service.config.vault_path.parent),
         item.work_id, stage], capture_output=True, text=True, timeout=30,
    )
    assert child.returncode == 73, child.stderr
    # Advance the dead worker's lease to its expiry so the usual recovery runs immediately.
    with service.database.connect() as conn:
        conn.execute("UPDATE jobs_v17 SET lease_expires_at='2000-01-01' WHERE id=?", (source_id,))
    profile = None if numeric else {"user": {"sec_uid": "creator-alice", "aweme_count": 0}}
    empty = ReportProfilePage([(0, {"has_more": 0, "aweme_list": []})], profile=profile)
    serve_pages(service, iter([empty]))
    worker = Worker(service)
    recovered = await worker.run_once()
    assert recovered.id == source_id and len(recovered.result["child_job_ids"]) == 1
    await worker.run_once()
    final = reports.get()
    assert final["path"] == original["path"] and final["window_start"] == original["window_start"]
    assert item.canonical_url in final["markdown"] and "本期没有发布新视频" not in final["markdown"]
    if numeric:
        assert final["sources"][0]["next_retry_at"]
    assert service.downloader.calls == 1
    assert not list((service.config.work_dir / source_id).rglob("daily-works-*.sqlite3"))


async def test_paused_browser_observations_do_not_resurface_on_manual_retry(daily):
    service, feeds, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [], complete=False)
    now[0] = CUTOFF
    worker = Worker(service)
    parent = await worker.run_once()
    video = work(145, CUTOFF - timedelta(minutes=1))

    class PausingPage(ReportProfilePage):
        async def evaluate(self, *_):
            reports.configure([])

    first = PausingPage([(0, {"has_more": 1, "max_cursor": 9,
                              "aweme_list": [video_post(video.work_id)]})])
    empty = ReportProfilePage([(0, {"has_more": 0, "aweme_list": []})],
                              profile={"user": {"sec_uid": "creator-alice", "aweme_count": 0}})
    serve_pages(service, iter([first, empty]))
    now[0] += timedelta(minutes=15)
    await worker.run_once()
    service.retry_job(parent.id)
    manual = await Worker(service).run_once()
    assert manual.id == parent.id and not manual.result["child_job_ids"]
    assert video.work_id not in reports.get()["markdown"] and service.downloader.calls == 0


@pytest.mark.parametrize("profile_zero", [False, True])
async def test_only_confirmed_profile_can_certify_zero_updates(daily, profile_zero):
    service, _, now = daily
    author = {"sec_uid": "creator-alice", "uid": "321", "aweme_count": 0}
    page = ReportProfilePage(
        [(0, {"has_more": 0, "aweme_list": [], "preview": author})],
        profile={"user" if profile_zero else "preview": author},
    )
    serve_pages(service, iter([page]))
    reports = service.daily_reports
    reports.configure([ALICE])
    now[0] = CUTOFF
    await Worker(service).run_once()
    result = reports.get()
    assert ("本期没有发布新视频" in result["markdown"]) == profile_zero
    assert ("next_retry_at" in result["sources"][0]) != profile_zero


@pytest.mark.parametrize("endpoint", ["user/profile", "aweme/post"])
@pytest.mark.parametrize("query", ["?sec_user_id=someone-else", ""])
async def test_other_profile_login_does_not_discard_a_complete_target_page(daily, endpoint, query):
    service, _, now = daily
    item = work(146, CUTOFF - timedelta(minutes=2))

    class Page(ReportProfilePage):
        async def goto(self, *_args, **_kwargs):
            response = await super().goto()
            await self.emit(f"{endpoint}/{query}",
                            {"status_code": 2483, "status_msg": "请重新登录"})
            return response

    page = Page([(0, {"has_more": 0, "aweme_list": [video_post(item.work_id)]})])
    serve_pages(service, iter([page]))
    service.daily_reports.configure([ALICE])
    now[0] = CUTOFF
    scan = await Worker(service).run_once()
    assert scan.status == JobStatus.MONITORING and len(scan.result["child_job_ids"]) == 1
    assert item.canonical_url in service.daily_reports.get()["markdown"]


async def test_other_creators_profile_preview_cannot_override_verified_zero(daily):
    service, _, now = daily
    alice = {"sec_uid": "creator-alice", "uid": "321"}

    class Page(ReportProfilePage):
        async def goto(self, *_args, **_kwargs):
            response = await super().goto()
            await self.emit("user/detail/?sec_user_id=another-creator", {
                "user": {"sec_uid": "another-creator"},
                "preview": {**alice, "aweme_count": 8},
            })
            return response

    page = Page([(0, {"has_more": 0, "aweme_list": []})],
                profile={"user": {**alice, "aweme_count": 0}})
    serve_pages(service, iter([page]))
    service.daily_reports.configure([ALICE])
    now[0] = CUTOFF
    await Worker(service).run_once()
    report = service.daily_reports.get()
    assert "本期没有发布新视频" in report["markdown"]
    assert "next_retry_at" not in report["sources"][0]


@pytest.mark.asyncio
async def test_daily_rescan_generic_failure_keeps_dispatched_children(daily) -> None:
    service, feeds, now = daily
    reports = service.daily_reports
    reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [work(31, CUTOFF - timedelta(hours=4))], complete=False)
    now[0] = CUTOFF
    worker = Worker(service)
    parent = await worker.run_once()
    child = await worker.run_once()
    assert parent.result["child_job_ids"] == [child.id]

    now[0] += timedelta(minutes=15)
    feeds[ALICE] = InvalidShareTextError("无法解析抖音短链")
    reports.tick()
    for _ in range(6):
        if await worker.run_once() is None:
            break
    failed = service.database.get_job(parent.id)
    assert failed.status == JobStatus.FAILED
    assert failed.error_code == "invalid_share_text"
    assert failed.result["child_job_ids"] == [child.id]
    assert "details" in failed.result

    service.refresh_creator_parent(parent.id)
    refreshed = service.database.get_job(parent.id)
    assert refreshed.result["child_job_ids"] == [child.id]
    assert sum(refreshed.result["child_status_counts"].values()) == 1


async def _daily_topic_candidates(daily):
    service, feeds, now = daily
    service.daily_reports.configure([ALICE])
    feeds[ALICE] = feed(ALICE, "甲", [
        work(i, CUTOFF - timedelta(hours=i)) for i in (1, 2, 3)
    ])
    now[0] = CUTOFF
    worker = Worker(service)
    await worker.run_once()
    for _ in range(3):
        child = await worker.run_once()
        await complete_gateway_job(service, child.id)
    report = mcp_server.get_creator_daily_report()
    first, second, third = [row["entry_id"] for row in report["topic_candidates"]]
    return service, report, first, second, third


@pytest.mark.parametrize("failure", ["write_topic", "write_topics_index", "legacy", "legacy_index"])
async def test_daily_topic_append_retry_survives_rebuild(daily, monkeypatch, failure):
    service, report, first, second, _ = await _daily_topic_candidates(daily)
    day = date.fromisoformat(report["report_date"])
    tid = service.create_topic("可重试的来源", [first], report_date=day)["topic"]["id"]
    service.set_topic_sources(tid, [{"entry_id": first, "enabled": False}])
    root = service.config.vault_path / "topics"
    before = {p: p.read_bytes() for p in root.rglob("*.md")}

    def append():
        return service.set_topic_sources(tid, [{"entry_id": second}], report_date=day)

    if failure.startswith("legacy"):
        # The previous version could leave the new selection only in SQLite.
        append()
        for path, content in before.items():
            if failure == "legacy" or path == root / "index.md":
                path.write_bytes(content)
    else:
        write = getattr(service.vault, failure)

        def fail(*args, **kwargs):
            if failure == "write_topics_index":
                write(*args, **kwargs)
            raise OSError("写入专题中断")

        with monkeypatch.context() as interrupted:
            interrupted.setattr(service.vault, failure, fail)
            with pytest.raises(OSError, match="写入专题中断"):
                append()
        assert [s.entry_id for s in service.database.get_topic(tid).sources] == [first]
        assert {p: p.read_bytes() for p in root.rglob("*.md")} == before

    result = append()
    assert len(result["topic"]["sources"]) == 2
    assert "· 2 个来源" in (root / "index.md").read_text()
    with monkeypatch.context() as retry:
        retry.setattr(service.vault, "write_topic", lambda *a, **kw: pytest.fail("重复写入"))
        assert append() == result
    expected = [(first, False), (second, True)]
    [stored] = service.vault.load_topics()
    assert [(s.entry_id, s.enabled) for s in stored[0].sources] == expected
    assert service.rebuild_database_from_vault(apply=True)["status"] == "rebuilt"
    assert [(s.entry_id, s.enabled) for s in service.database.get_topic(tid).sources] == expected


async def test_daily_creation_retry_survives_edits_rebuild_and_trash(daily):
    service, report, first, second, _ = await _daily_topic_candidates(daily)
    day = date.fromisoformat(report["report_date"])
    args = {"report_date": day, "request_id": "daily-create"}
    tid = service.create_topic("选读", [first], **args)["topic"]["id"]
    service.set_topic_sources(tid, [{"entry_id": second}], report_date=day)
    service.save_topic_note(tid, "首次复盘", confirmed=True)
    assert service.rebuild_database_from_vault(apply=True)["status"] == "rebuilt"
    result = service.create_topic("选读", [first], **args)
    assert result["topic"]["id"] == tid
    assert [row["entry_id"] for row in result["topic"]["sources"]] == [first, second]
    assert len(result["artifacts"]) == 1
    with pytest.raises(ValueError, match="request_id"):
        service.create_topic("选读", [second], **args)
    service.trash_topic(tid, confirmed=True)
    with pytest.raises(ValueError, match="废纸篓"):
        service.create_topic("选读", [first], **args)
    assert not service.database.list_topics()
    [item] = service.list_trashed_topics()
    service.restore_trashed_topic(item["trash_id"], confirmed=True)
    assert service.create_topic("选读", [first], **args)["topic"]["id"] == tid


async def test_daily_topic_creation_failure_does_not_leave_an_empty_topic(daily, monkeypatch):
    service, report, first, _, _ = await _daily_topic_candidates(daily)
    day = date.fromisoformat(report["report_date"])

    def fail_index(topics):
        raise OSError("写入索引失败")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(service.vault, "write_topics_index", fail_index)
        with pytest.raises(OSError, match="写入索引失败"):
            service.create_topic("从日报新建", [first], report_date=day)
    assert service.database.list_topics() == service.vault.load_topics() == []
    result = service.create_topic("从日报新建", [first], report_date=day)
    [(topic, _)] = service.vault.load_topics()
    assert topic.id == result["topic"]["id"]
    assert [source.entry_id for source in topic.sources] == [first]


async def test_daily_topic_selection_appends_only_chosen_entries_and_preserves_disabled(daily):
    service, report, first, second, third = await _daily_topic_candidates(daily)
    day = report["report_date"]
    assert not service.database.list_topics()
    value = await mcp_server.mcp.call_tool("create_topic", {
        "title": "从日报选择", "entry_ids": [first], "report_date": day,
    })
    tid = value.structured_content["topic"]["id"]
    assert [s.entry_id for s in service.database.get_topic(tid).sources] == [first]
    service.set_topic_sources(tid, [{"entry_id": first, "enabled": False}])
    request = {"topic_id": tid, "sources": [{"entry_id": second}], "report_date": day}
    result = await mcp_server.mcp.call_tool("set_topic_sources", request)
    retried = await mcp_server.mcp.call_tool("set_topic_sources", request)
    assert result.structured_content == retried.structured_content
    assert [(s.entry_id, s.enabled) for s in service.database.get_topic(tid).sources] == [
        (first, False), (second, True),
    ]
    app = create_app(service.config, service=service, start_watcher=False)
    with local_client(app) as client:
        url = f"/api/topics/{tid}/sources"
        for bad in ([first, third], [third, "not-a-candidate"]):
            assert client.put(url, json={
                "report_date": day, "sources": [{"entry_id": i} for i in bad],
            }).status_code == 400
        assert client.post("/api/topics", json={
            "title": "不同日期", "report_date": "2026-11-24", "entry_ids": [third],
        }).status_code == 400
        assert len(service.database.list_topics()) == 1
        assert len(service.database.get_topic(tid).sources) == 2
        response = client.put(url, json={"report_date": day, "sources": [{"entry_id": third}]})
        assert response.status_code == 200
        assert len(response.json()["topic"]["sources"]) == 3
    assert service.daily_reports.get()["markdown"] == report["markdown"]
