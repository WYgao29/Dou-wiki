"""Keep a local MCP stdio connection across compatible douyin-wiki wheel upgrades.

Run with the installed interpreter, outside the application package. Only the child imports
douyin_wiki. The parent owns the client stream, never retries a forwarded request, and never
logs arguments, tool responses, or the contents of the user's library.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import http.client
import json
import os
import re
import sqlite3
import subprocess
import sys
import sysconfig
import time
import tomllib
import uuid
import zipfile
from contextlib import closing, suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

STATE = Path(sys.prefix) / "var" / "douyin-wiki-mcp"
MANIFEST = Path(sysconfig.get_path("purelib")) / "douyin_wiki" / "_build.json"
MAX_LINE = 128 * 1024 * 1024
CHECK_TIMEOUT = 30
POLL = 1.0
Json = dict[str, Any]


class Rejected(Exception):
    """Messages here are safe to return to clients."""


class Incompatible(Rejected):
    """The client's cached tools cannot safely describe this release."""


def require(condition, message):
    if not condition:
        raise Rejected(message)


def atomic_json(path: Path, data: Json | str):
    tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def lock(path: Path, mode: int):
    stream = path.open("a+b")
    try:
        fcntl.flock(stream, mode | fcntl.LOCK_NB)
        return stream
    except BaseException:
        stream.close()
        raise


def identity(data: Json) -> str:
    commit = data.get("commit") or ""
    digest = data.get("package_sha256") or ""
    require(
        data.get("dirty") is False
        and re.fullmatch("[0-9a-f]{40}", commit)
        and re.fullmatch("[0-9a-f]{64}", digest)
        and data.get("build_id") == f"{commit[:12]}.{digest[:12]}",
        "安装包的构建信息缺失或文件有改动，请核对安装包。",
    )
    return data["build_id"]


def match(expected: Json, actual: Json, source: str):
    require(
        actual
        and all(
            expected[k] == actual.get(k)
            for k in (
                "build_id",
                "package_sha256",
                "commit",
                "dirty",
            )
        ),
        f"{source} 与目标安装包的构建不一致。",
    )


def health(doctor: Json, expected: Json):
    url = urlsplit(doctor["web"]["address"])
    require(
        url.scheme == "http" and url.hostname == "127.0.0.1" and url.port,
        "仅支持本机抖库 Web 服务。",
    )
    with closing(http.client.HTTPConnection("127.0.0.1", url.port, timeout=3)) as conn:
        conn.request("GET", "/api/system/health")
        response = conn.getresponse()
        require(response.status == 200, "抖库健康检查暂不可用。")
        info = json.loads(response.read(1024 * 1024))
    for key in ("web", "worker"):
        require(info[key].get("running") is True, f"{key} 尚未就绪。")
        match(expected, info[key]["build"], key)
    require(not info["worker"].get("reload_requested_at"), "后台正在重载。")


def sample_job(database: Path):
    # Only pick identifiers from a finished, unshared capture. No review or import refresh.
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        require(
            db.execute("PRAGMA user_version").fetchone()[0] == 17,
            "状态库版本变化，请检查升级说明并重新加载 MCP。",
        )
        return db.execute("""
            SELECT j.id, e.id FROM jobs_v17 j
            JOIN entries e ON e.id = json_extract(j.result_json, '$.entry_id')
            WHERE j.status = 'completed' AND j.kind = 'capture'
              AND json_extract(j.artifacts_json, '$.shared_capture_job_id') IS NULL
            ORDER BY j.created_at DESC LIMIT 1
        """).fetchone()


def encode(data: Json) -> bytes:
    return (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def emit(data: Json):
    sys.stdout.buffer.write(encode(data))
    sys.stdout.buffer.flush()


def reject(message: Json, reason: str):
    if "id" in message:
        emit({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32001, "message": reason}})


