"""From redacted observation receipts to an actual worker, without an account."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from douyin_wiki import favorites_access, mcp_server
from douyin_wiki.adapters.favorites_time_browser import TimeBrowserReader
from douyin_wiki.config import FavoritesDailySettings, load_config, render_default_config
from douyin_wiki.errors import JobStateError
from douyin_wiki.favorites_time import HOUR, MINUTE, instant
from douyin_wiki.favorites_verification import SLOTS, verified_evidence
from douyin_wiki.models import JobStatus
from douyin_wiki.worker import Worker
from scripts import verify_favorites_time as probe
from tests.test_favorites import scan
from tests.test_favorites_daily import DATE
from tests.test_favorites_time import DAY, START, ZONE, Reader, T, evidence


class Session(Reader):
    version = TimeBrowserReader.version

    def identity(self):
        return self.binding, self.generation


@pytest.fixture
def lab(service, tmp_path, monkeypatch):
    import playwright.async_api

    monkeypatch.setattr(
        playwright.async_api,
        "async_playwright",
        lambda: pytest.fail("a real browser must not launch"),
    )
    private = tmp_path / "private"
    private.mkdir()
    monkeypatch.setenv("DOUYIN_WIKI_BROWSER_PROFILE", str(private / "profile"))
    reports = tmp_path / "reports"
    service.config.favorites_daily = FavoritesDailySettings(allow_browser=True, reports_dir=reports)
    sync = service.favorites_daily
    scenario = SimpleNamespace(
        account="test-private",
        opened=[],
        closed=[],
        now=T,
        reports=reports,
        sync=sync,
        phases={},
        hook=None,
    )
    sync.clock = lambda: instant(scenario.now)
    monkeypatch.setattr(mcp_server, "_SERVICE", service)
    monkeypatch.setattr(probe, "load_config", lambda: service.config)
    # Simulate the opt-in within this script object only. Never set the process live flag.
    monkeypatch.setattr(probe, "os", SimpleNamespace(environ={"DOUYIN_WIKI_RUN_LIVE": "1"}))
    monkeypatch.setattr(probe, "time", SimpleNamespace(time_ns=lambda: scenario.now * 1000))

    @asynccontextmanager
    async def open_copy(config, generation):
        assert config is service.config
        reader = Session(*scenario.times)
        reader.generation = generation
        reader.binding = scenario.account
        reader.notes.update(scenario.notes)
        if scenario.hook:
            scenario.hook(reader)
        scenario.opened.append(reader)
        try:
            yield reader
        finally:
            scenario.closed.append(reader)

    monkeypatch.setattr(probe, "open_time_reader", open_copy)
    monkeypatch.setattr(favorites_access, "open_time_reader", open_copy)

    async def prepare(fault=None):
        for index, t in enumerate((T - 5 * DAY, T - 4 * DAY)):
            if index == 1 and fault == "single":
                break
            clicks = tmp_path / f"clicks-{index}.json"
            for when in SLOTS:
                if index and fault == "missing" and when == 24 * HOUR:
                    continue
                scenario.now = t + when
                scenario.times = [t + MINUTE, t, t - MINUTE, t - 14 * MINUTE]
                scenario.notes = set() if fault == "no_mixed" else {t}
                if index and fault == "other_account":
                    scenario.account = "other"
                if index and fault == "late" and when == 2 * HOUR:
                    scenario.times.remove(t - MINUTE)
                if index and fault in {"after", "within"} and when == 15 * MINUTE:
                    scenario.times.remove(t - MINUTE)
                if index and fault == "after" and when == 2 * HOUR:
                    scenario.now += MINUTE
                sample = probe.Samples(
                    account=scenario.account,
                    timezone=ZONE,
                    midnight=instant(t, ZONE).date().isoformat(),
                    samples=[
                        probe.Click(
                            work_id=str(v),
                            clicked_us=v,
                            uncertainty_us=1000,
                            grouped=(v > t and fault != "unassigned"),
                            retained=True,
                        )
                        for v in (t - MINUTE, t + MINUTE)
                    ],
                )
                if index and fault == "reordered" and when == 2 * HOUR:
                    sample.samples.reverse()
                if fault == "imprecise":
                    sample.samples[0].clicked_us -= 10_000
                clicks.write_text(
                    sample.model_dump_json(exclude={"account"} if not index else set())
                )
                scenario.phases[index, when] = await probe.verify(clicks, reports)
        assert scenario.opened == scenario.closed
        scenario.opened.clear()
        scenario.closed.clear()
        scenario.now = T + 2 * HOUR
        scenario.times = [T - MINUTE, START - 1]
        scenario.notes = set()

    scenario.prepare = prepare
    return scenario


async def test_check_only_never_enrolls_or_opens_browser(service, lab, monkeypatch, capsys):
    await lab.prepare()
    service.config.favorites_daily = FavoritesDailySettings()
    monkeypatch.setattr(probe, "os", SimpleNamespace(environ={}))
    args = ["--check-only", "--output-dir", str(lab.reports)]
    probe.main(args)
    assert json.loads(capsys.readouterr().out) == {
        "passed": True,
        "midnights": 2,
        "samples": 4,
        "missing_15m": 0,
        "missing_2h": 0,
        "missing_24h": 0,
        "min_delta_us": 0,
        "max_delta_us": 0,
        "wrong_day": 0,
        "changed_time": 0,
    }
    with pytest.raises(JobStateError):
        lab.sync.backfill(DATE, "after-check")
    lab.phases[0, 24 * HOUR].write_text("{}")
    with pytest.raises(SystemExit, match="只读核验报告"):
        probe.main(args)
    assert not lab.opened and not service.database.list_jobs()
    with service.database.connect() as conn:
        assert not conn.execute("SELECT * FROM favorites_daily_evidence").fetchone()


async def test_missing_at_15m_visible_by_deadline_passes_only_after_all_reports(
    service, lab, capsys
):
    await lab.prepare("within")
    probe.main(["--check-only", "--output-dir", str(lab.reports)])
    result = json.loads(capsys.readouterr().out)
    assert result["passed"] and result["missing_15m"] == 1
    assert result["missing_2h"] == result["missing_24h"] == 0
    assert not lab.opened
    job = lab.sync.backfill(DATE, "within")["job_id"]
    delivered = await Worker(service).run_once()
    assert delivered.id == job and len(delivered.result["child_job_ids"]) == 1
    assert len(lab.opened) == 2 and lab.opened == lab.closed


@pytest.mark.parametrize("fault", ["late", "changed", "wrong_day"])
async def test_check_only_rejects_counterexample_and_counts_affected_samples(
    service, lab, monkeypatch, capsys, fault
):
    observe = probe.observe

    async def simulate(reader, sample):
        report = await observe(reader, sample)
        if fault != "late" and report["offset_us"] == 24 * HOUR:
            # Introduce a changed timestamp on one of the two videos each night.
            delta = MINUTE if fault == "wrong_day" else 1
            report["delta_us_by_position"][0] = delta
            report["max_delta_us"] = delta
            report["wrong_day"] = int(fault == "wrong_day")
        return report

    monkeypatch.setattr(probe, "observe", simulate)
    await lab.prepare(fault)
    with pytest.raises(SystemExit):
        probe.main(["--check-only", "--output-dir", str(lab.reports)])
    result = json.loads(capsys.readouterr().out)
    assert result["passed"] is False
    assert result["missing_2h"] == (1 if fault == "late" else 0)
    assert result["wrong_day"] == (2 if fault == "wrong_day" else 0)
    assert result["changed_time"] == (0 if fault == "late" else 2)
    assert lab.account not in str(result)
    with pytest.raises(JobStateError):
        lab.sync.configure(True)
    with pytest.raises(JobStateError):
        lab.sync.backfill(DATE, "counterexample")
    assert not lab.opened and not service.database.list_jobs()


async def test_report_to_mcp_worker_restart_and_disarm(service, lab, tmp_path):
    await lab.prepare()
    assert not service.database.list_jobs()
    with service.database.connect() as conn:
        assert not conn.execute("SELECT * FROM favorites_daily_evidence").fetchone()
    for path in lab.phases.values():
        assert lab.account not in path.read_text()
        assert str(T - 5 * DAY - MINUTE) not in path.read_text()
    config = tmp_path / "config.toml"
    config.write_text(render_default_config(service.config))
    assert load_config(config).favorites_daily == service.config.favorites_daily
    assert not mcp_server.get_favorites_daily_sync()["enabled"]
    assert not lab.opened
    lab.now = T - 8 * HOUR
    assert mcp_server.configure_favorites_daily_sync(True)["enabled"]
    assert len(lab.opened) == 1 and not lab.opened[0].requests
    assert not lab.sync.reader
    assert await Worker(service).run_once() is None and len(lab.opened) == 1
    lab.now = T
    result = await Worker(service).run_once()
    assert result.status == JobStatus.MONITORING, result.error_message
    assert not lab.sync.get(DATE)["inventory_complete"]
    assert len(service.database.list_jobs()) == 1
    # A new service instance sees the same proof but never reuses an open page.
    from douyin_wiki.service import DouyinWikiService

    fresh = DouyinWikiService(service.config)
    fresh.initialize_runtime()
    fresh.favorites_daily.clock = lab.sync.clock
    lab.now = T + 2 * HOUR
    complete = await Worker(fresh).run_once()
    assert complete.id == result.id and not complete.error_message
    data = fresh.favorites_daily.get(DATE)
    assert data["inventory_complete"] and len(data["items"]) == 1
    assert data["items"][0]["work_id"] == str(T - MINUTE)
    assert len(service.database.list_jobs()) == 2
    visits = len(lab.opened)
    assert not mcp_server.configure_favorites_daily_sync(False)["enabled"]
    assert not mcp_server.get_favorites_daily_sync()["ai_autonomous"]
    assert lab.opened == lab.closed and len(lab.opened) == visits


@pytest.mark.parametrize(
    "fault",
    [
        "single",
        "missing",
        "late",
        "after",
        "reordered",
        "other_account",
        "unassigned",
        "no_mixed",
        "imprecise",
        "tamper",
        "duplicate",
        "old",
        "profile",
        "disabled",
        "future",
    ],
)
async def test_bad_evidence_never_opens_runtime_or_queues(service, lab, fault, monkeypatch):
    await lab.prepare(fault)
    file = lab.phases[0, 15 * MINUTE]
    if fault == "tamper":
        data = json.loads(file.read_text())
        data["observation"]["offset_us"] += 1
        file.write_text(json.dumps(data))
    if fault == "duplicate":
        (lab.reports / "observation-copy.json").write_bytes(file.read_bytes())
    if fault == "old":
        file.write_text(evidence().model_dump_json())
    if fault == "profile":
        monkeypatch.setenv("DOUYIN_WIKI_BROWSER_PROFILE", str(lab.reports.parent / "private/other"))
    if fault == "disabled":
        service.config.favorites_daily.allow_browser = False
    if fault == "future":
        lab.now = T - 4 * DAY
    with pytest.raises(JobStateError):
        mcp_server.configure_favorites_daily_sync(True)
    with pytest.raises(JobStateError):
        mcp_server.sync_favorites_day("2026-12-12", "denied")
    with pytest.raises(JobStateError):
        lab.sync.record_evidence(evidence())
    assert not await Worker(service).run_once()
    assert not lab.opened and not service.database.list_jobs()


async def test_revoked_final_write_and_retry_no_network(service, lab):
    await lab.prepare()
    parent = mcp_server.sync_favorites_day(DATE, "once")["job_id"]
    assert mcp_server.sync_favorites_day(DATE, "once")["job_id"] == parent
    assert len(lab.opened) == 1

    def revoke_after_second_read(reader):
        read = reader.read

        async def changed(*args):
            response = await read(*args)
            if len(reader.requests) == 4:
                lab.phases[0, 24 * HOUR].write_text("{}")
            return response

        reader.read = changed

    lab.hook = revoke_after_second_read
    result = await Worker(service).run_once()
    assert result.status == JobStatus.FAILED
    assert len(lab.opened[-1].requests) == 4
    assert len(lab.opened) == 2
    assert not lab.sync.get(DATE)["inventory_complete"]
    with service.database.connect() as conn:
        assert not conn.execute("SELECT valid FROM favorites_daily_evidence").fetchone()[0]
        assert not conn.execute("SELECT * FROM favorites_daily_items").fetchone()
        assert not conn.execute("SELECT receipt FROM favorites_daily_runs").fetchone()[0]
    with pytest.raises(JobStateError):
        service.retry_job(parent)
    assert len(lab.opened) == 2 and lab.opened == lab.closed
    assert len(service.database.list_jobs()) == 1


async def test_wrong_account_rejected_and_manual_unaffected(service, lab):
    await lab.prepare()
    lab.account = "changed"
    with pytest.raises(JobStateError):
        mcp_server.sync_favorites_day(DATE, "wrong")
    assert not service.database.list_jobs()
    assert len(lab.opened) == 1 and not lab.opened[0].requests
    manual = await scan(service, select=False)
    assert manual.status == JobStatus.NEEDS_SELECTION
    assert not service.favorites.get(manual.id)["confirmed"]
    assert lab.opened == lab.closed and len(lab.opened) == 1


async def test_no_terminal_flags_from_qualification(service, lab):
    await lab.prepare()
    proof = verified_evidence(service.config, lab.now)
    assert not proof.confirmed_empty and not proof.confirmed_end
    lab.times = []
    lab.sync.backfill(DATE, "none")
    job = await Worker(service).run_once()
    assert job.status == JobStatus.MONITORING
    assert not lab.sync.get(DATE)["inventory_complete"]
    assert len(service.database.list_jobs()) == 1
    assert lab.sync.get(DATE)["windows"][0]["inventory_state"] == "retry"


async def test_due_backfill_lost_auth_parks_once_until_explicit_retry(service, lab):
    await lab.prepare()
    lab.now = T
    job_id = lab.sync.backfill(DATE, "auth")["job_id"]
    worker = Worker(service)
    assert (await worker.run_once()).status == JobStatus.MONITORING
    lab.now += 15 * MINUTE
    lab.account = "wrong"
    assert await worker.run_once() is None
    assert service.database.get_job(job_id).status == JobStatus.NEEDS_AUTH
    visits = len(lab.opened)
    for _ in range(2):
        assert await worker.run_once() is None
    assert visits == len(lab.opened)
    lab.account = "test-private"
    lab.now = T + 2 * HOUR

    def inspect_lock(reader):
        # Synchronous MCP retries open the profile on a separate thread when
        # invoked from this event loop. Expose lock inversion without blocking.
        with service.vault.entry_operations_locked(blocking=False) as unlocked:
            assert unlocked

    lab.hook = inspect_lock
    assert mcp_server.retry_favorites_import(job_id)["status"] == JobStatus.QUEUED
    lab.hook = None
    assert (await worker.run_once()).id == job_id
    assert lab.sync.get(DATE)["inventory_complete"]
    assert lab.opened == lab.closed


async def test_receipt_removed_between_queue_and_claim_stays_revoked(service, lab):
    await lab.prepare()
    job_id = lab.sync.backfill(DATE, "queue")["job_id"]
    path = lab.phases[0, 2 * HOUR]
    original = path.read_bytes()
    path.write_text("{}")
    job = await Worker(service).run_once()
    assert job.id == job_id and job.status == JobStatus.FAILED
    path.write_bytes(original)
    with pytest.raises(JobStateError):
        service.retry_job(job_id)
    assert len(lab.opened) == 1 and not lab.sync.get()["time_verified"]
    assert len(service.database.list_jobs()) == 1


async def test_login_epoch_changed_while_page_open_never_commits_reply(service, lab):
    await lab.prepare()
    lab.sync.configure(True)
    job_id = lab.sync.backfill(DATE, "epoch")["job_id"]

    def change_epoch(reader):
        read = reader.read

        async def changed(*args):
            result = await read(*args)
            if len(reader.requests) == 4:
                lab.sync.access.login_changed()
            return result

        reader.read = changed

    lab.hook = change_epoch
    job = await Worker(service).run_once()
    assert job.id == job_id and job.status == JobStatus.NEEDS_AUTH
    assert lab.sync.get()["auth_paused"]
    assert not lab.sync.get(DATE)["items"] and len(service.database.list_jobs()) == 1


async def test_different_receipt_provenance_cannot_replace_active_evidence(service, lab):
    await lab.prepare()
    lab.sync.configure(True)
    # Same click samples, a distinct observation session replacing the prior one.
    path = lab.phases[0, 2 * HOUR]
    original = path.read_bytes()
    from douyin_wiki import favorites_verification as checks

    data = json.loads(original)
    data["observation"]["session"] = "a" * 32
    data["mac"] = checks._mac(
        checks._key(service.config),
        "observation",
        [checks._target(service.config), data["observation"]],
    )
    path.write_text(json.dumps(data))
    assert await Worker(service).run_once() is None
    assert not lab.sync.get()["enabled"]
    assert len(lab.opened) == 1
