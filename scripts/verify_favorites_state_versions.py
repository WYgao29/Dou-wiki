"""Exercise the actual 765b100 and candidate wheels on a disposable offline Vault.

Run from a dev environment with uv's build requirements cached. No caller paths
or real config are accepted. Children use -I and verify package provenance.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from contextlib import asynccontextmanager, closing, contextmanager
from pathlib import Path

BASE = "765b1003ec78142fb8a99357ae80ce2bb486ebaa"
SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[1]


def install(src, dest):
    subprocess.run(
        ["uv", "build", "--offline", "--wheel", str(src), "--out-dir", str(dest)], check=True
    )
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--offline",
            "--no-deps",
            "--target",
            str(dest / "install"),
            str(next(dest.glob("*.whl"))),
        ],
        check=True,
    )


def rejects(fn, expected, text=""):
    try:
        fn()
    except expected as exc:
        assert text in str(exc), str(exc)
        return
    raise AssertionError("unexpected access")


def child(kind):
    root = Path.cwd()
    assert (root / ".offline-lab").read_text() == BASE and root.name.startswith("douku-format-")
    package = root / ("old" if kind.startswith("old") else "candidate") / "install"
    sys.path.insert(0, str(package))
    import douyin_wiki
    from douyin_wiki import cli, mcp_server
    from douyin_wiki.config import load_config
    from douyin_wiki.errors import JobStateError
    from douyin_wiki.webapp.app import create_app
    from douyin_wiki.worker import Worker

    assert Path(douyin_wiki.__file__).resolve().is_relative_to(package)
    config = load_config()
    assert config.vault_path == root / "vault"
    if kind == "old-registered-claim":
        db = cli._service().database
        print("READY", flush=True)
        assert input() == "claim"
        rejects(db.claim_next_job, sqlite3.OperationalError, "no such table: jobs")
    elif kind == "new-registered":
        registered_check(root)
    elif kind == "old-seed":
        service = cli._service()
        service.favorites.start()
        (config.vault_path / "data.txt").write_text("preserve")
    elif kind == "old-cold":
        rejects(lambda: asyncio.run(Worker(cli._service()).run_once()), JobStateError, "状态库")
        rejects(lambda: create_app(start_watcher=False), JobStateError, "状态库")
        rejects(
            lambda: cli._service().rebuild_database_from_vault(apply=True), JobStateError, "状态库"
        )
        for _ in range(2):
            rejects(mcp_server.list_favorites_imports, JobStateError, "状态库")
            assert mcp_server._SERVICE is None
    elif kind == "old-claim":
        # Pause the original claim between UPDATE and COMMIT. None of the SQL,
        # version checks, or production modules in the old wheel is replaced.
        db = cli._service().database
        original = db.connect

        @contextmanager
        def barrier():
            with original() as conn:
                yield conn
                assert conn.execute("SELECT 1 FROM jobs WHERE locked_at IS NOT NULL").fetchone()
                print("CLAIMED", flush=True)
                assert input() == "rollback"
                conn.rollback()

        db.connect = barrier
        assert db.claim_next_job(worker_id="old-owner")
    elif kind == "old-warm":
        from fastapi.testclient import TestClient

        from douyin_wiki.web_operation import WebOperationService

        service = mcp_server._service()
        db = service.database
        web = TestClient(
            create_app(config, service=service, start_watcher=False),
            headers={"Origin": "http://testserver"},
        )
        with db.connect() as stale:
            stale.execute("BEGIN")
            stale.execute("SELECT * FROM jobs").fetchall()
            print("READY", flush=True)
            job = input()
            rejects(lambda: stale.execute("UPDATE jobs SET progress=1"), sqlite3.OperationalError)
            stale.rollback()
        rejects(db.claim_next_job, sqlite3.OperationalError, "jobs")
        rejects(lambda: mcp_server.retry_favorites_import(job), sqlite3.OperationalError)
        rejects(
            lambda: WebOperationService(service).clear_favorites_cache(confirmed=True),
            sqlite3.OperationalError,
        )
        rejects(
            lambda: db.delete_idle_jobs([(job, None)], blocked_statuses=set()),
            sqlite3.OperationalError,
            "jobs",
        )
        for action, payload in [("selection", {"selected": True}), ("confirm", {})]:
            url = f"/api/favorites/imports/{job}/{action}"
            try:
                response = web.post(url, json=payload)
            except sqlite3.OperationalError as exc:
                assert "no such table" in str(exc)
            else:
                assert response.status_code >= 500, response.text
        with db.connect() as old:
            rejects(
                lambda: old.execute("UPDATE index_metadata SET value='bad'"),
                sqlite3.OperationalError,
                "douku_epoch",
            )
    elif kind == "old-read":
        assert len(mcp_server.list_favorites_imports()) == 1
    elif kind in ("new-prepare", "new-resume"):
        asyncio.run(dated_jobs(cli._service(), kind == "new-resume"))
    elif kind == "new-web":
        from fastapi.testclient import TestClient

        with TestClient(create_app(start_watcher=False)) as web:
            response = web.get("/api/favorites/imports")
            assert response.status_code == 200, response.text
    elif kind == "new-mcp":
        assert mcp_server.list_favorites_imports()
    elif kind == "new-worker":
        asyncio.run(mixed_workloads(cli._service()))
    else:
        run_checks(root)


def registered_check(root):
    """A newly enrolled MCP backfill must be unreachable from a retained v16 worker."""
    from unittest.mock import patch

    sys.path.append(str(ROOT))
    from douyin_wiki import cli, favorites_access, mcp_server, state_upgrade
    from douyin_wiki.config import load_config
    from douyin_wiki.errors import JobStateError
    from douyin_wiki.favorites_time import instant
    from douyin_wiki.favorites_verification import SLOTS, save_observation
    from douyin_wiki.worker import Worker
    from scripts import verify_favorites_time as probe
    from tests.test_favorites_access import Session
    from tests.test_favorites_time import DAY, MINUTE, START, ZONE, T

    vault = load_config().vault_path
    old = spawn("old-registered-claim", root)
    try:
        assert old.stdout.readline().strip() == "READY"
        rejects(
            lambda: state_upgrade.stage(
                vault, root / "refused", quiescent=lambda: old.poll() is not None
            ),
            JobStateError,
        )
        # As in the six-case test, deliberately simulate an omitted stale handle.
        state_upgrade.stage(vault, root / "restore", quiescent=lambda: True)
        state_upgrade.set_mode(vault, "active", quiescent=lambda: True)
        reports = root / "reports"
        with (root / "config.toml").open("a") as f:
            f.write(
                "\n[favorites_daily]\nallow_browser = true\nreports_dir = "
                + json.dumps(str(reports))
                + "\n"
            )
        config = load_config()
        for t in (T - 5 * DAY, T - 4 * DAY):
            samples = probe.Samples(
                account="lab",
                timezone=ZONE,
                midnight=instant(t, ZONE).date().isoformat(),
                samples=[
                    probe.Click(
                        work_id=str(v),
                        clicked_us=v,
                        uncertainty_us=1000,
                        grouped=v > t,
                        retained=True,
                    )
                    for v in (t - MINUTE, t + MINUTE)
                ],
            )
            for slot in SLOTS:
                reader = Session(t + MINUTE, t, t - MINUTE, t - 14 * MINUTE)
                reader.binding = "lab"
                reader.notes.add(t)
                report = asyncio.run(probe.observe(reader, samples, now=lambda when=t + slot: when))
                save_observation(config, reports, samples, report, f"{t + slot:032x}")

        @asynccontextmanager
        async def simulated_page(settings, generation):
            reader = Session(T - MINUTE, START - 1)
            reader.generation = generation
            reader.binding = "lab"
            yield reader

        with patch.object(favorites_access, "open_time_reader", simulated_page):
            core = mcp_server._service()
            core.favorites_daily.clock = lambda: instant(T + DAY)
            job = mcp_server.sync_favorites_day("2026-12-21", "qualified")["job_id"]
            assert core.database.get_job(job).status == "queued"
            old.stdin.write("claim\n")
            old.stdin.flush()
            done(old)
            with core.database.connect() as conn:
                assert tuple(
                    conn.execute(
                        "SELECT status,lock_owner FROM jobs_v17 WHERE id=?", (job,)
                    ).fetchone()
                ) == ("queued", None)
            worker_service = cli._service()
            worker_service.favorites_daily.clock = core.favorites_daily.clock
            result = asyncio.run(Worker(worker_service).run_once())
            assert result.id == job and len(result.result["child_job_ids"]) == 1
            assert mcp_server.get_favorites_daily_sync("2026-12-21")["inventory_complete"]
        print("Registered MCP backfill: stale 16 refused, installed 17 dispatched once", flush=True)
    finally:
        if old.poll() is None:
            old.terminate()
            old.wait(timeout=15)


async def mixed_workloads(service):
    sys.path.append(str(ROOT))
    from douyin_wiki.errors import JobStateError
    from douyin_wiki.models import CreatorWorkDecision, JobStatus
    from douyin_wiki.web_operation import WebOperationService
    from douyin_wiki.worker import Worker
    from tests.test_creator import FakeCreatorAdapter, inventory_result
    from tests.test_favorites import FakeFavoritesAdapter, snapshot
    from tests.test_favorites_time import MINUTE, T

    db = service.database
    with db.connect() as conn:
        runs = dict(conn.execute("SELECT request_id,id FROM favorites_daily_runs"))
        owner = conn.execute("SELECT id FROM jobs_v17 WHERE kind='capture'").fetchone()[0]
    service.cancel_job(runs["queued"])
    web = WebOperationService(service)
    rejects(lambda: web.delete_import_history(runs["exhausted"], confirmed=True), JobStateError)
    web.clear_favorites_cache(confirmed=True)
    service.rebuild_database_from_vault(apply=True)
    assert db.get_job(owner).status == JobStatus.AWAITING_AGENT_ANALYSIS
    worker = Worker(service)
    work = str(T - MINUTE)
    service.favorites.adapter = FakeFavoritesAdapter(snapshot(kinds=[(work, "video")]))
    hand = service.favorites.start()
    assert (await worker.run_once()).status == JobStatus.NEEDS_SELECTION
    service.favorites.select(hand.id, selected=True)
    service.favorites.confirm(hand.id)
    inventory = inventory_result(work)
    service.creator_adapter = FakeCreatorAdapter(inventory)
    creator = service.capture_douyin_creator(inventory.profile.canonical_url)
    result = await worker.run_once()
    assert result.status == JobStatus.NEEDS_SELECTION, result.error_message
    service.set_creator_work_selection(creator.id, CreatorWorkDecision.SELECTED, ordinals=[1])
    service.confirm_creator_import(creator.id)
    assert {runs["ai"], creator.id, hand.id} <= set(db.capture_parent_ids(owner))
    service.cancel_job(hand.id)
    assert db.get_job(owner).status == JobStatus.AWAITING_AGENT_ANALYSIS
    rejects(lambda: service.rebuild_database_from_vault(apply=True), JobStateError, "博主")
    with db.connect() as conn:
        assert dict(conn.execute("SELECT request_id,id FROM favorites_daily_runs")) == runs
        assert conn.execute("SELECT count(*) FROM jobs_v17 WHERE kind='capture'").fetchone()[0] == 1


async def dated_jobs(service, resume):
    # Only the fake response source comes from the checkout. The actual Worker,
    # service and all persistence code come from the installed candidate wheel.
    sys.path.append(str(ROOT))
    from douyin_wiki.favorites_daily import FavoritesDaily
    from douyin_wiki.favorites_time import instant
    from douyin_wiki.models import JobStatus
    from douyin_wiki.worker import Worker
    from tests.test_favorites_time import HOUR, MINUTE, Reader, T, evidence

    now = [T + 2 * HOUR]
    reader = Reader(T - MINUTE)
    daily = service.favorites_daily = FavoritesDaily(service, reader, clock=lambda: instant(now[0]))
    db = service.database
    worker = Worker(service)
    day = "2026-12-21"
    if not resume:
        # Keep the old manual batch out of the offline Worker's queue.
        (manual,) = db.list_jobs()
        db.update_job(manual.id, status=JobStatus.NEEDS_SELECTION)
        daily.record_evidence(evidence())
        daily.backfill(day, "ai")
        finished = await worker.run_once()
        assert finished.status == JobStatus.MONITORING, finished.error_message
        (capture,) = finished.result["child_job_ids"]
        db.update_job(capture, status=JobStatus.AWAITING_AGENT_ANALYSIS)
        reader.times = [T - MINUTE, T - MINUTE]
        daily.backfill(day, "exhausted")
        for delay in (0, 15 * MINUTE, HOUR, 4 * HOUR):
            now[0] += delay
            last = await worker.run_once()
        assert last.status == JobStatus.FAILED
    reader.times = [T - i * MINUTE for i in range(1, 41)]
    reader.notes = set(reader.times[1:])
    now[0] = T + 8 * HOUR
    if not resume:
        # Same B checkpoint, 30 seconds apart. Only one will expire while offline.
        now[0] -= MINUTE // 2
        daily.backfill(day, "expired")
        assert (await worker.run_once()).status == JobStatus.MONITORING
        now[0] += MINUTE // 2
        daily.backfill(day, "resume")
        paused = await worker.run_once()
        assert paused.status == JobStatus.MONITORING
        daily.backfill(day, "queued")
    else:
        now[0] += 8 * HOUR - MINUTE // 4
        expired = await worker.run_once()
        assert expired.status == JobStatus.FAILED and not reader.requests
        resumed = await worker.run_once()
        assert resumed.status == JobStatus.MONITORING, resumed.error_message
        assert reader.requests[0][0] == T - 8 * MINUTE  # last verified B row
        assert len(reader.requests) == 33
    with db.connect() as conn:
        runs = {r["request_id"]: r for r in conn.execute("SELECT * FROM favorites_daily_runs")}
        progress = json.loads(runs["resume"]["progress"])
        assert progress["sizes"] == [40, 40 if resume else 8]
        assert bool(runs["resume"]["receipt"]) == resume
        assert json.loads(runs["exhausted"]["progress"])["state"] == "review"
        assert not runs["exhausted"]["next_us"]
        if resume:
            assert json.loads(runs["expired"]["progress"])["state"] == "review"
        assert conn.execute("SELECT count(*) FROM jobs_v17 WHERE kind='capture'").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM favorites_daily_items").fetchone()[0] == 1
    assert len(daily.get(day)["awaiting_analysis_job_ids"]) == 1


def spawn(kind, root):
    env = dict(
        os.environ,
        HOME=str(root),
        DOUYIN_WIKI_CONFIG=str(root / "config.toml"),
        DOUYIN_WIKI_BROWSER_PROFILE=str(root / "no-browser"),
        HF_HUB_OFFLINE="1",
    )
    env.pop("DOUYIN_WIKI_RUN_LIVE", None)
    return subprocess.Popen(
        [sys.executable, "-I", "-B", str(SCRIPT), kind],
        cwd=root,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )


def done(proc):
    out, _ = proc.communicate(timeout=90)
    assert proc.returncode == 0, (proc.args[-1], out)


def run_checks(root):
    from douyin_wiki import state_upgrade as upgrade
    from douyin_wiki.config import load_config
    from douyin_wiki.database import Database
    from douyin_wiki.errors import JobStateError

    cfg = load_config()
    vault = cfg.vault_path
    path = cfg.database_path

    def snapshot():
        with closing(sqlite3.connect(path)) as db:
            return (
                list(db.iterdump()),
                db.execute("PRAGMA user_version").fetchone()[0],
                upgrade._files(vault),
            )

    def stopped():
        return True  # The harness owns every child in this isolated directory.

    done(spawn("old-seed", root))
    rejects(Database(path).initialize, JobStateError, "版本 17")
    initial = snapshot()
    rejects(lambda: upgrade.stage(vault, root / "no", quiescent=lambda: False), JobStateError)
    old_worker = spawn("old-claim", root)
    try:
        assert old_worker.stdout.readline().strip() == "CLAIMED"
        rejects(
            lambda: upgrade.stage(vault, root / "busy", quiescent=stopped),
            sqlite3.OperationalError,
            "locked",
        )
    finally:
        old_worker.stdin.write("rollback\n")
        old_worker.stdin.flush()
        done(old_worker)
    calls = iter((True, True, False))
    rejects(
        lambda: upgrade.stage(vault, root / "interrupted", quiescent=lambda: next(calls)),
        JobStateError,
    )
    assert initial == snapshot()
    print("1. occupied and interrupted upgrade rejected", flush=True)
    backup = root / "backup"
    upgrade.stage(vault, backup, quiescent=stopped)
    rejects(Database(path).initialize, JobStateError)
    rejects(
        lambda: upgrade.rollback_unopened(vault, root / "wrong", quiescent=stopped), JobStateError
    )
    (vault / "data.txt").write_text("changed")
    rejects(lambda: upgrade.rollback_unopened(vault, backup, quiescent=stopped), JobStateError)
    (vault / "data.txt").write_text("preserve")
    upgrade.rollback_unopened(vault, backup, quiescent=stopped)
    assert initial == snapshot()
    done(spawn("old-read", root))
    print("2. matched restore before first write", flush=True)
    warm = spawn("old-warm", root)
    try:
        assert warm.stdout.readline().strip() == "READY"
        rejects(
            lambda: upgrade.stage(
                vault, root / "occupied", quiescent=lambda: warm.poll() is not None
            ),
            JobStateError,
        )
        # Fault injection: deliberately omit the cached service from the
        # supervisor census. SQLite must still protect every business write.
        backup = root / "second"
        upgrade.stage(vault, backup, quiescent=stopped)
        upgrade.set_mode(vault, "active", quiescent=stopped)
        store = Database(path)
        store.initialize()
        rejects(lambda: upgrade.set_mode(vault, "maintenance", quiescent=stopped), JobStateError)
        done(spawn("new-prepare", root))
        with store.connect() as db:
            review = db.execute(
                "SELECT id FROM favorites_daily_runs WHERE request_id='exhausted'"
            ).fetchone()[0]
        before = snapshot()
        done(spawn("old-cold", root))
        assert before == snapshot()
        print("3. old Worker/Web/MCP refused before business access", flush=True)
        warm.stdin.write(review + "\n")
        warm.stdin.flush()
        done(warm)
        assert before == snapshot()
        print("4. stale transaction and warm Worker/Web/MCP writes rejected", flush=True)
    finally:
        if warm.poll() is None:
            warm.terminate()
            warm.wait(timeout=15)

    del store
    procs = [spawn(kind, root) for kind in ("new-worker", "new-web", "new-mcp")]
    for proc in procs:
        done(proc)
    print("5. three candidate processes work concurrently", flush=True)
    before = snapshot()
    rejects(lambda: upgrade.rollback_unopened(vault, backup, quiescent=stopped), JobStateError)
    assert before == snapshot()
    upgrade.set_mode(vault, "maintenance", quiescent=stopped)
    rejects(Database(path).initialize, JobStateError)
    done(spawn("old-cold", root))
    with upgrade.readonly(vault) as conn:
        rejects(lambda: conn.execute("CREATE TABLE forbidden(x)"), sqlite3.OperationalError)
        assert conn.execute("SELECT count(*) FROM favorites_daily_runs").fetchone()[0] == 5
    upgrade.set_mode(vault, "active", quiescent=stopped)
    done(spawn("new-resume", root))
    assert (vault / "data.txt").read_text() == "preserve"
    print("6. downgrade blocked, read-only maintenance and pending state preserved", flush=True)


def main():
    qualified = sys.argv[1:] == ["--qualified-only"]
    if len(sys.argv) > 1 and not qualified:
        child(sys.argv[1])
        return
    with tempfile.TemporaryDirectory(prefix="douku-format-") as tmp:
        root = Path(tmp).resolve()
        (root / ".offline-lab").write_text(BASE)
        (root / "config.toml").write_text(
            "vault_path = "
            + json.dumps(str(root / "vault"))
            + '\n[embeddings]\nprovider = "hash"\n'
        )
        archive = root / "old.tar"
        subprocess.run(["git", "archive", "--output", str(archive), BASE], cwd=ROOT, check=True)
        with tarfile.open(archive) as tar:
            tar.extractall(root / "source", filter="data")
        install(root / "source", root / "old")
        install(ROOT, root / "candidate")
        proc = spawn("new-registered" if qualified else "new-driver", root)
        for line in proc.stdout:
            print(line, end="", flush=True)
        assert proc.wait() == 0


if __name__ == "__main__":
    main()