class Child:
    """Private handshake and diagnostics, followed by transparent forwarding."""

    def __init__(self, process):
        self.process = process
        self.pending = {}
        self.callbacks = set()
        self.reader = None
        self.waiting = None

    @classmethod
    async def start(cls):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-IB",
            "-m",
            "douyin_wiki.mcp_server",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            limit=MAX_LINE,
        )
        return cls(proc)

    async def send(self, data):
        self.process.stdin.write(encode(data))
        await self.process.stdin.drain()

    async def rpc(self, method, params):
        seq = uuid.uuid4().hex
        await self.send({"jsonrpc": "2.0", "method": method, "params": params, "id": seq})
        while line := await self.process.stdout.readline():
            msg = json.loads(line)
            if "id" not in msg:
                continue
            if msg.get("method") == "ping":
                await self.send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
                continue
            require(msg["id"] == seq and "result" in msg, f"新进程未通过 {method} 检查。")
            return msg["result"]
        raise Rejected("抖库进程在检查期间退出。")

    async def tool(self, name, **args):
        result = await self.rpc("tools/call", {"name": name, "arguments": args})
        require(
            not result.get("isError") and "structuredContent" in result, f"抖库 {name} 验证失败。"
        )
        return result["structuredContent"]

    async def initialize(self, params):
        self.hello = await self.rpc("initialize", params)
        await self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools = []
        cursor = {}
        while True:
            page = await self.rpc("tools/list", cursor)
            tools.extend(page["tools"])
            if not page.get("nextCursor"):
                break
            cursor = {"cursor": page["nextCursor"]}
        catalog = {t["name"]: t for t in tools}
        require(
            len(catalog) == len(tools) and {"doctor", "get_job", "get_entry"} <= catalog.keys(),
            "抖库工具清单不完整。",
        )
        self.tool_count = len(tools)
        fields = ("protocolVersion", "capabilities", "instructions")
        surface = [*(self.hello.get(k) for k in fields), catalog]
        return hashlib.sha256(json.dumps(surface, sort_keys=True).encode()).hexdigest()

    async def verify(self, expected: Json, library: Path, read_sample: bool):
        diag = await self.tool("doctor")
        match(expected, diag["build"], "MCP")
        require(Path(diag["vault"]["path"]).resolve() == library, "知识库路径不一致。")
        database = library / ".douyin-wiki/state.sqlite3"
        require(
            Path(diag["database"]["path"]).resolve() == database.resolve() and database.is_file(),
            "状态库路径不一致或不可用。",
        )
        try:
            await asyncio.to_thread(health, diag, expected)
        except (OSError, http.client.HTTPException, Rejected):
            if read_sample:
                raise
            # At login Codex can start before the two LaunchAgents. Keep the handshake
            # and doctor available, but hold back business calls until both are ready.
            self.waiting = (diag, expected)
            return "waiting"
        if not read_sample:
            return "not_requested"
        sample = await asyncio.to_thread(sample_job, database)
        if not sample:
            return "empty"
        job_id, entry_id = sample
        job = await self.tool("get_job", job_id=job_id, gateway_protocol=2)
        require(
            job.get("job_id") == job_id
            and job.get("gateway_protocol") == 2
            and job.get("status") == "completed"
            and job["result"].get("entry_id") == entry_id,
            "MCP 任务读取验证失败。",
        )
        data = await self.tool("get_entry", entry_id=entry_id, include_documents=False)
        require(data["entry"]["id"] == entry_id, "MCP 资料读取验证失败。")
        return "verified"

    def fail_pending(self):
        for seq, lease in self.pending.items():
            lease.close()
            reject({"id": seq}, "抖库进程意外中断，操作结果未知。请先查询状态，未自动重试。")
        self.pending.clear()

    async def relay(self):
        try:
            while line := await self.process.stdout.readline():
                msg = json.loads(line)
                if "id" in msg:
                    if "method" in msg:
                        self.callbacks.add(msg["id"])
                    else:
                        lease = self.pending.pop(msg["id"], None)
                        if lease is None:
                            continue
                        lease.close()
                emit(msg)
        except (OSError, ValueError):
            pass
        finally:
            self.fail_pending()

    @property
    def alive(self):
        return self.process.returncode is None and self.reader and not self.reader.done()

    async def close(self):
        if self.reader:
            self.reader.cancel()
            with suppress(asyncio.CancelledError):
                await self.reader
        self.fail_pending()
        self.process.stdin.close()
        for action in (None, self.process.terminate, self.process.kill):
            if action and self.process.returncode is None:
                with suppress(ProcessLookupError):
                    action()
            try:
                await asyncio.wait_for(self.process.wait(), 2)
                break
            except TimeoutError:
                continue


def target():
    cfg = Path(os.environ["DOUYIN_WIKI_CONFIG"])
    profile = Path(os.environ["DOUYIN_WIKI_BROWSER_PROFILE"])
    require(cfg.is_absolute() and profile.is_absolute(), "请使用绝对路径配置抖库。")
    with cfg.open("rb") as f:
        vault = Path(tomllib.load(f)["vault_path"]).expanduser()
    require(vault.is_absolute(), "请使用知识库的绝对路径。")
    return vault.resolve(), profile.resolve()


def generation():
    stat = MANIFEST.stat()
    signal = STATE / "refresh"
    return (
        stat.st_ino,
        stat.st_mtime_ns,
        stat.st_size,
        json.loads(signal.read_bytes()) if signal.exists() else "",
    )


