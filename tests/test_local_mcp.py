"""Offline tests of the operator script. No real client, model, account or Vault."""

import asyncio
import fcntl
import json
import os
import sqlite3
import sys
from contextlib import closing, suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest

from scripts import local_mcp as manager


def build(letter="a"):
    return dict(
        build_id=letter * 12 + "." + letter * 12,
        commit=letter * 40,
        package_sha256=letter * 64,
        dirty=False,
    )


def request(seq, name="list_topics"):
    return dict(id=seq, method="tools/call", params={"name": name, "arguments": {}})


class Backend:
    """A controllable JSON-lines server. Business calls stay in flight until answered."""

    def __init__(self, fixture):
        self.fixture = fixture
        self.version = fixture.version
        self.pid = len(fixture.procs) + 100
        self.stdout = asyncio.StreamReader()
        self.stdin = self
        self.returncode = None
        self.calls = []
        fixture.procs.append(self)

    def respond(self, seq, **result):
        self.stdout.feed_data(manager.encode(dict(id=seq, result=result)))

    def write(self, raw):
        msg = json.loads(raw)
        self.calls.append(msg)
        method = msg.get("method")
        seq = msg.get("id")
        params = msg.get("params", {})
        if method == "initialize":
            self.respond(
                seq,
                instructions=self.fixture.instructions,
                capabilities={},
                protocolVersion="2025-06-18",
            )
        elif method == "tools/list":
            if not params.get("cursor"):
                self.respond(seq, tools=[{"name": "doctor"}], nextCursor="more")
            else:
                self.respond(
                    seq,
                    tools=[
                        {"name": "get_entry"},
                        {"name": "get_job"},
                        {"name": "list_topics", "inputSchema": self.fixture.spec},
                    ],
                )
        elif method == "tools/call" and params["name"] == "doctor":
            self.respond(
                seq,
                structuredContent={
                    "build": self.version,
                    "vault": {"path": str(self.fixture.vault)},
                    "database": {"path": str(self.fixture.db)},
                    "web": {"address": "http://127.0.0.1:8765"},
                },
            )
        elif method == "tools/call" and params["name"] == "get_job":
            self.respond(
                seq,
                structuredContent={
                    "job_id": params["arguments"]["job_id"],
                    "status": "completed",
                    "gateway_protocol": params["arguments"]["gateway_protocol"],
                    "result": {"entry_id": "entry1"},
                },
            )
        elif method == "tools/call" and params["name"] == "get_entry":
            self.respond(seq, structuredContent={"entry": {"id": self.fixture.entry}})

    async def drain(self):
        await asyncio.sleep(0)

    def close(self):
        if self.returncode is None:
            self.returncode = 0
            self.stdout.feed_eof()

    terminate = kill = close

    async def wait(self):
        return self.returncode


