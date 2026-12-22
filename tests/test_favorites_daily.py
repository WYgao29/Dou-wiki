from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from douyin_wiki import mcp_server
from douyin_wiki.errors import JobStateError
from douyin_wiki.favorites_daily import FavoritesDaily
from douyin_wiki.favorites_time import instant
from douyin_wiki.models import JobStatus
from douyin_wiki.web_operation import WebOperationService
from douyin_wiki.webapp.app import create_app
from douyin_wiki.worker import Worker
from tests.test_favorites_time import DAY, HOUR, MINUTE, START, Reader, T, evidence

DATE = "2026-12-21"


@pytest.fixture
def daily(service):
    now = [T + 2 * HOUR]
    reader = Reader(T - MINUTE)
    service.favorites_daily = FavoritesDaily(service, reader, clock=lambda: instant(now[0]))
    sync = service.favorites_daily
    sync.record_evidence(evidence())
    return sync, reader, now


def test_no_capability_or_real_writes_by_default(service, monkeypatch):
    monkeypatch.setattr(mcp_server, "_SERVICE", service)
    assert not mcp_server.get_favorites_daily_sync()["enabled"]
    for call in (
        lambda: mcp_server.configure_favorites_daily_sync(True),
        lambda: mcp_server.sync_favorites_day("2020-01-01", "a"),
    ):
        with pytest.raises(JobStateError, match="未验证"):
            call()
    assert not service.database.list_jobs()
    assert not mcp_server.configure_favorites_daily_sync(False)["enabled"]


async def test_late_and_manual_boundaries(service, daily, monkeypatch):
    sync, r, now = daily
    monkeypatch.setattr(mcp_server, "_SERVICE", service)
    now[0] = T - 8 * HOUR
    r.times = []
    mcp_server.configure_favorites_daily_sync(True)
    now[0] = T
    worker = Worker(service)
    job = await worker.run_once()
    assert job.status == JobStatus.MONITORING
    for op in (
        lambda: service.favorites.select(job.id, selected=True),
        lambda: service.favorites.confirm(job.id, accept_partial=True),
    ):
        with pytest.raises(JobStateError, match="按日"):
            op()
    assert not sync.get(DATE)["inventory_complete"]
    assert not WebOperationService(service).clear_favorites_cache(confirmed=True)["run_count"]
    now[0] += 15 * MINUTE
    assert (await worker.run_once()).id == job.id
    assert len(service.database.list_jobs()) == 1
    now[0] = T + 2 * HOUR
    r.times = [T + MINUTE, T - MINUTE, START]
    last = await worker.run_once()
    assert last.status == JobStatus.MONITORING, last.error_message
    result = sync.get(DATE)
    assert result["inventory_complete"] and result["summary"]["total"] == 1, result
    item = result["items"][0]
    assert item["collected_at"].startswith(DATE + "T23:59")
    assert result["windows"][0]["start"].startswith(DATE + "T16:00")
    assert len(service.database.list_jobs()) == 2
    service.database.update_job(item["job_id"], status=JobStatus.AWAITING_AGENT_ANALYSIS)
    with TestClient(create_app(service=service, config=service.config, start_watcher=False)) as web:
        url = "/api/favorites/daily-sync"
        assert web.get(url + "?day=invalid").status_code == 422
        data = web.get(url + "?day=" + DATE).json()
        assert data["awaiting_analysis_job_ids"] == [item["job_id"]]
        assert data["summary"]["in_library"] == 0 and not data["ai_autonomous"]
    assert mcp_server.get_favorites_daily_sync(DATE)["job_ids"] == [job.id]