class Session:
    def __init__(self):
        self.child: Child | None = None
        self.surface = None
        self.params = None
        self.key = None
        self.paths = target()
        self.report = STATE / f"session-{os.getpid()}.json"
        self.retry_at = 0
        self.error = ""
        self.attempt = None

    def record(self, **values):
        atomic_json(self.report, {"pid": os.getpid(), **values})

    async def refresh(self, key):
        if self.child and (self.child.pending or self.child.callbacks):
            raise Rejected("抖库升级等待在途请求结束，该请求尚未执行。")
        if key == self.attempt and time.monotonic() < self.retry_at:
            raise Rejected(self.error)
        self.attempt = key
        candidate = None
        try:
            expected = json.loads(MANIFEST.read_bytes())
            build = identity(expected)
            if target() != self.paths:
                raise Incompatible("知识库或浏览器目录变化，请重载 MCP。")
            async with asyncio.timeout(CHECK_TIMEOUT):
                candidate = await Child.start()
                surface = await candidate.initialize(self.params)
                if self.surface is not None and surface != self.surface:
                    raise Incompatible("抖库工具定义、协议或服务说明变化，请在客户端重载 MCP。")
                sample = await candidate.verify(expected, self.paths[0], self.surface is not None)
                require(generation() == key and target() == self.paths, "检查期间安装发生变化。")
                require(candidate.process.returncode is None, "抖库新进程已退出。")
        except Exception as exc:
            if candidate:
                await candidate.close()
            self.error = (
                str(exc)
                if isinstance(exc, Rejected)
                else (f"抖库连接检查未通过（{type(exc).__name__}），将自动重试。")
            )
            incompatible = isinstance(exc, Incompatible)
            self.record(error=self.error, refresh=key[-1], incompatible=incompatible)
            self.retry_at = float("inf") if incompatible else time.monotonic() + 5
            raise Rejected(self.error) from None
        old = self.child
        self.child, self.key, self.surface = candidate, key, surface
        self.retry_at = 0
        self.error = ""
        candidate.reader = asyncio.create_task(candidate.relay())
        if old:
            await old.close()
        if candidate.waiting:
            self.record(error="等待 Web 和后台服务。", refresh=key[-1])
        else:
            self.ready(build, sample)

    def ready(self, build, sample):
        self.record(
            build_id=build,
            child=self.child.process.pid,
            tools=self.child.tool_count,
            refresh=self.key[-1],
            sample=sample,
            verified_at=time.time(),
        )

    async def dispatch(self, msg):
        method = msg.get("method") if msg is not None else None
        if method == "notifications/initialized":
            return  # Private initialize already finished before the client got the reply.
        if msg is not None and (not method or "id" not in msg):
            # Responses to server requests and notifications (including cancel) must reach
            # the process which owns them, even when an upgrade is waiting.
            child = self.child
            if child and child.alive:
                if method is None:
                    child.callbacks.discard(msg["id"])
                try:
                    await child.send(msg)
                except (BrokenPipeError, ConnectionResetError):
                    await child.close()
                    return
                # The Python MCP dispatcher does not send a result for cancelled requests.
                # Drop late replies and never retry a request that might have reached it.
                if method == "notifications/cancelled":
                    seq = msg.get("params", {}).get("requestId")
                    cancelled = child.pending.pop(seq, None)
                    if cancelled is not None:
                        cancelled.close()
            return
        if method == "initialize":
            require(self.surface is None, "当前 MCP 会话已初始化。")
            self.params = msg["params"]
        if self.params is None:
            if msg:
                reject(msg, "请先初始化 MCP。")
            return
        try:
            lease = lock(STATE / "use.lock", fcntl.LOCK_SH)
        except BlockingIOError:
            raise Rejected("抖库正在升级，该请求尚未执行，请稍后再试。") from None
        try:
            diagnostic = method in ("initialize", "tools/list", "ping") or (
                method == "tools/call" and msg.get("params", {}).get("name") == "doctor"
            )
            require(
                not (STATE / "incomplete").exists()
                or (diagnostic and (method == "initialize" or self.key == generation())),
                "抖库升级未完成，请核对版本后执行验收。",
            )
            key = generation()
            if not self.child or not self.child.alive or self.key != key or self.error:
                await self.refresh(key)
            child = self.child
            if child.waiting and not diagnostic:
                try:
                    await asyncio.to_thread(health, *child.waiting)
                except (OSError, http.client.HTTPException) as exc:
                    raise Rejected("等待 Web 和后台服务启动。") from exc
                self.ready(identity(child.waiting[1]), "not_requested")
                child.waiting = None
            if msg is None:
                return
            if method == "initialize":
                emit({"jsonrpc": "2.0", "id": msg["id"], "result": child.hello})
                return
            require(msg["id"] not in child.pending, "MCP 请求编号重复。")
            child.pending[msg["id"]] = lease
            lease = None  # Held until response, cancellation, or disconnect.
            try:
                await child.send(msg)
            except (BrokenPipeError, ConnectionResetError):
                await child.close()
        finally:
            if lease is not None:
                lease.close()

    async def serve(self):
        loop = asyncio.get_running_loop()
        stream = asyncio.StreamReader(limit=MAX_LINE)
        pipe, _ = await loop.connect_read_pipe(
            lambda: asyncio.StreamReaderProtocol(stream),
            sys.stdin.buffer,
        )
        read = asyncio.create_task(stream.readline())
        try:
            while True:
                done, _ = await asyncio.wait({read}, timeout=POLL)
                msg = None
                if done:
                    line = read.result()
                    if not line:
                        break
                    read = asyncio.create_task(stream.readline())
                    try:
                        msg = json.loads(line)
                        if not isinstance(msg, dict):
                            raise ValueError
                    except ValueError:
                        reject({"id": None}, "无效的 MCP 请求。")
                        continue
                try:
                    await self.dispatch(msg)
                except (OSError, Rejected, ValueError, KeyError) as exc:
                    if msg is not None:
                        reason = str(exc) if isinstance(exc, Rejected) else "安装文件暂不可用。"
                        reject(msg, reason)
        finally:
            read.cancel()
            pipe.close()
            self.report.unlink(missing_ok=True)
            if self.child:
                await self.child.close()


