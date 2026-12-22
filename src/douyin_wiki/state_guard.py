"""Database format 17. Fence cached version-16 services as well as new starts."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import uuid
import weakref
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from .errors import JobStateError

LEGACY = ("jobs", "job_events", "favorites_runs", "favorites_items")
SCHEMA = """
CREATE TABLE IF NOT EXISTS state_runtime (
 id INTEGER PRIMARY KEY CHECK(id=1), epoch TEXT NOT NULL,
 mode TEXT NOT NULL CHECK(mode IN ('active','staged','maintenance')),
 ever_opened INTEGER NOT NULL, backup_id TEXT, instance TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS favorites_daily_evidence (
 id INTEGER PRIMARY KEY CHECK(id=1), account TEXT NOT NULL, revision TEXT NOT NULL,
 proof TEXT NOT NULL, valid INTEGER NOT NULL, invalid_reason TEXT
);
CREATE TABLE IF NOT EXISTS favorites_daily_schedule (
 id INTEGER PRIMARY KEY CHECK(id=1), account TEXT NOT NULL, enabled INTEGER NOT NULL,
 activation TEXT NOT NULL, timezone TEXT NOT NULL, daily_time TEXT NOT NULL,
 start INTEGER NOT NULL, next_day TEXT NOT NULL, next_us INTEGER NOT NULL, gateway TEXT,
 auth_paused INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS favorites_daily_runs (
 id TEXT PRIMARY KEY, parent_id TEXT UNIQUE REFERENCES jobs_v17(id) ON DELETE SET NULL,
 account TEXT NOT NULL, day TEXT NOT NULL, zone TEXT NOT NULL, origin TEXT NOT NULL,
 activation TEXT, request_id TEXT UNIQUE, proof_revision TEXT NOT NULL,
 progress TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0, next_us INTEGER,
 receipt TEXT, archived INTEGER NOT NULL DEFAULT 0, review_reason TEXT, request_key TEXT,
 UNIQUE(activation,day)
);
CREATE INDEX IF NOT EXISTS idx_favorites_due ON favorites_daily_runs(next_us);
CREATE TABLE IF NOT EXISTS favorites_daily_reads (
 run_id TEXT NOT NULL REFERENCES favorites_daily_runs(id), stage INTEGER NOT NULL,
 attempt INTEGER NOT NULL, pass INTEGER NOT NULL, position INTEGER NOT NULL,
 data TEXT NOT NULL, PRIMARY KEY(run_id,stage,attempt,pass,position)
);
CREATE TABLE IF NOT EXISTS favorites_daily_items (
 account TEXT NOT NULL, work_id TEXT NOT NULL, collected_us INTEGER NOT NULL,
 day TEXT NOT NULL, data TEXT NOT NULL, first_seen INTEGER NOT NULL,
 run_id TEXT NOT NULL REFERENCES favorites_daily_runs(id), entry_id TEXT,
 PRIMARY KEY(account,work_id,collected_us)
);
CREATE INDEX IF NOT EXISTS idx_favorites_day ON favorites_daily_items(account,day);
"""
REQUIRED = {name + "_v17" for name in LEGACY} | {
    "state_runtime",
    "favorites_daily_evidence",
    "favorites_daily_schedule",
    "favorites_daily_items",
    "favorites_daily_reads",
    "favorites_daily_runs",
    "entries",
}


def directory_lock(path: Path, *, exclusive: bool) -> int:
    fd = os.open(path, os.O_RDONLY)
    try:
        kind = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(fd, kind | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise JobStateError("状态库仍在使用或维护中") from exc
    return fd


def hold_shared(owner, path):
    fd = directory_lock(path, exclusive=False)
    return weakref.finalize(owner, os.close, fd)


def statements(conn, script):
    sql = ""
    for line in script.splitlines(keepends=True):
        sql += line
        if sqlite3.complete_statement(sql):
            conn.execute(sql)
            sql = ""
    if sql.strip():
        raise JobStateError("状态库建表语句不完整")


def _tables(conn):
    return {
        r[1]
        for r in conn.execute("PRAGMA table_list")
        if r[0] == "main" and r[2] == "table" and not r[1].startswith("sqlite_")
    }


@lru_cache(maxsize=1)
def required_columns():
    from .database import SCHEMA as BASE_SCHEMA
    from .favorites_store import FAVORITES_SCHEMA

    with closing(sqlite3.connect(":memory:")) as ref:
        for script in (BASE_SCHEMA, FAVORITES_SCHEMA, SCHEMA):
            statements(ref, script)
        return {name: ref.execute(f"PRAGMA table_info({name})").fetchall() for name in REQUIRED}


def _guards(tables):
    for table in tables:
        # Only ordinary tables. FTS5 virtual and shadow tables are SQLite-managed.
        quoted = table.replace('"', '""')
        for verb in ("INSERT", "UPDATE", "DELETE"):
            name = f"guard_{table}_{verb}"
            condition = (
                "douku_admin() IS NOT 1"
                if table == "state_runtime"
                else "COALESCE((SELECT epoch=douku_epoch() AND mode='active' "
                "FROM state_runtime WHERE id=1),0)=0"
            )
            sql = (
                f'CREATE TRIGGER "{name.replace(chr(34), chr(34) * 2)}" BEFORE {verb} '
                f'ON "{quoted}" WHEN {condition} '
                "BEGIN SELECT RAISE(ROLLBACK,'incompatible state writer'); END"
            )
            yield name, sql


def install(conn, *, backup_id=None):
    epoch = uuid.uuid4().hex
    mode = "staged" if backup_id else "active"
    conn.execute(
        "INSERT INTO state_runtime VALUES(1,?,?,?,?,?)",
        (epoch, mode, int(not backup_id), backup_id, uuid.uuid4().hex),
    )
    conn.create_function("douku_epoch", 0, lambda: epoch)
    for _, sql in _guards(_tables(conn)):
        conn.execute(sql)
    return epoch


def guard_rebuilt_tables(conn):
    """Only called after verifying every table that existed before initialization."""
    existing = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    for name, sql in _guards(_tables(conn)):
        if name not in existing:
            conn.execute(sql)


def verify(conn, *, active=True):
    tables = _tables(conn)
    objects = dict(conn.execute("SELECT name,sql FROM sqlite_master"))
    if not tables >= REQUIRED or set(LEGACY) & objects.keys():
        raise JobStateError("状态库表不完整或含旧队列表")
    for name, expected in required_columns().items():
        if list(map(tuple, conn.execute(f"PRAGMA table_info({name})"))) != expected:
            raise JobStateError(f"状态库列定义异常 {name}")
    for name, expected in _guards(tables):
        if objects.get(name) != expected:
            raise JobStateError(f"状态库写入保护异常 {name}")
    row = conn.execute(
        "SELECT epoch,mode,ever_opened,backup_id FROM state_runtime "
        "WHERE id=1 AND length(instance)=32 AND length(epoch)=32"
    ).fetchone()
    if not row or (active and (row[1] != "active" or row[2] != 1)):
        raise JobStateError("状态库尚未开放写入或正在只读维护")
    return row


def bind(conn, epoch):
    row = conn.execute(
        "SELECT epoch,mode,instance FROM state_runtime WHERE id=1 AND ever_opened=1"
    ).fetchone()
    if not row or row[1] != "active" or (epoch and (row[0], row[2]) != epoch):
        raise JobStateError("状态库代次已变化或正在维护")
    current = row[0]
    conn.create_function("douku_epoch", 0, lambda: current)
    conn.create_function("douku_admin", 0, lambda: 0)
    return current, row[2]