async def test_backfill_replay_disjoint_manual_and_archival(service, daily):
    sync, r, now = daily
    r.times = [T - 1]
    r.notes.add(T - 1)
    assert not sync.get(DATE)["windows"]
    job = sync.backfill(DATE, "same")
    assert sync.backfill(DATE, "same") == job
    with pytest.raises(JobStateError):
        sync.backfill("2026-12-20", "same")
    with pytest.raises(ValueError):
        sync.backfill("2026-12-22", "future")
    result = await Worker(service).run_once()
    assert result.status == JobStatus.COMPLETED, result.error_message
    assert sync.get(DATE)["inventory_complete"]
    WebOperationService(service).delete_import_history(job["job_id"], confirmed=True)
    assert sync.backfill(DATE, "same")["status"] == "archived"
    assert not sync.get(DATE)["job_ids"]


async def test_backfill_and_duplicate_ongoing(service, daily):
    sync, r, now = daily
    sync.backfill(DATE, "one")
    sync.backfill(DATE, "two")
    worker = Worker(service)
    for _ in range(2):
        result = await worker.run_once()
        assert result.status == JobStatus.MONITORING, result.error_message
    data = sync.get(DATE)
    assert len(data["items"]) == 1
    assert len([j for j in service.database.list_jobs() if j.kind == "capture"]) == 1
    assert len(service.database.capture_parent_ids(data["items"][0]["job_id"])) == 2
    service.cancel_job(data["job_ids"][0])
    assert service.get_job(data["items"][0]["job_id"]).status == JobStatus.QUEUED


def test_concurrent_tick_resume_and_disable(service, daily):
    sync, reader, now = daily
    now[0] = T - 8 * HOUR
    sync.configure(True, "08:00")
    now[0] = T + 2 * DAY + HOUR
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: sync.tick(), range(2)))
    assert len(service.database.list_jobs()) == 2
    sync.configure(True, "00:00")
    assert len(service.database.list_jobs()) == 3
    sync.configure(False)
    assert all(j.status == JobStatus.CANCELLED for j in service.database.list_jobs())
    sync.configure(True)
    now[0] += DAY
    sync.tick()
    assert len(service.database.list_jobs()) == 4


async def test_proof_revoked_before_commit(service, daily, monkeypatch):
    sync, r, now = daily
    job = sync.backfill(DATE, "revoked")
    read = r.read

    async def invalidates(*args):
        reply = await read(*args)
        if len(r.requests) == 4:
            with service.database.connect() as conn:
                sync.revoke(conn)
        return reply

    monkeypatch.setattr(r, "read", invalidates)
    result = await Worker(service).run_once()
    assert result.status == JobStatus.FAILED
    assert not sync.get(DATE)["inventory_complete"]
    assert len(service.database.list_jobs()) == 1
    with pytest.raises(JobStateError):
        service.retry_job(job["job_id"])


async def test_actual_round_checkpoint_and_reopen(service, daily):
    sync, r, now = daily
    r.times = [T - MINUTE * i for i in range(1, 65)]
    sync.backfill(DATE, "rounds")
    first = await Worker(service).run_once()
    assert first.status == JobStatus.MONITORING, first.error_message
    assert len(r.requests) == 50
    for _ in range(2):
        now[0] += MINUTE
        sync = service.favorites_daily = FavoritesDaily(service, r, clock=lambda: instant(now[0]))
        resumed = await Worker(service).run_once()
        assert resumed.id == first.id and resumed.status == JobStatus.MONITORING, (
            resumed.error_message
        )
    assert len(sync.get(DATE)["items"]) == 64
    assert len(r.requests) == 132


async def test_rollback_on_dispatch_error(service, daily, monkeypatch):
    from douyin_wiki.favorites_daily_store import DailyWriter

    sync, r, now = daily
    job = sync.backfill(DATE, "fault")
    orig = DailyWriter._dispatch

    def fail(self, conn, p):
        orig(self, conn, p)
        raise RuntimeError("injected")

    with monkeypatch.context() as patch:
        patch.setattr(DailyWriter, "_dispatch", fail)
        assert (await Worker(service).run_once()).status == JobStatus.FAILED
    assert not sync.get(DATE)["items"] and len(service.database.list_jobs()) == 1
    with pytest.raises(JobStateError):
        WebOperationService(service).delete_import_history(job["job_id"], confirmed=True)
    service.favorites.retry_failed(job["job_id"])
    result = await Worker(service).run_once()
    assert result.status == JobStatus.MONITORING, result.error_message
    assert len(sync.get(DATE)["items"]) == 1