def live_reports():
    reports = {}
    for path in STATE.glob("session-*.json"):
        try:
            data = json.loads(path.read_bytes())
            with lock(path.with_suffix(".lock"), fcntl.LOCK_EX):
                continue  # Stale file from a terminated client, even if its PID was reused.
        except BlockingIOError:
            reports[data["pid"]] = data
        except FileNotFoundError:
            continue
    return reports


def await_reports(pids, nonce, build, timeout):
    until = time.monotonic() + timeout
    reports = {}
    while time.monotonic() < until:
        reports = live_reports()
        require(pids <= reports.keys(), "验收期间原 MCP 会话已退出，请在当前对话重新调用。")
        for p in pids:
            if reports[p].get("refresh") == nonce and reports[p].get("incompatible"):
                raise Rejected(reports[p]["error"])
        if all(
            reports[p].get("refresh") == nonce and reports[p].get("build_id") == build for p in pids
        ):
            return [reports[p] for p in sorted(pids)]
        time.sleep(0.3)
    for p in pids:
        if reports[p].get("error"):
            raise Rejected(reports[p]["error"])
    raise Rejected("等待原 MCP 会话完成验证超时。")


def verify(args):
    # Serialize coordinators separately from calls. Release use.lock before waiting for
    # acknowledgements, so a successful check proves the original sessions switched.
    with lock(STATE / "coordinator.lock", fcntl.LOCK_EX):
        pids = set(live_reports())
        require(pids, "暂无活动连接，请先在 Codex 调用抖库 doctor。")
        nonce = uuid.uuid4().hex
        pending = STATE / "incomplete"
        with lock(STATE / "use.lock", fcntl.LOCK_EX):
            if args.action == "upgrade":
                command = args.command
                if command and command[0] == "--":
                    command = command[1:]
                require(command, "请指定安装并重启 Web 和后台的升级命令。")
                with zipfile.ZipFile(args.wheel) as archive:
                    expected = json.loads(archive.read("douyin_wiki/_build.json"))
                identity(expected)
                require(expected["commit"] == args.commit, "安装包与指定 Git 提交不一致。")
                atomic_json(pending, {"target": args.commit})
                subprocess.run(command, check=True)
            installed = json.loads(MANIFEST.read_bytes())
            build = identity(installed)
            require(installed["commit"] == args.commit, "现用安装包与指定 Git 提交不一致。")
            if args.action == "upgrade":
                match(expected, installed, "安装包")
            atomic_json(STATE / "refresh", nonce)
            pending.unlink(missing_ok=True)
        reports = await_reports(pids, nonce, build, args.timeout)
        print(json.dumps(reports, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("serve", help="为当前客户端保留标准输入输出连接")
    for name in ("verify", "upgrade"):
        sub = commands.add_parser(name)
        sub.add_argument("--commit", required=True, help="目标 Git 提交的完整哈希")
        sub.add_argument("--timeout", type=float, default=60)
        if name == "upgrade":
            sub.add_argument("--wheel", required=True, type=Path)
            sub.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    os.umask(0o077)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        if args.action == "serve":
            path = STATE / f"session-{os.getpid()}.lock"
            with lock(path, fcntl.LOCK_EX):
                try:
                    asyncio.run(Session().serve())
                finally:
                    path.unlink(missing_ok=True)
        else:
            verify(args)
    except BlockingIOError:
        parser.exit(1, "抖库仍有在途请求或另一条升级命令正在运行，请稍后再试。\n")
    except (Rejected, OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        parser.exit(1, (str(exc) if isinstance(exc, Rejected) else type(exc).__name__) + "\n")


if __name__ == "__main__":
    main()
