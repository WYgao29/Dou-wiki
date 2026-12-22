"""Explicit offline format switch. No CLI, no default paths, no startup migration.

The caller owns the stopped-process inventory (including cached MCP hosts).
No supervisor or no proof of quiescence means no switch. The lab supplies its
own process set. Never use a heartbeat as a substitute for that inventory.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import closing, contextmanager
from pathlib import Path

from . import state_guard as guard
from .errors import JobStateError
from .vault import VaultWriter

DB = Path(".douyin-wiki/state.sqlite3")


def _matches_v16_layout(table: str, actual: list[tuple], expected: list[tuple]) -> bool:
    """Accept fresh tables and the exact ALTER TABLE layouts produced by v16."""
    if actual == expected:
        return True
    appended = {
        "research_topics": ("creation_digest",),
        "topic_artifacts": ("note_type", "open_questions_json"),
    }.get(table)
    if not appended:
        return False
    # Only the column ordinal changes. Preserve the complete table_info
    # definition, including defaults, nullability and primary key membership.
    ordered = [col for col in expected if col[1] not in appended]
    ordered.extend(col for name in appended for col in expected if col[1] == name)
    return actual == [(i, *col[1:]) for i, col in enumerate(ordered)]


def _check(conn, version):
    if conn.execute("PRAGMA user_version").fetchone()[0] != version:
        raise JobStateError("状态库版本不匹配")
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or (
        conn.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise JobStateError("状态库完整性校验失败")


def _file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _files(root):
    ignored = {DB, Path(f"{DB}-wal"), Path(f"{DB}-shm"), Path(f"{DB}-journal")}
    files = {}
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if path.is_symlink():
            raise JobStateError("恢复点包含符号链接，停止切换")
        if rel not in ignored and path.is_file():
            files[str(rel)] = _file_hash(path)
    return files


def _database(path, mode="rw"):
    return closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=0))


@contextmanager
def _exclusive(root: Path, quiescent: Callable[[], bool]):
    if not quiescent() or not root.is_absolute() or not (root / DB).is_file():
        raise JobStateError("无法确认旧进程已退出或缺少状态库")
    if (root / DB).resolve() != root.resolve() / DB:
        raise JobStateError("状态库路径异常")
    fd = guard.directory_lock((root / DB).parent, exclusive=True)
    try:
        vault = VaultWriter(root)
        with vault.entry_operations_locked(blocking=False) as owned:
            if not owned:
                raise JobStateError("资料仍在写入")
            with vault.locked(blocking=False) as locked, _database(root / DB) as conn:
                if not locked or not quiescent():
                    raise JobStateError("仍有运行进程")
                state = (root / DB).parent
                if (state / "file-publication").exists() or any(
                    f.is_file() for f in (state / "daily-publications").rglob("*")
                ):
                    raise JobStateError("存在未恢复的文件发布")
                for directory in (state / "trash/entries").glob("*"):
                    if not directory.is_dir():
                        continue
                    manifest = directory / "manifest.json"
                    if (
                        not manifest.is_file()
                        or (directory / "manifest.json.tmp").exists()
                        or json.loads(manifest.read_bytes()).get("phase", "completed")
                        != "completed"
                    ):
                        raise JobStateError("存在未完成的废纸篓操作")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("BEGIN IMMEDIATE")
                with conn:
                    yield conn
                    if not quiescent():
                        raise JobStateError("检测到进程重新连接")
    finally:
        os.close(fd)


def stage(root: Path, backup: Path, *, quiescent: Callable[[], bool]):
    """Capture the whole file set and a consistent WAL-aware SQLite snapshot."""
    if backup.resolve().is_relative_to(root.resolve()) or backup.exists():
        raise JobStateError("恢复点必须是库外的新目录")
    with _exclusive(root, quiescent) as conn:
        _check(conn, 16)
        from .collection_store import COLLECTION_SCHEMA
        from .daily_report_store import DAILY_REPORT_SCHEMA
        from .database import AUTH_SESSIONS_SCHEMA, SCHEMA
        from .favorites_store import FAVORITES_SCHEMA
        from .tags import TAG_SCHEMA

        with closing(sqlite3.connect(":memory:")) as reference:
            for schema in (
                SCHEMA,
                FAVORITES_SCHEMA,
                TAG_SCHEMA,
                COLLECTION_SCHEMA,
                DAILY_REPORT_SCHEMA,
                AUTH_SESSIONS_SCHEMA,
            ):
                guard.statements(reference, schema)
            counts = {}
            for name in guard._tables(reference):
                table = name.removesuffix("_v17")
                expected = reference.execute(f"PRAGMA table_info({name})").fetchall()
                actual = conn.execute(f"PRAGMA table_info({table})").fetchall()
                if not _matches_v16_layout(table, actual, expected):
                    raise JobStateError(f"旧版表结构异常 {table}")
                counts[table] = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        if conn.execute("SELECT 1 FROM jobs WHERE locked_at IS NOT NULL").fetchone():
            raise JobStateError("存在未结束的任务租约")
        if conn.execute(
            "SELECT 1 FROM favorites_runs WHERE json_extract(options_json,"
            "'$.source') IN ('daily','backfill')"
        ).fetchone():
            raise JobStateError("旧库包含未识别的日期任务")
        backup.mkdir(mode=0o700)
        files = _files(root)
        for rel in files:
            path = backup / "vault" / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / rel, path)
        dest = backup / "vault" / DB
        dest.parent.mkdir(parents=True, exist_ok=True)
        with _database(root / DB, "ro") as src, _database(dest, "rwc") as copy:
            src.backup(copy)
            _check(copy, 16)
            copy.execute("PRAGMA journal_mode=DELETE")
        if files != _files(backup / "vault") or files != _files(root):
            raise JobStateError("备份时文件发生变化")
        manifest = json.dumps({"files": files, "db": _file_hash(dest)}, sort_keys=True).encode()
        (backup / "manifest.json").write_bytes(manifest)
        for table in guard.LEGACY:
            conn.execute(f"ALTER TABLE {table} RENAME TO {table}_v17")
        for table, count in counts.items():
            name = table + "_v17" if table in guard.LEGACY else table
            if conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0] != count:
                raise JobStateError("任务记录数发生变化")
        guard.statements(conn, guard.SCHEMA)
        guard.install(conn, backup_id=hashlib.sha256(manifest).hexdigest())
        conn.execute("PRAGMA user_version=17")
        guard.verify(conn, active=False)
        _check(conn, 17)
        if _files(root) != files:
            raise JobStateError("切换期间资料发生变化")


def set_mode(root: Path, mode: str, *, quiescent: Callable[[], bool]):
    """Only the maintenance owner can open writes or freeze an opened 17 database."""
    with _exclusive(root, quiescent) as conn:
        _check(conn, 17)
        _, current, opened, _ = guard.verify(conn, active=False)
        if (current, mode) not in {
            ("staged", "active"),
            ("active", "maintenance"),
            ("maintenance", "active"),
        }:
            raise JobStateError("不允许的维护状态切换")
        conn.create_function("douku_admin", 0, lambda: 1)
        conn.execute(
            "UPDATE state_runtime SET epoch=?,mode=?,ever_opened=?",
            (uuid.uuid4().hex, mode, int(opened or mode == "active")),
        )


def rollback_unopened(root: Path, backup: Path, *, quiescent: Callable[[], bool]):
    """An unchanged paired tree needs no overwrites. Refuse even one changed file."""
    with _exclusive(root, quiescent) as conn:
        _check(conn, 17)
        _, mode, opened, backup_id = guard.verify(conn, active=False)
        if (
            mode != "staged"
            or opened
            or conn.execute("SELECT 1 FROM favorites_daily_runs").fetchone()
        ):
            raise JobStateError("已开放写入或存在日期批次，禁止降级，请进入只读维护")
        manifest = backup / "manifest.json"
        if not manifest.is_file() or _file_hash(manifest) != backup_id:
            raise JobStateError("恢复点标识不匹配")
        saved = json.loads(manifest.read_bytes())
        tree = backup / "vault"
        if (
            _file_hash(tree / DB) != saved["db"]
            or _files(tree) != saved["files"]
            or _files(root) != saved["files"]
        ):
            raise JobStateError("恢复点或资料文件已经变化")
        with _database(tree / DB, "ro") as src:
            _check(src, 16)
            if not quiescent():
                raise JobStateError("存在运行进程")
            # SQLite backup requires an idle destination. All maintenance and
            # Vault locks remain held, and the staged DB rejects normal writers.
            conn.rollback()
            src.backup(conn)
            _check(conn, 16)


@contextmanager
def readonly(root: Path):
    fd = guard.directory_lock((root / DB).parent, exclusive=False)
    try:
        with _database(root / DB, "ro") as conn:
            conn.execute("PRAGMA query_only=ON")
            _check(conn, 17)
            if guard.verify(conn, active=False)[1] != "maintenance":
                raise JobStateError("当前不在只读维护模式")
            yield conn
    finally:
        os.close(fd)