async def test_after_deadline_needs_independent_revalidation(service, daily):
    sync, r, now = daily
    sync.configure(True)
    r.times = []
    sync.backfill(DATE, "empty")
    worker = Worker(service)
    assert (await worker.run_once()).status == JobStatus.COMPLETED
    first = sync.get(DATE)
    assert first["inventory_complete"] and first["windows"][0]["as_of"]
    now[0] += 10 * MINUTE
    r.times = [T - 1]
    assert await worker.run_once() is None
    assert sync.get(DATE) == first
    bad = evidence()
    bad.samples[0].after_2h = None
    with pytest.raises(JobStateError):
        sync.record_evidence(bad)
    data = sync.get(DATE)
    assert not data["enabled"] and not data["inventory_complete"] and data["warnings"]
    assert data["windows"][0]["as_of"] == first["windows"][0]["as_of"]
    with pytest.raises(JobStateError):
        sync.backfill(DATE, "late")
    with pytest.raises(JobStateError, match="撤销"):
        sync.record_evidence(evidence())
    verified = evidence()
    for sample in verified.samples:
        sample.work_id = "9" + sample.work_id
        for field in ("clicked_us", "after_15m", "after_2h", "after_24h"):
            setattr(sample, field, getattr(sample, field) + 2 * DAY)
    sync.record_evidence(verified)
    sync.backfill(DATE, "late")
    assert not sync.get(DATE)["inventory_complete"]
    await worker.run_once()
    assert sync.get(DATE)["inventory_complete"]
    assert len(sync.get(DATE)["items"]) == 1
    assert not sync.get(DATE)["enabled"]


async def test_abandoned_early_rows_cannot_poison_the_next_stage(service, daily, monkeypatch):
    sync, r, now = daily
    r.times = [T - MINUTE, T - 2 * MINUTE]
    now[0] = T
    read = r.read

    async def unstable(*args):
        response = await read(*args)
        if len(r.requests) == 3:
            response.body["invalid_item_count"] = 1
        return response

    monkeypatch.setattr(r, "read", unstable)
    sync.backfill(DATE, "early")
    worker = Worker(service)
    await worker.run_once()
    assert sync.get(DATE)["windows"][0]["inventory_state"] == "waiting"
    now[0] += 15 * MINUTE
    result = await worker.run_once()
    assert result.status == JobStatus.MONITORING, result.error_message
    assert sync.get(DATE)["windows"][0]["provisional"] == 2
    assert not sync.get(DATE)["items"]
    now[0] = T + 2 * HOUR
    await worker.run_once()
    assert len(sync.get(DATE)["items"]) == 2


async def test_login_change_discards_pair_and_account_switch_stops(service, daily):
    sync, r, now = daily
    r.times = [T - i * MINUTE for i in range(1, 41)]
    job = sync.backfill(DATE, "login")["job_id"]
    worker = Worker(service)
    await worker.run_once()
    r.generation = "2"
    now[0] += MINUTE
    result = await worker.run_once()
    assert result.status == JobStatus.MONITORING, result.error_message
    assert sync.get(DATE)["windows"][0]["inventory_state"] == "retry"
    assert len(r.requests) == 50
    r.account = "other"
    now[0] += 15 * MINUTE
    assert await worker.run_once() is None
    with pytest.raises(JobStateError):
        sync.backfill(DATE, "wrong")
    r.account = "test"
    sync.tick()
    r.account = "other"
    assert (await worker.run_once()).status == JobStatus.NEEDS_AUTH
    assert len(r.requests) == 50
    with pytest.raises(JobStateError):
        service.retry_job(job)
    r.account = "test"
    service.retry_job(job)
    assert (await worker.run_once()).id == job
    assert r.requests[50][:2] == (0, 0)