@pytest.fixture
def rig(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    vault = tmp_path / "vault"
    db = vault / ".douyin-wiki/state.sqlite3"
    db.parent.mkdir(parents=True)
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            PRAGMA user_version = 17;
            CREATE TABLE entries(id);
            CREATE TABLE jobs_v17(id, status, kind, result_json, artifacts_json, created_at);
            INSERT INTO entries VALUES('entry1');
            INSERT INTO jobs_v17 VALUES('job1','completed','capture',
                '{"entry_id":"entry1"}','{}',1);
        """)
    path.write_text(f'vault_path = "{vault}"')
    monkeypatch.setenv("DOUYIN_WIKI_CONFIG", str(path))
    monkeypatch.setenv("DOUYIN_WIKI_BROWSER_PROFILE", str(tmp_path / "profile"))
    monkeypatch.setattr(manager, "STATE", tmp_path)
    monkeypatch.setattr(manager, "MANIFEST", tmp_path / "_build.json")
    fixture = SimpleNamespace(
        vault=vault,
        db=db,
        procs=[],
        out=[],
        version=build(),
        instructions="first",
        spec={},
        ready=True,
        entry="entry1",
    )
    manager.atomic_json(manager.MANIFEST, fixture.version)
    monkeypatch.setattr(manager, "emit", fixture.out.append)
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(side_effect=lambda *a, **kw: Backend(fixture))
    )

    class Connection:
        def __init__(self, host, port, timeout):
            assert host == "127.0.0.1" and port == 8765
            self.status = 200

        def request(self, method, url):
            assert (method, url) == ("GET", "/api/system/health")
            if not fixture.ready:
                raise ConnectionRefusedError

        def getresponse(self):
            return self

        def read(self, size):
            return manager.encode(
                {
                    "web": {"running": True, "build": fixture.version},
                    "worker": {
                        "running": True,
                        "build": getattr(fixture, "worker", fixture.version),
                    },
                }
            )

        def close(self):
            pass

    monkeypatch.setattr(manager.http.client, "HTTPConnection", Connection)
    return fixture


@pytest.fixture
async def session(rig):
    current = manager.Session()
    await current.dispatch(dict(method="initialize", params={}, id=0))
    assert current.child.tool_count == 4
    try:
        yield current
    finally:
        await current.child.close()


def install(rig, letter="b"):
    rig.version = build(letter)
    manager.atomic_json(manager.MANIFEST, rig.version)


async def test_wait_for_inflight_forward_cancel_and_preserve_ids(rig, session):
    old = rig.procs[0]
    await session.dispatch(request(1))
    await session.dispatch(request("two"))
    with pytest.raises(BlockingIOError):
        manager.lock(manager.STATE / "use.lock", fcntl.LOCK_EX)
    old.respond("two", done=True)
    await asyncio.sleep(0)
    install(rig)
    with pytest.raises(manager.Rejected, match="在途"):
        await session.dispatch(request(3))
    cancel = {"method": "notifications/cancelled", "params": {"requestId": 1}}
    await session.dispatch(cancel)
    assert old.calls[-1] == cancel
    # MCP 2.2 drops the result of a cancelled call. Don't wait for a reply.
    assert not session.child.pending
    assert [m["id"] for m in rig.out] == [0, "two"]
    await session.dispatch(None)
    assert old.returncode == 0 and len(rig.procs) == 2
    assert json.loads(session.report.read_text())["sample"] == "verified"
    assert [m["params"]["name"] for m in rig.procs[1].calls if m["method"] == "tools/call"] == [
        "doctor",
        "get_job",
        "get_entry",
    ]
    with (
        manager.lock(manager.STATE / "use.lock", fcntl.LOCK_EX),
        pytest.raises(manager.Rejected, match="正在升级"),
    ):
        await session.dispatch(request(4))


async def test_crash_does_not_replay_and_next_call_recovers(rig, session):
    await session.dispatch(request(7, "save_topic_note"))
    rig.procs[0].close()
    await session.child.reader
    assert "结果未知" in rig.out[-1]["error"]["message"]
    await session.dispatch(request(8, "doctor"))
    await asyncio.sleep(0)
    assert rig.out[-1]["id"] == 8 and len(rig.procs) == 2
    assert (
        sum(
            m.get("params", {}).get("name") == "save_topic_note" for p in rig.procs for m in p.calls
        )
        == 1
    )


@pytest.mark.parametrize("variant", ["instructions", "spec", "worker", "entry", "dirty"])
async def test_reject_before_forward_and_recover_on_rollback(rig, session, variant):
    install(rig)
    if variant == "worker":
        rig.worker = build("a")
    elif variant == "dirty":
        rig.version["dirty"] = True
    else:
        setattr(rig, variant, "changed")
    with pytest.raises(manager.Rejected):
        await session.dispatch(request(11))
    assert rig.procs[0].returncode is None
    assert all(p.returncode == 0 for p in rig.procs[1:])
    assert all(m.get("id") != 11 for p in rig.procs for m in p.calls)
    rig.spec, rig.instructions, rig.entry = {}, "first", "entry1"
    install(rig, "a")
    await session.dispatch(None)
    assert json.loads(session.report.read_text())["build_id"] == build()["build_id"]


async def test_initial_boot_preserves_connection_until_web_ready(rig):
    rig.ready = False
    current = manager.Session()
    await current.dispatch(dict(method="initialize", params={}, id=1))
    try:
        assert rig.out[0]["id"] == 1
        await current.dispatch(request(2, "doctor"))
        with pytest.raises(manager.Rejected, match="等待"):
            await current.dispatch(request(3))
        rig.ready = True
        await current.dispatch(None)
        assert current.child.waiting is None
        assert len(rig.procs) == 1
    finally:
        await current.child.close()


async def test_upgrade_fails_closed_and_verify_checks_original_session(rig, session, tmp_path):
    wheel = tmp_path / "test.whl"
    with ZipFile(wheel, "w") as out:
        out.writestr("douyin_wiki/_build.json", json.dumps(build()))
    args = SimpleNamespace(
        action="upgrade",
        commit=build()["commit"],
        wheel=wheel,
        command=[sys.executable, "-c", "raise SystemExit(2)"],
        timeout=2,
    )
    assert not manager.live_reports()
    with manager.lock(session.report.with_suffix(".lock"), fcntl.LOCK_EX):
        assert set(manager.live_reports()) == {os.getpid()}
        with pytest.raises(manager.subprocess.CalledProcessError):
            manager.verify(args)
        with pytest.raises(manager.Rejected, match="未完成"):
            await session.dispatch(request(3))
        args.action = "verify"
        args.commit = build("b")["commit"]
        with pytest.raises(manager.Rejected, match="Git"):
            manager.verify(args)
        args.commit = build()["commit"]
        check = asyncio.create_task(asyncio.to_thread(manager.verify, args))
        async with asyncio.timeout(4):
            while not check.done():
                await asyncio.sleep(0.02)
                with suppress(manager.Rejected):
                    await session.dispatch(None)
        await check
        assert len(rig.procs) == 2


async def test_timeout_keeps_live_stream_and_blocks_unverified_calls(
    rig,
    session,
    monkeypatch,
):
    install(rig)
    previous = session.child
    baseline = manager.Child.initialize

    async def hang(self, params):
        await asyncio.sleep(10)

    monkeypatch.setattr(manager.Child, "initialize", hang)
    monkeypatch.setattr(manager, "CHECK_TIMEOUT", 0.05)
    with pytest.raises(manager.Rejected, match="TimeoutError"):
        await session.dispatch(request(22, "save_topic_note"))
    assert rig.procs[-1].returncode == 0 and session.child is previous
    assert not any(m.get("id") == 22 for p in rig.procs for m in p.calls)
    monkeypatch.setattr(manager.Child, "initialize", baseline)
    monkeypatch.setattr(manager, "CHECK_TIMEOUT", 5)
    manager.atomic_json(manager.STATE / "refresh", "retry")
    await session.dispatch(None)
    assert session.child is not previous and session.child.alive


async def test_handshake_cannot_publish_candidate_if_release_changes(
    rig,
    session,
    monkeypatch,
):
    install(rig)
    baseline = manager.Child.verify

    async def switch(self, *args):
        result = await baseline(self, *args)
        install(rig, "c")
        return result

    monkeypatch.setattr(manager.Child, "verify", switch)
    with pytest.raises(manager.Rejected, match="安装发生变化"):
        await session.dispatch(None)
    assert rig.procs[0].returncode is None and rig.procs[-1].returncode == 0


def test_reject_dirty_release_and_forged_short_identity():
    bad = build()
    bad["commit"] = "b" * 40
    with pytest.raises(manager.Rejected):
        manager.identity(bad)
    with pytest.raises(manager.Rejected):
        manager.identity({**build(), "dirty": True})
    with pytest.raises(manager.Rejected):
        manager.match(build(), {**build(), "package_sha256": "a" * 12 + "c" * 52}, "MCP")