async def test_conflict_trash_and_manual_scan_are_independent(service, daily):
    from douyin_wiki.models import CaptureRequest
    from tests.test_favorites import scan, snapshot

    sync, r, now = daily
    r.times = [T - MINUTE * i for i in (1, 2, 3)]
    a, b, c = map(str, r.times)
    db = service.database
    other = db.create_job(
        CaptureRequest(
            share_text=f"https://www.douyin.com/video/{a}", options={"retention": "keep"}
        ),
        status=JobStatus.AWAITING_AGENT_ANALYSIS,
    )
    with db.connect() as conn:
        conn.execute("INSERT INTO trashed_entry_videos VALUES('trash','entry',?)", (b,))
    sync.backfill(DATE, "mixed")
    result = await Worker(service).run_once()
    assert result.status == JobStatus.MONITORING, result.error_message
    rows = sync.get(DATE)["items"]
    assert [item["status"] for item in rows] == ["conflict", "trashed", "queued"]
    assert len(db.list_jobs()) == 3 and db.get_job(other.id).request.options.retention == "keep"
    hand = await scan(service, snapshot(account="test", kinds=[(c, "video")]), select=False)
    assert hand.status == JobStatus.NEEDS_SELECTION
    preview = service.favorites.get(hand.id)
    assert preview["items"][0]["is_new"] and not preview["items"][0]["selected"]
    service.favorites.select(hand.id, selected=True)
    service.favorites.confirm(hand.id)
    assert len(db.capture_parent_ids(rows[-1]["job_id"])) == 2
    service.cancel_job(result.id)
    assert db.get_job(rows[-1]["job_id"]).status == JobStatus.QUEUED


async def test_offline_gateway_then_rebuild_and_recollect(service, daily, monkeypatch):
    from tests.support.gateway import complete_gateway_job

    sync, r, now = daily
    read = r.read
    video = "7672717300746907078"

    async def actual_id(*args):
        response = await read(*args)
        for work in response.body["aweme_list"]:
            work["aweme_id"] = video
        return response

    monkeypatch.setattr(r, "read", actual_id)
    monkeypatch.setattr(mcp_server, "_SERVICE", service)
    route = {"gateway": "test", "conversation_id": "offline"}
    sync.backfill(DATE, "pipeline", route)
    worker = Worker(service)
    parent = await worker.run_once()
    child = await worker.run_once()
    assert child.status == JobStatus.AWAITING_AGENT_ANALYSIS, child.error_message
    assert child.request.gateway_context.conversation_id == "offline"
    assert child.artifacts["favorites_context"]["batch_silent"]
    assert sync.get(DATE)["awaiting_analysis_job_ids"] == [child.id]
    assert sync.get(DATE)["summary"]["in_library"] == 0
    assert not await worker.run_once()
    result = await complete_gateway_job(service, child.id, gateway_protocol=2)
    item = sync.get(DATE)["items"][0]
    assert item["entry_id"] == result.result["entry_id"]
    assert item["status"] == "completed" and item["work_id"] == video
    assert service.get_job(parent.id).status == JobStatus.COMPLETED
    note = mcp_server.get_entry(item["entry_id"], include_documents=True)
    assert note["entry"]["video_id"] == video and "财经" in note["source_markdown"]
    hits = mcp_server.search_knowledge("财经", entry_ids=[item["entry_id"]])
    assert hits and all(hit["entry_id"] == item["entry_id"] for hit in hits)
    service.rebuild_database_from_vault(apply=True)
    assert sync.get(DATE)["items"] == [item]
    r.times = [T - 2 * MINUTE]
    sync.backfill(DATE, "recollect")
    assert (await worker.run_once()).status == JobStatus.COMPLETED
    assert len(sync.get(DATE)["items"][0]["times"]) == 2
    assert len([j for j in service.database.list_jobs() if j.kind == "capture"]) == 1


async def test_expired_writer_late_reply_cannot_overwrite_replacement(service, daily, monkeypatch):
    import asyncio
    import json
    from datetime import UTC, datetime, timedelta

    from douyin_wiki.errors import JobLeaseLostError

    sync, r, now = daily
    expected = sync.backfill(DATE, "handoff")["job_id"]
    db = service.database
    read = r.read
    started, release = asyncio.Event(), asyncio.Event()

    async def hold(*args):
        response = await read(*args)
        if len(r.requests) == 4:
            started.set()
            await release.wait()
        return response

    monkeypatch.setattr(r, "read", hold)
    stale = asyncio.create_task(Worker(service).run_once())
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert db.recover_expired_jobs(datetime.now(UTC) + timedelta(days=1)) == 1
        resumed = await Worker(service).run_once()
        assert resumed.id == expected and resumed.status == JobStatus.MONITORING
        before = sync.get(DATE)
        assert before["inventory_complete"]
    finally:
        release.set()
    with pytest.raises(JobLeaseLostError):
        await stale
    assert before == sync.get(DATE)
    restored = FavoritesDaily(service, r, clock=lambda: instant(now[0]))
    assert restored.backfill(DATE, "handoff")["job_id"] == expected
    with db.connect() as conn:
        (row,) = conn.execute("SELECT * FROM favorites_daily_runs")
        # The lost B request was billed. B only had a head, so the new page
        # verifies it before reading the final row.
        assert json.loads(row["progress"])["spent"] == len(r.requests) == 6
        assert json.loads(row["receipt"])["count"] == 1
        assert conn.execute("SELECT count(*) FROM jobs_v17 WHERE kind='capture'").fetchone()[0] == 1


async def test_cleanup_during_history_get_keeps_daily_and_propagates_other_errors(service, daily,
                                                                                 monkeypatch):
    from tests.test_favorites import scan
    sync, r, now = daily
    manual = await scan(service, select=False)
    date_id = sync.backfill(DATE, "in-history")["job_id"]
    get = service.favorites.get

    def concurrent_cleanup(job_id, **kwargs):
        if job_id == manual.id:
            WebOperationService(service).clear_favorites_cache(confirmed=True)
        return get(job_id, **kwargs)

    monkeypatch.setattr(service.favorites, "get", concurrent_cleanup)
    assert [r["job_id"] for r in service.favorites.history()] == [date_id]

    def other_conflict(*args, **kwargs):
        raise JobStateError("unrelated")

    monkeypatch.setattr(service.favorites, "get", other_conflict)
    with pytest.raises(JobStateError, match="unrelated"):
        service.favorites.history()


async def test_delay_move_earlier_and_repeat_activation(service, daily):
    sync, r, now = daily
    now[0] = T - 8 * HOUR
    first = sync.configure(True)
    now[0] += MINUTE
    assert sync.configure(True)["enabled_at"] == first["enabled_at"]
    sync.configure(False)
    now[0] += MINUTE
    assert sync.configure(True)["enabled_at"] != first["enabled_at"]
    now[0] = T + HOUR
    sync.configure(True, "08:00")
    # Already due under the prior schedule, so moving later cannot skip it.
    window, = sync.get(DATE)["windows"]
    assert window["start"].startswith(DATE + "T16:02")
    assert (await Worker(service).run_once()).status == JobStatus.MONITORING
    assert sync.get(DATE)["windows"][0]["stage"] == 1
    now[0] = T + DAY + HOUR
    sync.configure(True, "00:00")
    sync.tick()
    assert len(sync.get("2026-12-22")["windows"]) == 1
    assert len(sync.get(DATE)["windows"]) == 1


def test_paused_for_account_change_until_original_account_is_verified(daily):
    sync, reader, now = daily
    sync.configure(True)
    reader.account = "other"
    now[0] += DAY
    sync.tick()
    assert sync.get()["auth_paused"] and not sync.get()["enabled"]
    assert sync.get()["windows"] == []
    reader.account = "test"
    reader.generation = "2"
    sync.tick()
    assert sync.get()["windows"] == []
    assert sync.configure(True)["enabled"]
    assert len(sync.get()["windows"]) == 1
