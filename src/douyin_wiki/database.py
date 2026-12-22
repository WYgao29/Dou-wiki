from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata
import uuid
from collections.abc import Callable, Collection, Iterable
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np

from . import state_guard
from .errors import (
    CreatorNotFoundError,
    EntryNotFoundError,
    JobCancelledError,
    JobLeaseLostError,
    JobStateError,
)
from .models import (
    CANCELLABLE_JOB_STATUSES,
    CaptureRequest,
    CreatorInventoryItem,
    CreatorInventoryResult,
    CreatorInventoryWork,
    CreatorProfile,
    CreatorRecord,
    CreatorWorkAvailability,
    CreatorWorkDecision,
    CreatorWorkRecord,
    EntryRecord,
    InspirationInput,
    JobEvent,
    JobRecord,
    JobStatus,
    ReminderCandidate,
    ResearchTopic,
    RetentionPolicy,
    ReviewIssue,
    SourceKind,
    SourceRevision,
    TopicArtifact,
    TopicSource,
)
from .runtime import LOADED_BUILD
from .time_utils import iso_now, parse_datetime, utc_now

STATE_SCHEMA_VERSION = 17

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs_v17 (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'capture',
    status TEXT NOT NULL,
    progress REAL NOT NULL DEFAULT 0,
    request_json TEXT NOT NULL,
    artifacts_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT '{}',
    error_code TEXT,
    error_message TEXT,
    locked_at TEXT,
    lock_owner TEXT,
    lease_expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs_v17(status, created_at);

CREATE TABLE IF NOT EXISTS job_events_v17 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs_v17(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}',
    acknowledged_at TEXT,
    superseded_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_events_delivery
ON job_events_v17(acknowledged_at, superseded_at, id);

CREATE TABLE IF NOT EXISTS trashed_entry_videos (
    trash_id TEXT PRIMARY KEY, entry_id TEXT NOT NULL, video_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
    id TEXT PRIMARY KEY,
    video_id TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    original_url TEXT NOT NULL,
    canonical_url TEXT NOT NULL,
    raw_path TEXT NOT NULL,
    source_path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    media_status TEXT NOT NULL DEFAULT 'present',
    retention TEXT NOT NULL DEFAULT 'temporary',
    favorite INTEGER NOT NULL DEFAULT 0,
    media_expires_at TEXT,
    summary TEXT NOT NULL DEFAULT '',
    purposes_json TEXT NOT NULL DEFAULT '[]',
    tags_json TEXT NOT NULL DEFAULT '[]',
    data_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entries_video_id ON entries(video_id);
CREATE INDEX IF NOT EXISTS idx_entries_expiry ON entries(retention, media_status, media_expires_at);
CREATE INDEX IF NOT EXISTS idx_entries_favorite ON entries(favorite, updated_at DESC);

CREATE TABLE IF NOT EXISTS research_topics (
    id TEXT PRIMARY KEY,
    creation_digest TEXT,
    title TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT '',
    instructions TEXT NOT NULL DEFAULT '',
    source_revision TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_research_topics_updated
ON research_topics(updated_at DESC);

CREATE TABLE IF NOT EXISTS topic_sources (
    topic_id TEXT NOT NULL REFERENCES research_topics(id) ON DELETE CASCADE,
    entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    source_revision TEXT NOT NULL,
    PRIMARY KEY(topic_id, entry_id),
    UNIQUE(topic_id, position)
);
CREATE INDEX IF NOT EXISTS idx_topic_sources_scope
ON topic_sources(topic_id, enabled, position);

CREATE TABLE IF NOT EXISTS topic_artifacts (
    id TEXT PRIMARY KEY,
    topic_id TEXT NOT NULL REFERENCES research_topics(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind='note'),
    note_type TEXT NOT NULL DEFAULT 'review' CHECK(note_type IN ('review','memo')),
    open_questions_json TEXT NOT NULL DEFAULT '[]',
    title TEXT NOT NULL,
    content_markdown TEXT NOT NULL,
    source_revision TEXT NOT NULL,
    source_revisions_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'current' CHECK(status IN ('current', 'needs_update')),
    prompt_version TEXT NOT NULL,
    user_authored INTEGER NOT NULL DEFAULT 1 CHECK(user_authored=1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_topic_artifacts_topic
ON topic_artifacts(topic_id, created_at DESC);

CREATE TABLE IF NOT EXISTS purposes (
    id TEXT PRIMARY KEY,
    entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_purposes_entry ON purposes(entry_id);

CREATE TABLE IF NOT EXISTS review_issues (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs_v17(id) ON DELETE CASCADE,
    data_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_review_job ON review_issues(job_id, status);

CREATE TABLE IF NOT EXISTS reminders (
    id TEXT PRIMARY KEY,
    entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    data_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'candidate',
    system_id TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reminders_entry ON reminders(entry_id);

CREATE TABLE IF NOT EXISTS chunks (
    id TEXT PRIMARY KEY,
    entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    timestamp_ms INTEGER,
    image_index INTEGER,
    purposes_text TEXT NOT NULL DEFAULT '',
    tags_text TEXT NOT NULL DEFAULT '',
    embedding_json TEXT,
    stale INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_entry ON chunks(entry_id);
CREATE INDEX IF NOT EXISTS idx_chunks_kind ON chunks(kind);

CREATE TABLE IF NOT EXISTS chunk_vectors (
    chunk_id TEXT PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
    embedding BLOB,
    relation_source BLOB,
    relation_target BLOB
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    chunk_id UNINDEXED,
    entry_id UNINDEXED,
    text,
    purposes,
    tags,
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS relations (
    source_entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    target_entry_id TEXT NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    relation_type TEXT NOT NULL,
    reason TEXT NOT NULL,
    confidence REAL NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(source_entry_id, target_entry_id, relation_type)
);

CREATE TABLE IF NOT EXISTS maintenance_runs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    report_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS index_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS creators (
    id TEXT PRIMARY KEY,
    sec_uid TEXT NOT NULL UNIQUE,
    canonical_url TEXT NOT NULL,
    original_url TEXT NOT NULL,
    nickname TEXT NOT NULL,
    folder_path TEXT NOT NULL UNIQUE,
    uid TEXT,
    unique_id TEXT,
    signature TEXT NOT NULL DEFAULT '',
    avatar_path TEXT,
    inspirations_json TEXT NOT NULL DEFAULT '[]',
    reported_work_count INTEGER,
    last_synced_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS creator_works (
    creator_id TEXT NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
    work_id TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    canonical_url TEXT NOT NULL,
    original_url TEXT NOT NULL,
    title TEXT NOT NULL,
    published_at TEXT,
    duration_seconds REAL,
    thumbnail_path TEXT,
    is_pinned INTEGER NOT NULL DEFAULT 0,
    decision TEXT NOT NULL DEFAULT 'pending',
    availability TEXT NOT NULL DEFAULT 'available',
    missing_sync_count INTEGER NOT NULL DEFAULT 0,
    entry_id TEXT REFERENCES entries(id) ON DELETE SET NULL,
    last_job_id TEXT REFERENCES jobs_v17(id) ON DELETE SET NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    PRIMARY KEY(creator_id, work_id)
);
CREATE INDEX IF NOT EXISTS idx_creator_works_decision
ON creator_works(creator_id, decision, availability);

CREATE TABLE IF NOT EXISTS creator_run_items (
    job_id TEXT NOT NULL REFERENCES jobs_v17(id) ON DELETE CASCADE,
    creator_id TEXT NOT NULL REFERENCES creators(id) ON DELETE CASCADE,
    work_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    child_job_id TEXT REFERENCES jobs_v17(id) ON DELETE SET NULL,
    is_new INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(job_id, work_id),
    UNIQUE(job_id, ordinal),
    FOREIGN KEY(creator_id, work_id) REFERENCES creator_works(creator_id, work_id)
        ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_creator_run_items_job ON creator_run_items(job_id, ordinal);


"""

AUTH_SESSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS auth_sessions (
    id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    scope TEXT NOT NULL,
    stage TEXT NOT NULL,
    account_hint TEXT,
    cookie_source_label TEXT,
    error_summary TEXT,
    affected_job_count INTEGER NOT NULL DEFAULT 0,
    retried_job_ids_json TEXT NOT NULL DEFAULT '[]',
    trigger_job_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_channel_updated
ON auth_sessions(channel, updated_at DESC);
"""


_CJK_RANGE = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
# \w also includes Chinese. Split in both directions, e.g. 用Docker运行MaxKB时.
_LEXICAL_PARTS = re.compile(rf"[{_CJK_RANGE}]+|[^\W{_CJK_RANGE}]+")
_LEXICAL_VERSION = "1"
_ACTIVE_CLAIM: ContextVar[tuple[str, str] | None] = ContextVar("active_job_claim", default=None)


def lexical_tokens(value: str) -> list[str]:
    """Return deterministic FTS tokens, including CJK unigrams and bigrams."""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    tokens: list[str] = []
    for match in _LEXICAL_PARTS.finditer(normalized):
        part = match.group(0)
        if re.fullmatch(rf"[{_CJK_RANGE}]+", part):
            tokens.extend(part)
            tokens.extend(part[index : index + 2] for index in range(len(part) - 1))
        else:
            tokens.append(part)
    return list(dict.fromkeys(token for token in tokens if token))


def lexical_document(value: str) -> str:
    return " ".join(lexical_tokens(value))


def identifier_tokens(value: str) -> set[str]:
    """Separate Latin names from adjacent Chinese, keeping model numbers intact."""
    parts = re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKC", value).casefold())
    return {
        part for part in parts if not part.isdigit()
        and (len(part) >= 3 or (len(part) == 2 and not part.isalpha()))
    }


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._epoch = None
        self._release_lock = None
        self._schema_cookie = None

    @contextmanager
    def _open(self) -> Iterable[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def connect(self) -> Iterable[sqlite3.Connection]:
        if self._release_lock is None:
            self._release_lock = state_guard.hold_shared(self, self.path.parent)
        with self._open() as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] != STATE_SCHEMA_VERSION:
                raise JobStateError("不支持此状态库，请先完成初始化")
            cookie = conn.execute("PRAGMA schema_version").fetchone()[0]
            if cookie != self._schema_cookie:
                state_guard.verify(conn)
                self._schema_cookie = cookie
            self._epoch = state_guard.bind(conn, self._epoch)
            yield conn

    @contextmanager
    def claimed_job_updates(self, job_id: str, worker_id: str) -> Iterable[None]:
        """Fence updates made while one worker owns a claimed job."""
        token = _ACTIVE_CLAIM.set((job_id, worker_id))
        try:
            yield
        finally:
            _ACTIVE_CLAIM.reset(token)

    def assert_job_claim(
        self, conn: sqlite3.Connection, job_id: str, *, required: bool = False
    ) -> None:
        active = _ACTIVE_CLAIM.get()
        if required and (not active or active[0] != job_id):
            raise JobLeaseLostError("任务没有有效的 Worker 租约")
        if active and active[0] == job_id:
            row = conn.execute(
                "SELECT 1 FROM jobs_v17 WHERE id=? AND lock_owner=? AND locked_at IS NOT NULL "
                "AND lease_expires_at>?",
                (job_id, active[1], utc_now().isoformat()),
            ).fetchone()
            if row is None:
                raise JobLeaseLostError("任务的 Worker 租约已失效")

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self._release_lock is None:
            self._release_lock = state_guard.hold_shared(self, self.path.parent)
        try:
            self._initialize()
        except BaseException:
            if self._epoch is None:
                self._release_lock()
                self._release_lock = None
            raise

    def _initialize(self) -> None:
        from .collection_store import COLLECTION_SCHEMA
        from .daily_report_store import DAILY_REPORT_SCHEMA, migrate_existing_reports
        from .favorites_store import FAVORITES_SCHEMA
        from .tags import TAG_SCHEMA

        with self._open() as conn:
            conn.execute("BEGIN")
            self._check_state_schema(conn)
            conn.rollback()
            deadline = time.monotonic() + 30
            while True:
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError as exc:
                    # Switching journal mode can report BUSY without honoring the timeout.
                    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
                    if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("BEGIN IMMEDIATE")
            # Recheck after acquiring the write lock: Web and Worker can start together.
            self._check_state_schema(conn)
            fresh = conn.execute("PRAGMA user_version").fetchone()[0] == 0
            if not fresh:
                state_guard.verify(conn)
                state_guard.bind(conn, self._epoch)
            schemas = (
                SCHEMA, TAG_SCHEMA, FAVORITES_SCHEMA, COLLECTION_SCHEMA, AUTH_SESSIONS_SCHEMA,
                DAILY_REPORT_SCHEMA, state_guard.SCHEMA,
            )
            previous_daily_schema = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='creator_daily_reports' AND NOT EXISTS "
                "(SELECT 1 FROM sqlite_master WHERE name='creator_daily_reused_entries')"
            ).fetchone()
            previous_creator_projection = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='creator_daily_reports' AND NOT EXISTS "
                "(SELECT 1 FROM sqlite_master WHERE name='creator_daily_profile_pending')"
            ).fetchone()
            for schema in schemas:
                state_guard.statements(conn, schema)
            if fresh:
                state_guard.install(conn)
            else:
                state_guard.guard_rebuilt_tables(conn)
            # Only the full-text projection needs new word boundaries. Existing
            # embeddings and chunk IDs stay valid, including in a v3 index.
            if not conn.execute(
                "SELECT 1 FROM index_metadata WHERE key='lexical_version' AND value=?",
                (_LEXICAL_VERSION,),
            ).fetchone():
                if conn.execute("SELECT 1 FROM chunks LIMIT 1").fetchone():
                    self._rebuild_fts_conn(conn)
                self._set_index_metadata_conn(conn, "lexical_version", _LEXICAL_VERSION)
            topic_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(research_topics)")
            }
            if "creation_digest" not in topic_columns:
                conn.execute("ALTER TABLE research_topics ADD COLUMN creation_digest TEXT")
            note_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(topic_artifacts)")
            }
            if "note_type" not in note_columns:
                conn.execute(
                    "ALTER TABLE topic_artifacts ADD COLUMN note_type TEXT NOT NULL "
                    "DEFAULT 'review' CHECK(note_type IN ('review','memo'))"
                )
            if "open_questions_json" not in note_columns:
                conn.execute(
                    "ALTER TABLE topic_artifacts ADD COLUMN open_questions_json TEXT "
                    "NOT NULL DEFAULT '[]'"
                )
            daily_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(creator_daily_reports)")
            }
            if "file_index" not in daily_columns:
                conn.execute(
                    "ALTER TABLE creator_daily_reports ADD COLUMN file_index INTEGER NOT NULL "
                    "DEFAULT 0"
                )
                conn.execute("UPDATE creator_daily_reports SET dirty=1")
            if "detached_markdown" not in daily_columns:
                conn.execute("ALTER TABLE creator_daily_reports ADD COLUMN detached_markdown TEXT")
            if previous_daily_schema:
                migrate_existing_reports(conn)
            if previous_creator_projection:
                # Older Workers could save the profile, fail writing its documents, and stop.
                conn.execute(
                    """INSERT OR IGNORE INTO creator_daily_profile_pending
                       SELECT c.id FROM jobs_v17 j JOIN creators c
                       ON c.id=json_extract(j.artifacts_json,'$.creator_id')
                       WHERE j.kind='creator_import' AND j.status='failed'
                       AND j.error_code='internal_error'
                       AND json_extract(j.artifacts_json,'$.creator_action')='daily_report'"""
                )
                conn.execute(
                    "INSERT OR IGNORE INTO creator_daily_index_pending "
                    "SELECT 1 FROM creator_daily_profile_pending LIMIT 1"
                )
            for row in conn.execute(
                "SELECT tags_json, created_at FROM entries WHERE status='active'"
            ):
                self._remember_tags_conn(conn, json.loads(row["tags_json"]), row["created_at"])
            self._retire_undeliverable_events_conn(conn)
            conn.execute(f"PRAGMA user_version={STATE_SCHEMA_VERSION}")
            state_guard.verify(conn)
            epoch = state_guard.bind(conn, self._epoch)
        self._epoch = epoch

    @staticmethod
    def _check_state_schema(conn: sqlite3.Connection) -> None:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        existing = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') "
            "AND name NOT LIKE 'sqlite_%' LIMIT 1"
        ).fetchone()
        if version not in (0, STATE_SCHEMA_VERSION) or (version == 0 and existing):
            raise JobStateError(
                f"不支持此状态库（版本 {version}）；精简版只接受空库或版本 {STATE_SCHEMA_VERSION}，"
                "请使用新的空知识库。"
            )

    def capture_parent_ids(self, child_id: str) -> list[str]:
        with self.connect() as conn:
            ids = {
                r[0]
                for r in conn.execute(
                    "SELECT i.parent_id FROM favorites_items_v17 i JOIN favorites_runs_v17 f ON "
                    "f.parent_id=i.parent_id "
                    "WHERE i.child_id=? AND f.confirmed=1 UNION "
                    "SELECT i.parent_id FROM collection_run_items i JOIN collection_runs "
                    "c ON c.parent_id=i.parent_id "
                    "WHERE i.child_id=? AND c.confirmed=1 UNION "
                    "SELECT job_id FROM creator_run_items WHERE child_job_id=?",
                    (child_id, child_id, child_id),
                )
            }
            # Older creator runs may lack an unambiguous per-work child link; retain protection.
            for row in conn.execute(
                "SELECT id,result_json FROM jobs_v17 WHERE kind='creator_import'"):
                if child_id in json.loads(row["result_json"]).get("child_job_ids", []):
                    ids.add(row["id"])
        return sorted(ids)

    def batch_child_ids(self, parent_id: str) -> list[str]:
        """Read actual associations, retaining pre-migration creator snapshots."""
        with self.connect() as conn:
            ids = {
                r[0]
                for r in conn.execute(
                    "SELECT child_id FROM favorites_items_v17 WHERE parent_id=? "
                    "AND child_id IS NOT NULL "
                    "UNION SELECT child_id FROM collection_run_items WHERE parent_id=? "
                    "AND child_id IS NOT NULL "
                    "UNION SELECT child_job_id FROM creator_run_items WHERE job_id=? "
                    "AND child_job_id IS NOT NULL",
                    (parent_id, parent_id, parent_id),
                )
            }
        parent = self.get_job(parent_id)
        if parent.kind == "creator_import":
            ids.update(parent.result.get("child_job_ids", []))
        return sorted(ids)

    def has_unfinished_collection_jobs(self) -> bool:
        terminal = {
            JobStatus.COMPLETED,
            JobStatus.COMPLETED_WITH_WARNINGS,
            JobStatus.CANCELLED,
            JobStatus.FAILED,
        }
        return any(
            job.status not in terminal and not job.artifacts.get("user_deleted")
            for job in self.list_jobs(kinds={"collection_import"}, limit=None)
        )

    def mark_capture_creator_links(self, child_id: str, entry_id: str) -> list[str]:
        """Publish every creator relation even when another batch owns the capture."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT creator_id,work_id FROM creator_run_items WHERE child_job_id=?",
                (child_id,),
            ).fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE creator_works SET decision='imported',entry_id=?,"
                    "availability='available' "
                    "WHERE creator_id=? AND work_id=?",
                    (entry_id, row[0], row[1]),
                )
        return sorted({r[0] for r in rows})

    @staticmethod
    def _rebuild_fts_conn(conn: sqlite3.Connection) -> None:
        conn.execute("DELETE FROM chunks_fts")
        rows = conn.execute(
            "SELECT id, entry_id, text, purposes_text, tags_text FROM chunks"
        )
        conn.executemany(
            """INSERT INTO chunks_fts(chunk_id, entry_id, text, purposes, tags)
               VALUES (?, ?, ?, ?, ?)""",
            (
                (
                    row["id"],
                    row["entry_id"],
                    lexical_document(row["text"]),
                    lexical_document(row["purposes_text"]),
                    lexical_document(row["tags_text"]),
                )
                for row in rows
            ),
        )


    def _retire_undeliverable_events_conn(self, conn: sqlite3.Connection) -> None:
        """Hide legacy route-less events and obsolete events from the delivery queue."""
        now = iso_now()
        rows = conn.execute(
            """SELECT e.id, e.job_id, j.request_json
               FROM job_events_v17 e JOIN jobs_v17 j ON j.id=e.job_id
               WHERE e.acknowledged_at IS NULL AND e.superseded_at IS NULL
               ORDER BY e.id DESC"""
        ).fetchall()
        latest_routed_job: set[str] = set()
        retire: list[int] = []
        for row in rows:
            request = CaptureRequest.model_validate_json(row["request_json"])
            if request.gateway_context is None or row["job_id"] in latest_routed_job:
                retire.append(row["id"])
            else:
                latest_routed_job.add(row["job_id"])
        if retire:
            conn.executemany(
                "UPDATE job_events_v17 SET superseded_at=? WHERE id=?",
                [(now, event_id) for event_id in retire],
            )

    def create_job(
        self,
        request: CaptureRequest,
        *,
        kind: str = "capture",
        artifacts: dict[str, Any] | None = None,
        status: JobStatus = JobStatus.QUEUED,
        progress: float = 0,
    ) -> JobRecord:
        with self.connect() as conn:
            job_id = self._insert_job_conn(
                conn, request, kind=kind, artifacts=artifacts, status=status, progress=progress
            )
        return self.get_job(job_id)

    @staticmethod
    def _insert_job_conn(
        conn: sqlite3.Connection,
        request: CaptureRequest,
        *,
        kind: str = "capture",
        artifacts: dict[str, Any] | None = None,
        status: JobStatus = JobStatus.QUEUED,
        progress: float = 0,
    ) -> str:
        job_id, now = uuid.uuid4().hex, iso_now()
        conn.execute(
            """INSERT INTO jobs_v17
                   (id, kind, status, progress, request_json, artifacts_json, result_json,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, '{}', ?, ?)""",
            (
                job_id,
                kind,
                status.value,
                max(0.0, min(1.0, progress)),
                request.model_dump_json(),
                json.dumps(artifacts or {}, ensure_ascii=False),
                now,
                now,
            ),
        )
        return job_id

    def get_or_create_active_job(
        self,
        request: CaptureRequest,
        *,
        kind: str,
        artifacts: dict[str, Any],
        match_artifact: str,
        new_job_id: str | None = None,
    ) -> JobRecord:
        """Atomically reuse a matching unfinished job or create it."""
        terminal_statuses = (
            JobStatus.COMPLETED.value,
            JobStatus.COMPLETED_WITH_WARNINGS.value,
            JobStatus.FAILED.value,
        )
        job_id = new_job_id or uuid.uuid4().hex
        now = iso_now()
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """SELECT * FROM jobs_v17
                   WHERE kind=? AND status NOT IN (?, ?, ?)
                   ORDER BY created_at DESC""",
                (kind, *terminal_statuses),
            ).fetchall()
            expected = artifacts.get(match_artifact)
            for row in rows:
                if row["status"] == JobStatus.CANCELLED.value:
                    continue
                existing_artifacts = json.loads(row["artifacts_json"])
                if (
                    kind == "capture"
                    and match_artifact == "work_id"
                    and not existing_artifacts.get("work_id")
                ):
                    from .adapters.share import extract_work_identity

                    identity = extract_work_identity(json.loads(row["request_json"])["share_text"])
                    existing_artifacts["work_id"] = (existing_artifacts.get("resolved") or {}).get(
                        "video_id"
                    ) or (identity[0] if identity else None)
                if existing_artifacts.get(match_artifact) == expected:
                    return self._job_from_row(row)
            conn.execute(
                """INSERT INTO jobs_v17
                   (id, kind, status, progress, request_json, artifacts_json, result_json,
                    created_at, updated_at)
                   VALUES (?, ?, ?, 0, ?, ?, '{}', ?, ?)""",
                (
                    job_id,
                    kind,
                    JobStatus.QUEUED.value,
                    request.model_dump_json(),
                    json.dumps(artifacts, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return self.get_job(job_id)

    def create_reanalysis_job(
        self,
        entry: EntryRecord,
        *,
        force: bool = False,
        gateway_context: Any = None,
        data: dict[str, Any] | None = None,
    ) -> JobRecord:
        """Queue analysis-only work while reusing immutable captured evidence."""
        request = CaptureRequest(
            share_text=entry.original_url,
            inspirations=entry.inspirations,
            gateway_context=gateway_context,
        )
        source = data or self.get_entry_data(entry.id)
        artifacts = {
            "reanalyze_entry_id": entry.id,
            "force": force,
            "metadata": source.get("metadata", {}),
            "transcript_raw": source.get("transcript_raw", []),
            "transcript_corrected": source.get("transcript_corrected")
            or source.get("transcript_raw", []),
            "ocr": source.get("ocr", []),
        }
        job_id = uuid.uuid4().hex
        now = iso_now()
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO jobs_v17
                   (id, kind, status, progress, request_json, artifacts_json, result_json,
                    created_at, updated_at)
                   VALUES (?, 'reanalyze', ?, 0, ?, ?, '{}', ?, ?)""",
                (
                    job_id,
                    JobStatus.QUEUED.value,
                    request.model_dump_json(),
                    json.dumps(artifacts, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> JobRecord:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise JobStateError(f"job not found: {job_id}")
        return self._job_from_row(row)

    def list_jobs(
        self,
        status: JobStatus | None = None,
        limit: int | None = 50,
        *,
        kinds: Collection[str] | None = None,
        statuses: Collection[str | JobStatus] | None = None,
        offset: int = 0,
    ) -> list[JobRecord]:
        query, params = self._job_filter_sql(status=status, kinds=kinds, statuses=statuses)
        query += " ORDER BY created_at DESC"
        if limit is not None:
            query += " LIMIT ?"
            params.append(limit)
            if offset:
                query += " OFFSET ?"
                params.append(offset)
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._job_from_row(row) for row in rows]

    def count_jobs(
        self,
        status: JobStatus | None = None,
        *,
        kinds: Collection[str] | None = None,
        statuses: Collection[str | JobStatus] | None = None,
    ) -> int:
        query, params = self._job_filter_sql(status=status, kinds=kinds, statuses=statuses)
        query = query.replace("SELECT * FROM jobs_v17", "SELECT COUNT(*) AS total FROM jobs_v17", 1)
        with self.connect() as conn:
            row = conn.execute(query, params).fetchone()
        return int(row["total"] if row else 0)

    def query_operation_jobs(
        self,
        *,
        kind: str | None = None,
        status: str | None = None,
        in_progress: bool = False,
        completed_group: bool = False,
        requires_user_action: bool | None = None,
        hide_children: bool = False,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[list[JobRecord], int]:
        """Filter and page the web task list. Effective status follows a live owner."""
        source, source_params = self._operation_job_source_sql()
        where, where_params = self._operation_job_where_sql(
            kind=kind,
            status=status,
            in_progress=in_progress,
            completed_group=completed_group,
            requires_user_action=requires_user_action,
            hide_children=hide_children,
        )
        params = [*source_params, *where_params]
        count_sql = f"SELECT COUNT(*) AS total FROM ({source}) AS filtered WHERE {where}"
        with self.connect() as conn:
            conn.execute("BEGIN")
            total = int(conn.execute(count_sql, params).fetchone()["total"])
            rows: list[sqlite3.Row] = []
            if limit:
                page_sql = (
                    f"SELECT filtered.* FROM ({source}) AS filtered WHERE {where} "
                    "ORDER BY filtered.created_at DESC LIMIT ?"
                )
                page_params = [*params, limit]
                if offset:
                    page_sql += " OFFSET ?"
                    page_params.append(offset)
                rows = conn.execute(page_sql, page_params).fetchall()
        return [self._job_from_row(row) for row in rows], total

    @staticmethod
    def _operation_job_source_sql() -> tuple[str, list[Any]]:
        # A monitoring shared capture uses its owner's live status until that owner finishes.
        # Terminal, missing, and unknown owner states stay on the caller's own status.
        live_owner = tuple(
            item.value
            for item in JobStatus
            if item
            not in {
                JobStatus.COMPLETED,
                JobStatus.COMPLETED_WITH_WARNINGS,
                JobStatus.FAILED,
                JobStatus.CANCELLED,
            }
        )
        placeholders = ",".join("?" * len(live_owner))
        source = f"""
            SELECT jobs_v17.*,
                   CASE
                     WHEN jobs_v17.kind = 'capture'
                      AND jobs_v17.status = ?
                      AND COALESCE(json_extract(jobs_v17.artifacts_json, '$.user_deleted'), 0) = 0
                      AND COALESCE(json_extract(jobs_v17.artifacts_json, '$.cancel_requested'), 0)
                          = 0
                      AND NULLIF(
                            json_extract(jobs_v17.artifacts_json, '$.shared_capture_job_id'), ''
                          ) IS NOT NULL
                      AND owner.status IN ({placeholders})
                     THEN owner.status
                     ELSE jobs_v17.status
                   END AS effective_status
            FROM jobs_v17
            LEFT JOIN jobs_v17 AS owner
              ON owner.id = json_extract(jobs_v17.artifacts_json, '$.shared_capture_job_id')
        """
        return source, [JobStatus.MONITORING.value, *live_owner]

    @staticmethod
    def _operation_job_where_sql(
        *,
        kind: str | None,
        status: str | None,
        in_progress: bool,
        completed_group: bool,
        requires_user_action: bool | None,
        hide_children: bool,
    ) -> tuple[str, list[Any]]:
        # Keep these sets aligned with operation.job_is_in_progress and requires_user_action.
        in_progress_statuses = (
            JobStatus.RESOLVING.value,
            JobStatus.INVENTORYING.value,
            JobStatus.DISPATCHING.value,
            JobStatus.MONITORING.value,
            JobStatus.DOWNLOADING.value,
            JobStatus.EXTRACTING.value,
            JobStatus.TRANSCRIBING.value,
            JobStatus.ANALYZING.value,
        )
        action_statuses = (
            JobStatus.NEEDS_AUTH.value,
            JobStatus.NEEDS_REVIEW.value,
            JobStatus.WAITING_CONFIRMATION.value,
            JobStatus.NEEDS_SELECTION.value,
            JobStatus.FAILED.value,
        )
        clauses = ["COALESCE(json_extract(filtered.artifacts_json, '$.user_deleted'), 0) = 0"]
        params: list[Any] = []
        if hide_children:
            clauses.append(
                """COALESCE(
                    NULLIF(json_extract(filtered.artifacts_json,
                                        '$.creator_context.parent_job_id'), ''),
                    NULLIF(json_extract(filtered.artifacts_json,
                                        '$.favorites_context.parent_job_id'), ''),
                    NULLIF(json_extract(filtered.artifacts_json,
                                        '$.collection_context.parent_job_id'), '')
                ) IS NULL"""
            )
        if kind:
            clauses.append("filtered.kind = ?")
            params.append(kind)
        if in_progress:
            placeholders = ",".join("?" * len(in_progress_statuses))
            clauses.append(f"filtered.effective_status IN ({placeholders})")
            params.extend(in_progress_statuses)
        elif completed_group:
            clauses.append("filtered.status IN (?, ?)")
            params.extend(
                (JobStatus.COMPLETED.value, JobStatus.COMPLETED_WITH_WARNINGS.value)
            )
        elif status:
            # A monitoring follower of a still-queued executor is queued, matching how
            # in-progress adopts a live owner. Other exact statuses stay on this row,
            # so downloading does not also list followers.
            column = "effective_status" if status == JobStatus.QUEUED.value else "status"
            clauses.append(f"filtered.{column} = ?")
            params.append(status)
        if requires_user_action is not None:
            placeholders = ",".join("?" * len(action_statuses))
            actionable = (
                f"filtered.effective_status IN ({placeholders}) "
                "AND COALESCE(json_extract(filtered.artifacts_json, '$.user_dismissed'), 0) = 0"
            )
            clauses.append(actionable if requires_user_action else f"NOT ({actionable})")
            params.extend(action_statuses)
        return " AND ".join(clauses), params

    @staticmethod
    def _job_filter_sql(
        *,
        status: JobStatus | None = None,
        kinds: Collection[str] | None = None,
        statuses: Collection[str | JobStatus] | None = None,
    ) -> tuple[str, list[Any]]:
        query = "SELECT * FROM jobs_v17"
        clauses: list[str] = []
        params: list[Any] = []
        wanted_statuses = [status] if status else []
        if statuses:
            wanted_statuses.extend(statuses)
        normalized_statuses = [
            item.value if isinstance(item, JobStatus) else str(item) for item in wanted_statuses
        ]
        if normalized_statuses:
            placeholders = ",".join("?" * len(normalized_statuses))
            clauses.append(f"status IN ({placeholders})")
            params.extend(normalized_statuses)
        if kinds:
            kind_list = [str(item) for item in kinds]
            placeholders = ",".join("?" * len(kind_list))
            clauses.append(f"kind IN ({placeholders})")
            params.extend(kind_list)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        return query, params

    def job_status_counts(self) -> dict[str, int]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS total FROM jobs_v17 "
                "WHERE COALESCE(json_extract(artifacts_json, '$.user_deleted'), 0)=0 "
                "GROUP BY status"
            ).fetchall()
        return {str(row["status"]): int(row["total"]) for row in rows}

    def list_job_timeline(self, job_id: str) -> list[JobEvent]:
        job = self.get_job(job_id)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM job_events_v17 WHERE job_id=? ORDER BY id",
                (job_id,),
            ).fetchall()
        return [
            JobEvent(
                id=row["id"],
                job_id=row["job_id"],
                status=JobStatus(row["status"]),
                gateway_context=job.request.gateway_context,
                result=json.loads(row["result_json"]),
                created_at=parse_datetime(row["created_at"]),
                acknowledged_at=parse_datetime(row["acknowledged_at"])
                if row["acknowledged_at"]
                else None,
                superseded_at=parse_datetime(row["superseded_at"])
                if row["superseded_at"]
                else None,
            )
            for row in rows
        ]

    def delete_job_record(
        self, job_id: str, *, expected_updated_at: datetime | None = None
    ) -> None:
        from .daily_report_store import archive_daily_source
        from .favorites_daily_store import archive

        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if expected_updated_at is not None:
                row = conn.execute(
                    "SELECT updated_at FROM jobs_v17 WHERE id=?", (job_id,)
                ).fetchone()
                if row is None or parse_datetime(row["updated_at"]) != expected_updated_at:
                    raise JobStateError("任务状态已改变，请重新读取后再操作")
            archive(conn, job_id)
            archive_daily_source(conn, job_id)
            conn.execute("DELETE FROM jobs_v17 WHERE id=?", (job_id,))

    @staticmethod
    def saved_favorite_choices(conn, job_id: str):
        """Read in the cleanup transaction as well as during preview."""
        return conn.execute(
            """SELECT COUNT(*) AS decisions, COALESCE(SUM(i.selected), 0) AS selected
               FROM favorites_items_v17 i JOIN jobs_v17 j ON j.id=i.parent_id
               WHERE i.parent_id=? AND (i.selection_explicit=1 OR
                     (j.status='needs_selection' AND i.selected=1)) HAVING COUNT(*) > 0""",
            (job_id,),
        ).fetchone()

    def delete_idle_jobs(
        self,
        jobs: Collection[tuple[str, datetime]],
        *,
        blocked_statuses: Collection[str],
        require_unconfirmed_favorites: bool = False,
    ) -> None:
        """Delete idle import rows after re-checking status in one write transaction."""
        from .daily_report_store import archive_daily_source
        from .favorites_daily_store import archive

        blocked = set(blocked_statuses)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for job_id, expected_updated_at in jobs:
                row = conn.execute(
                    "SELECT status, updated_at FROM jobs_v17 WHERE id=?", (job_id,)
                ).fetchone()
                if row is None or parse_datetime(row["updated_at"]) != expected_updated_at:
                    raise JobStateError("任务状态已改变，请重新读取后再操作")
                if row["status"] in blocked:
                    raise JobStateError("进行中的导入批次不能删除")
                archive(conn, job_id, cache=require_unconfirmed_favorites)
                if require_unconfirmed_favorites:
                    run = conn.execute(
                        "SELECT confirmed FROM favorites_runs_v17 WHERE parent_id=?", (job_id,)
                    ).fetchone()
                    if run is None or run["confirmed"] or self.saved_favorite_choices(conn, job_id):
                        raise JobStateError("任务状态已改变，请重新读取后再操作")
                conn.execute("DELETE FROM favorites_items_v17 WHERE parent_id=?", (job_id,))
                conn.execute("DELETE FROM favorites_runs_v17 WHERE parent_id=?", (job_id,))
                archive_daily_source(conn, job_id)
                conn.execute("DELETE FROM jobs_v17 WHERE id=?", (job_id,))

    def request_cancel(self, job_id: str) -> JobRecord:
        """Cancel a queued job immediately, or ask a running job to stop at a safe point."""
        active = CANCELLABLE_JOB_STATUSES
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise JobStateError(f"job not found: {job_id}")
            if row["status"] == JobStatus.CANCELLED.value:
                return self._job_from_row(row)
            if row["status"] not in active:
                raise JobStateError("这个任务不能取消")
            now = iso_now()
            if row["locked_at"] is None:
                changed = conn.execute(
                    """UPDATE jobs_v17
                       SET status=?, error_message=?, updated_at=?,
                           locked_at=NULL, lock_owner=NULL, lease_expires_at=NULL
                       WHERE id=? AND status=? AND locked_at IS NULL""",
                    (JobStatus.CANCELLED.value, "已取消", now, job_id, row["status"]),
                ).rowcount
                if changed:
                    updated = conn.execute(
                        "SELECT * FROM jobs_v17 WHERE id=?", (job_id,)
                    ).fetchone()
                    cancelled = self._job_from_row(updated)
                    self._emit_job_event_conn(
                        conn, cancelled, JobStatus.CANCELLED, cancelled.result
                    )
                    return cancelled
                row = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
                if row["status"] not in active:
                    raise JobStateError("这个任务不能取消")
            artifacts = json.loads(row["artifacts_json"] or "{}")
            artifacts["cancel_requested"] = True
            conn.execute(
                "UPDATE jobs_v17 SET artifacts_json=?, updated_at=? WHERE id=?",
                (json.dumps(artifacts, ensure_ascii=False), now, job_id),
            )
            updated = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
        return self._job_from_row(updated)

    def delete_finished_job(self, job_id: str) -> None:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise JobStateError("任务不存在")
            if row["status"] not in {JobStatus.FAILED.value, JobStatus.CANCELLED.value}:
                raise JobStateError("只能删除失败或已取消的任务")
            # Retain terminal records for aggregation and foreign-key references.
            artifacts = json.loads(row["artifacts_json"])
            artifacts["user_deleted"] = True
            conn.execute(
                "UPDATE jobs_v17 SET artifacts_json=?, updated_at=? WHERE id=?",
                (
                    json.dumps(artifacts, ensure_ascii=False),
                    iso_now(),
                    job_id,
                ),
            )

    def create_auth_session(
        self,
        *,
        channel: str,
        scope: str,
        stage: str = "queued",
        trigger_job_id: str | None = None,
        cookie_source_label: str | None = None,
        affected_job_count: int = 0,
        account_hint: str | None = None,
    ) -> dict[str, Any]:
        session_id = uuid.uuid4().hex
        now = iso_now()
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO auth_sessions
                   (id, channel, scope, stage, account_hint, cookie_source_label,
                    error_summary, affected_job_count, retried_job_ids_json,
                    trigger_job_id, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, NULL, ?, '[]', ?, ?, ?)""",
                (
                    session_id,
                    channel,
                    scope,
                    stage,
                    account_hint,
                    cookie_source_label,
                    affected_job_count,
                    trigger_job_id,
                    now,
                    now,
                ),
            )
        return self.get_auth_session(session_id)

    def get_auth_session(self, session_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM auth_sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            raise JobStateError(f"auth session not found: {session_id}")
        return self._auth_session_from_row(row)

    def latest_auth_session(
        self, channel: str, *, active_only: bool = False
    ) -> dict[str, Any] | None:
        query = "SELECT * FROM auth_sessions WHERE channel=?"
        params: list[Any] = [channel]
        if active_only:
            query += " AND stage IN ('queued','launching','waiting_login','verifying')"
        query += " ORDER BY created_at DESC LIMIT 1"
        with self.connect() as conn:
            row = conn.execute(query, params).fetchone()
        return self._auth_session_from_row(row) if row else None

    def list_auth_sessions(self, *, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM auth_sessions ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [self._auth_session_from_row(row) for row in rows]

    def update_auth_session(
        self,
        session_id: str,
        *,
        stage: str | None = None,
        error_summary: str | None = None,
        affected_job_count: int | None = None,
        retried_job_ids: list[str] | None = None,
        account_hint: str | None = None,
        complete: bool = False,
    ) -> dict[str, Any]:
        updated = self.compare_and_update_auth_session(
            session_id,
            expected_stages=None,
            stage=stage,
            error_summary=error_summary,
            affected_job_count=affected_job_count,
            retried_job_ids=retried_job_ids,
            account_hint=account_hint,
            complete=complete,
        )
        assert updated is not None
        return updated

    def compare_and_update_auth_session(
        self,
        session_id: str,
        *,
        expected_stages: set[str] | None,
        stage: str | None = None,
        error_summary: str | None = None,
        affected_job_count: int | None = None,
        retried_job_ids: list[str] | None = None,
        account_hint: str | None = None,
        complete: bool = False,
    ) -> dict[str, Any] | None:
        """Change an auth phase only when the caller still owns its active state."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM auth_sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                raise JobStateError(f"auth session not found: {session_id}")
            current = self._auth_session_from_row(row)
            if expected_stages is not None and current["stage"] not in expected_stages:
                return None
            now = iso_now()
            updates = {
                "stage": stage or current["stage"],
                "error_summary": (
                    error_summary if error_summary is not None else current["error_summary"]
                ),
                "affected_job_count": (
                    affected_job_count
                    if affected_job_count is not None
                    else current["affected_job_count"]
                ),
                "retried_job_ids_json": json.dumps(
                    retried_job_ids if retried_job_ids is not None else current["retried_job_ids"],
                    ensure_ascii=False,
                ),
                "account_hint": (
                    account_hint if account_hint is not None else current["account_hint"]
                ),
                "updated_at": now,
                "completed_at": now if complete else current["completed_at"],
            }
            conn.execute(
                """UPDATE auth_sessions
                   SET stage=?, error_summary=?, affected_job_count=?,
                       retried_job_ids_json=?, account_hint=?, updated_at=?, completed_at=?
                   WHERE id=? AND stage=?""",
                (
                    updates["stage"],
                    updates["error_summary"],
                    updates["affected_job_count"],
                    updates["retried_job_ids_json"],
                    updates["account_hint"],
                    updates["updated_at"],
                    updates["completed_at"],
                    session_id,
                    current["stage"],
                ),
            )
            updated = conn.execute(
                "SELECT * FROM auth_sessions WHERE id=?", (session_id,)
            ).fetchone()
            return self._auth_session_from_row(updated)

    @staticmethod
    def _auth_session_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "channel": row["channel"],
            "scope": row["scope"],
            "stage": row["stage"],
            "account_hint": row["account_hint"],
            "cookie_source_label": row["cookie_source_label"],
            "error_summary": row["error_summary"],
            "affected_job_count": int(row["affected_job_count"] or 0),
            "retried_job_ids": json.loads(row["retried_job_ids_json"] or "[]"),
            "trigger_job_id": row["trigger_job_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "completed_at": row["completed_at"],
        }

    def record_worker_heartbeat(
        self,
        worker_id: str,
        *,
        running_job_id: str | None = None,
        queue_length: int | None = None,
    ) -> None:
        payload = {
            "worker_id": worker_id,
            "at": iso_now(),
            "build": LOADED_BUILD,
            "running_job_id": running_job_id,
            "queue_length": queue_length,
        }
        self.set_index_metadata("worker_heartbeat", json.dumps(payload, ensure_ascii=False))

    def get_worker_heartbeat(self) -> dict[str, Any] | None:
        raw = self.get_index_metadata("worker_heartbeat")
        return json.loads(raw) if raw else None

    def request_worker_reload(self) -> None:
        self.set_index_metadata("worker_reload_requested_at", iso_now())

    def worker_reload_requested_at(self) -> str | None:
        return self.get_index_metadata("worker_reload_requested_at")

    def clear_worker_reload_request(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM index_metadata WHERE key=?", ("worker_reload_requested_at",))

    def claim_next_job(
        self,
        *,
        worker_id: str | None = None,
        lease_seconds: int = 180,
    ) -> JobRecord | None:
        owner = worker_id or f"adhoc-{uuid.uuid4().hex}"
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """SELECT * FROM jobs_v17 WHERE status=? AND locked_at IS NULL
                   ORDER BY created_at LIMIT 1""",
                (JobStatus.QUEUED.value,),
            ).fetchone()
            if row is None:
                return None
            now_value = utc_now()
            now = now_value.isoformat()
            lease_expires_at = (now_value + timedelta(seconds=max(30, lease_seconds))).isoformat()
            changed = conn.execute(
                """UPDATE jobs_v17 SET locked_at=?, lock_owner=?, lease_expires_at=?, updated_at=?
                   WHERE id=? AND locked_at IS NULL AND status=?""",
                (
                    now,
                    owner,
                    lease_expires_at,
                    now,
                    row["id"],
                    JobStatus.QUEUED.value,
                ),
            ).rowcount
            if not changed:
                return None
            row = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (row["id"],)).fetchone()
        return self._job_from_row(row)

    def renew_job_lease(self, job_id: str, worker_id: str, *, lease_seconds: int = 180) -> bool:
        current = utc_now()
        expires = (current + timedelta(seconds=max(30, lease_seconds))).isoformat()
        with self.connect() as conn:
            changed = conn.execute(
                """UPDATE jobs_v17 SET lease_expires_at=?, updated_at=?
                   WHERE id=? AND lock_owner=? AND locked_at IS NOT NULL
                     AND lease_expires_at>?""",
                (expires, current.isoformat(), job_id, worker_id, current.isoformat()),
            ).rowcount
        return bool(changed)

    def recover_expired_jobs(self, now: datetime | None = None) -> int:
        """Recover abandoned work and deliver cancellations left by expired workers."""
        timestamp = (now or datetime.now(UTC)).isoformat()
        recoverable = (
            JobStatus.QUEUED.value,
            JobStatus.RESOLVING.value,
            JobStatus.INVENTORYING.value,
            JobStatus.DISPATCHING.value,
            JobStatus.DOWNLOADING.value,
            JobStatus.EXTRACTING.value,
            JobStatus.TRANSCRIBING.value,
            JobStatus.ANALYZING.value,
        )
        placeholders = ",".join("?" for _ in recoverable)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cancelled = conn.execute(
                f"""SELECT * FROM jobs_v17
                    WHERE status IN ({placeholders})
                      AND json_extract(artifacts_json, '$.cancel_requested') = 1
                      AND (
                        (locked_at IS NOT NULL
                         AND (lease_expires_at IS NULL OR lease_expires_at <= ?))
                        OR (kind='creator_import' AND status=? AND locked_at IS NULL)
                      )""",
                (*recoverable, timestamp, JobStatus.DISPATCHING.value),
            ).fetchall()
            for row in cancelled:
                job = self._job_from_row(row)
                conn.execute(
                    """UPDATE jobs_v17 SET status=?, locked_at=NULL, lock_owner=NULL,
                           lease_expires_at=NULL, error_message=?, updated_at=? WHERE id=?""",
                    (JobStatus.CANCELLED.value, "已取消", iso_now(), job.id),
                )
                self._emit_job_event_conn(conn, job, JobStatus.CANCELLED, job.result)
            result = conn.execute(
                f"""UPDATE jobs_v17
                    SET status=?, locked_at=NULL, lock_owner=NULL, lease_expires_at=NULL,
                        updated_at=?
                    WHERE status IN ({placeholders})
                      AND locked_at IS NOT NULL
                      AND (lease_expires_at IS NULL OR lease_expires_at <= ?)
                      AND COALESCE(json_extract(artifacts_json, '$.cancel_requested'), 0) != 1""",
                (JobStatus.QUEUED.value, iso_now(), *recoverable, timestamp),
            )
            # Older confirmations committed dispatching without a Worker lease.
            # Their linked children can be reused by a fresh atomic confirmation.
            dispatches = conn.execute(
                """SELECT id FROM jobs_v17 WHERE kind='creator_import'
                   AND status=? AND locked_at IS NULL""",
                (JobStatus.DISPATCHING.value,),
            ).fetchall()
            for row in dispatches:
                self.update_job(row["id"], status=JobStatus.NEEDS_SELECTION, connection=conn)
        return len(cancelled) + result.rowcount + len(dispatches)

    def unlock_all_jobs(self) -> int:
        """Compatibility escape hatch. Runtime recovery must use recover_expired_jobs()."""
        with self.connect() as conn:
            result = conn.execute(
                """UPDATE jobs_v17 SET locked_at=NULL, lock_owner=NULL, lease_expires_at=NULL
                   WHERE locked_at IS NOT NULL"""
            )
        return result.rowcount

    def update_job(
        self,
        job_id: str,
        *,
        status: JobStatus | None = None,
        progress: float | None = None,
        artifacts: dict[str, Any] | None = None,
        remove_artifacts: set[str] | None = None,
        clear_review_issues: bool = False,
        result: dict[str, Any] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        unlock: bool = False,
        expected_child_updates: dict[str, str] | None = None,
        expected_updated_at: datetime | None = None,
        expected_statuses: set[JobStatus] | None = None,
        emit_event: bool = False,
        connection: sqlite3.Connection | None = None,
    ) -> JobRecord:
        """Update and notify within a write transaction, using the caller's if supplied."""
        active_claim = _ACTIVE_CLAIM.get()
        expected_owner = active_claim[1] if active_claim and active_claim[0] == job_id else None
        transaction = self.connect() if connection is None else nullcontext(connection)
        with transaction as conn:
            if connection is None:
                conn.execute("BEGIN IMMEDIATE")
            current_row = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
            if current_row is None:
                raise JobStateError(f"job not found: {job_id}")
            current = self._job_from_row(current_row)
            if current.artifacts.get("user_deleted") and status not in {None, current.status}:
                raise JobStateError("任务已删除")
            if (
                status is not None
                and status != JobStatus.CANCELLED
                and (
                    current.status == JobStatus.CANCELLED
                    or (
                        current.artifacts.get("cancel_requested")
                        and "cancel_requested" not in (remove_artifacts or set())
                    )
                )
            ):
                raise JobCancelledError("任务已请求取消")
            if expected_statuses is not None and current.status not in expected_statuses:
                raise JobStateError("任务状态已改变，请重新读取后再操作")
            if expected_updated_at is not None and current.updated_at != expected_updated_at:
                raise JobStateError("任务已被其他操作更新，请重新读取后再操作")
            if expected_child_updates is not None:
                # Check the aggregation snapshot under the same write lock as publication.
                for child_id, observed_at in expected_child_updates.items():
                    child = conn.execute(
                        "SELECT updated_at FROM jobs_v17 WHERE id=?", (child_id,)
                    ).fetchone()
                    if child is None or child["updated_at"] != observed_at:
                        return current
            assignments = ["updated_at=?"]
            values: list[Any] = [iso_now()]
            if status is not None:
                assignments.append("status=?")
                values.append(status.value)
            if progress is not None:
                assignments.append("progress=?")
                values.append(max(0.0, min(1.0, progress)))
            merged_artifacts = current.artifacts
            if artifacts is not None or remove_artifacts:
                merged_artifacts = {**current.artifacts, **(artifacts or {})}
                for key in remove_artifacts or ():
                    merged_artifacts.pop(key, None)
                assignments.append("artifacts_json=?")
                values.append(json.dumps(merged_artifacts, ensure_ascii=False))
            if result is not None:
                assignments.append("result_json=?")
                values.append(json.dumps(result, ensure_ascii=False))
            if error_code is not None:
                assignments.append("error_code=?")
                values.append(error_code)
            if error_message is not None:
                assignments.append("error_message=?")
                values.append(error_message)
            if unlock:
                assignments.extend(["locked_at=NULL", "lock_owner=NULL", "lease_expires_at=NULL"])
            where = "id=?"
            values.append(job_id)
            if expected_owner is not None:
                where += " AND lock_owner=? AND locked_at IS NOT NULL AND lease_expires_at>?"
                values.extend([expected_owner, utc_now().isoformat()])
            changed = conn.execute(
                f"UPDATE jobs_v17 SET {', '.join(assignments)} WHERE {where}", values
            ).rowcount
            if expected_owner is not None and not changed:
                raise JobLeaseLostError(f"任务 {job_id} 的 Worker 租约已失效")
            if clear_review_issues:
                conn.execute("DELETE FROM review_issues WHERE job_id=?", (job_id,))
            if (
                status is not None
                and (status != current.status or emit_event)
                and current.request.gateway_context is not None
                and status
                in {
                    JobStatus.AWAITING_AGENT_ANALYSIS,
                    JobStatus.NEEDS_AUTH,
                    JobStatus.NEEDS_REVIEW,
                    JobStatus.NEEDS_SELECTION,
                    JobStatus.WAITING_CONFIRMATION,
                    JobStatus.COMPLETED,
                    JobStatus.COMPLETED_WITH_WARNINGS,
                    JobStatus.FAILED,
                    JobStatus.CANCELLED,
                }
            ):
                self._emit_job_event_conn(
                    conn,
                    current,
                    status,
                    result if result is not None else current.result,
                    artifacts=merged_artifacts,
                )
            updated_row = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
        return self._job_from_row(updated_row)

    def requeue_job(
        self,
        job_id: str,
        *,
        artifacts: dict[str, Any] | None = None,
        remove_artifacts: set[str] | None = None,
        result: dict[str, Any] | None = None,
        clear_review_issues: bool = False,
        expected_updated_at: datetime | None = None,
    ) -> JobRecord:
        # Validate the original snapshot under the same write lock as requeueing.
        # A late retry must never clear a lease acquired by a newer worker.
        observed = expected_updated_at or self.get_job(job_id).updated_at
        return self.update_job(
            job_id,
            status=JobStatus.QUEUED,
            artifacts=artifacts,
            remove_artifacts=remove_artifacts,
            result=result,
            clear_review_issues=clear_review_issues,
            expected_updated_at=observed,
            expected_statuses={
                JobStatus.AWAITING_AGENT_ANALYSIS,
                JobStatus.NEEDS_AUTH,
                JobStatus.NEEDS_REVIEW,
                JobStatus.NEEDS_SELECTION,
                JobStatus.WAITING_CONFIRMATION,
                JobStatus.FAILED,
            },
            error_code="",
            error_message="",
            unlock=True,
        )

    def requeue_job_deduplicated(self, job_id: str, *, match_artifact: str) -> JobRecord:
        """Atomically retry a job unless an equivalent active job already exists."""
        terminal_statuses = {
            JobStatus.COMPLETED,
            JobStatus.COMPLETED_WITH_WARNINGS,
            JobStatus.FAILED,
        }
        retryable_statuses = {JobStatus.FAILED, JobStatus.NEEDS_AUTH}
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current_row = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
            if current_row is None:
                raise JobStateError(f"job not found: {job_id}")
            current = self._job_from_row(current_row)
            if current.artifacts.get("user_deleted"):
                raise JobStateError("任务已删除")
            if current.status not in retryable_statuses:
                if current.status not in terminal_statuses:
                    return current
                raise JobStateError(f"任务 {job_id} 当前状态不允许重新排队")
            expected = current.artifacts.get(match_artifact)
            rows = conn.execute(
                """SELECT * FROM jobs_v17
                   WHERE id<>? AND kind=? AND status NOT IN (?, ?, ?)
                   ORDER BY created_at DESC""",
                (
                    job_id,
                    current.kind,
                    JobStatus.COMPLETED.value,
                    JobStatus.COMPLETED_WITH_WARNINGS.value,
                    JobStatus.FAILED.value,
                ),
            ).fetchall()
            for row in rows:
                if row["status"] == JobStatus.CANCELLED.value:
                    continue
                if json.loads(row["artifacts_json"]).get(match_artifact) == expected:
                    return self._job_from_row(row)
            conn.execute(
                """UPDATE jobs_v17
                   SET status=?, error_code='', error_message='', locked_at=NULL,
                       lock_owner=NULL, lease_expires_at=NULL, updated_at=?,
                       artifacts_json=json_remove(artifacts_json, '$.cancel_requested')
                   WHERE id=?""",
                (JobStatus.QUEUED.value, iso_now(), job_id),
            )
            updated = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
        return self._job_from_row(updated)

    def list_job_events(
        self,
        *,
        after_event_id: int = 0,
        unacknowledged_only: bool = True,
        limit: int = 50,
    ) -> list[JobEvent]:
        query = "SELECT * FROM job_events_v17 WHERE id>?"
        params: list[Any] = [after_event_id]
        if unacknowledged_only:
            query += " AND acknowledged_at IS NULL AND superseded_at IS NULL"
        query += " ORDER BY id LIMIT ?"
        params.append(limit)
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
            jobs = {
                row["id"]: row
                for row in conn.execute("SELECT id, request_json FROM jobs_v17").fetchall()
            }
        events: list[JobEvent] = []
        for row in rows:
            request = CaptureRequest.model_validate_json(jobs[row["job_id"]]["request_json"])
            events.append(
                JobEvent(
                    id=row["id"],
                    job_id=row["job_id"],
                    status=JobStatus(row["status"]),
                    gateway_context=request.gateway_context,
                    result=json.loads(row["result_json"]),
                    created_at=parse_datetime(row["created_at"]),
                    acknowledged_at=parse_datetime(row["acknowledged_at"])
                    if row["acknowledged_at"]
                    else None,
                    superseded_at=parse_datetime(row["superseded_at"])
                    if row["superseded_at"]
                    else None,
                )
            )
        return events

    def acknowledge_job_event(self, event_id: int) -> JobEvent:
        with self.connect() as conn:
            exists = conn.execute("SELECT 1 FROM job_events_v17 WHERE id=?", (event_id,)).fetchone()
            if exists is None:
                raise JobStateError(f"job event not found: {event_id}")
            conn.execute(
                """UPDATE job_events_v17 SET acknowledged_at=?
                   WHERE id=? AND acknowledged_at IS NULL""",
                (iso_now(), event_id),
            )
        return self.get_job_event(event_id)

    def get_job_event(self, event_id: int) -> JobEvent:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM job_events_v17 WHERE id=?", (event_id,)).fetchone()
            if row is None:
                raise JobStateError(f"job event not found: {event_id}")
            request_row = conn.execute(
                "SELECT request_json FROM jobs_v17 WHERE id=?", (row["job_id"],)
            ).fetchone()
        request = CaptureRequest.model_validate_json(request_row["request_json"])
        return JobEvent(
            id=row["id"],
            job_id=row["job_id"],
            status=JobStatus(row["status"]),
            gateway_context=request.gateway_context,
            result=json.loads(row["result_json"]),
            created_at=parse_datetime(row["created_at"]),
            acknowledged_at=parse_datetime(row["acknowledged_at"])
            if row["acknowledged_at"]
            else None,
            superseded_at=parse_datetime(row["superseded_at"]) if row["superseded_at"] else None,
        )

    @staticmethod
    def _emit_job_event_conn(
        conn: sqlite3.Connection,
        job: JobRecord,
        status: JobStatus,
        result: dict[str, Any],
        *,
        artifacts: dict[str, Any] | None = None,
    ) -> int | None:
        """Replace pending delivery with this routed event in the caller's transaction."""
        if job.request.gateway_context is None:
            return None
        event_result = dict(result)
        event_artifacts = job.artifacts if artifacts is None else artifacts
        if event_artifacts.get("creator_action") == "daily_report":
            event_result["report_date"] = event_artifacts["report_date"]
            event_result["event_type"] = "creator_daily_scan_status"
        for key in ("favorites_context", "creator_context", "collection_context"):
            if context := event_artifacts.get(key):
                event_result[key] = context
        event_time = iso_now()
        conn.execute(
            """UPDATE job_events_v17 SET superseded_at=?
               WHERE job_id=? AND acknowledged_at IS NULL AND superseded_at IS NULL""",
            (event_time, job.id),
        )
        cursor = conn.execute(
            """INSERT INTO job_events_v17(job_id, status, result_json, created_at)
               VALUES (?, ?, ?, ?)""",
            (job.id, status.value, json.dumps(event_result, ensure_ascii=False), event_time),
        )
        if cursor.lastrowid is None:  # pragma: no cover - SQLite always provides this value
            raise JobStateError("job event could not be created")
        return cursor.lastrowid

    def emit_job_event(
        self, job_id: str, status: JobStatus, result: dict[str, Any]
    ) -> JobEvent | None:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise JobStateError(f"job not found: {job_id}")
            event_id = self._emit_job_event_conn(conn, self._job_from_row(row), status, result)
        return self.get_job_event(event_id) if event_id is not None else None

    def find_entry_by_video_id(self, video_id: str) -> EntryRecord | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM entries WHERE video_id=?", (video_id,)).fetchone()
        return self._entry_from_row(row) if row else None

    def upsert_creator(
        self,
        profile: CreatorProfile,
        *,
        creator_id: str,
        folder_path: str,
        inspirations: list[InspirationInput] | None = None,
    ) -> CreatorRecord:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if active := _ACTIVE_CLAIM.get():
                self.assert_job_claim(conn, active[0])
            return self._upsert_creator_conn(
                conn,
                profile,
                creator_id=creator_id,
                folder_path=folder_path,
                inspirations=inspirations,
            )

    def _upsert_creator_conn(
        self,
        conn: sqlite3.Connection,
        profile: CreatorProfile,
        *,
        creator_id: str,
        folder_path: str,
        inspirations: list[InspirationInput] | None = None,
    ) -> CreatorRecord:
        now = iso_now()
        row = conn.execute("SELECT * FROM creators WHERE sec_uid=?", (profile.sec_uid,)).fetchone()
        existing = self._creator_from_row(row) if row else None
        merged_inspirations = list(existing.inspirations) if existing else []
        seen = {item.model_dump_json() for item in merged_inspirations}
        for inspiration in inspirations or []:
            if inspiration.model_dump_json() not in seen:
                merged_inspirations.append(inspiration)
                seen.add(inspiration.model_dump_json())
        created_at = existing.created_at.isoformat() if existing else now
        stable_folder = existing.folder_path if existing else folder_path
        conn.execute(
            """INSERT INTO creators
               (id, sec_uid, canonical_url, original_url, nickname, folder_path, uid,
                unique_id, signature, avatar_path, inspirations_json, reported_work_count,
                last_synced_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(sec_uid) DO UPDATE SET
                 canonical_url=excluded.canonical_url,
                 nickname=excluded.nickname,
                 uid=COALESCE(excluded.uid, creators.uid),
                 unique_id=COALESCE(excluded.unique_id, creators.unique_id),
                 signature=excluded.signature,
                 avatar_path=COALESCE(excluded.avatar_path, creators.avatar_path),
                 inspirations_json=excluded.inspirations_json,
                 reported_work_count=excluded.reported_work_count,
                 updated_at=excluded.updated_at""",
            (
                existing.id if existing else creator_id,
                profile.sec_uid,
                profile.canonical_url,
                existing.original_url if existing else profile.original_url,
                profile.nickname,
                stable_folder,
                profile.uid,
                profile.unique_id,
                profile.signature,
                profile.avatar_path,
                json.dumps(
                    [item.model_dump(mode="json") for item in merged_inspirations],
                    ensure_ascii=False,
                ),
                profile.reported_work_count,
                (
                    existing.last_synced_at.isoformat()
                    if existing and existing.last_synced_at
                    else None
                ),
                created_at,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM creators WHERE sec_uid=?", (profile.sec_uid,)).fetchone()
        return self._creator_from_row(row)

    def get_creator(self, creator_id: str) -> CreatorRecord:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM creators WHERE id=?", (creator_id,)).fetchone()
        if row is None:
            raise CreatorNotFoundError(f"creator not found: {creator_id}")
        return self._creator_from_row(row)

    def find_creator_by_sec_uid(self, sec_uid: str) -> CreatorRecord | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM creators WHERE sec_uid=?", (sec_uid,)).fetchone()
        return self._creator_from_row(row) if row else None

    def find_creator_for_work(self, work_id: str) -> CreatorRecord | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT c.* FROM creators c JOIN creator_works w ON w.creator_id=c.id
                   WHERE w.work_id=? LIMIT 1""",
                (work_id,),
            ).fetchone()
        return self._creator_from_row(row) if row else None

    def list_creators(self) -> list[CreatorRecord]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM creators ORDER BY updated_at DESC").fetchall()
        return [self._creator_from_row(row) for row in rows]

    def has_unfinished_creator_jobs(self) -> bool:
        terminal = (
            JobStatus.COMPLETED.value,
            JobStatus.COMPLETED_WITH_WARNINGS.value,
            JobStatus.FAILED.value,
            JobStatus.CANCELLED.value,
        )
        with self.connect() as conn:
            row = conn.execute(
                """SELECT 1 FROM jobs_v17
                   WHERE kind='creator_import' AND status NOT IN (?, ?, ?, ?) LIMIT 1""",
                terminal,
            ).fetchone()
        return row is not None

    def record_creator_inventory(
        self,
        job_id: str,
        creator_id: str,
        works: list[CreatorInventoryWork],
        *,
        complete: bool,
        sync: bool,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.assert_job_claim(conn, job_id)
            return self._record_creator_inventory_conn(
                conn,
                job_id,
                creator_id,
                works,
                complete=complete,
                sync=sync,
            )

    def _record_creator_inventory_conn(
        self,
        conn: sqlite3.Connection,
        job_id: str,
        creator_id: str,
        works: list[CreatorInventoryWork],
        *,
        complete: bool,
        sync: bool,
        full_history: bool = True,
    ) -> dict[str, Any]:
        now = iso_now()
        seen_ids = {work.work_id for work in works}
        new_ids: list[str] = []
        changed_ids: list[str] = []
        missing_ids: list[str] = []
        existing_query = "SELECT * FROM creator_works WHERE creator_id=?"
        params = [creator_id]
        if not full_history:
            existing_query += " AND work_id IN (SELECT value FROM json_each(?))"
            params.append(json.dumps(sorted(seen_ids)))
        existing_rows = {
            row["work_id"]: row
            for row in conn.execute(existing_query, params)
        }
        if full_history:
            conn.execute("DELETE FROM creator_run_items WHERE job_id=?", (job_id,))
        # A daily rescan can see a different subset of the original window.
        # Keep the earlier ordinals and child links, including completed or failed children.
        run_ids = {row[0] for row in conn.execute(
            "SELECT work_id FROM creator_run_items WHERE job_id=?", (job_id,)
        )}
        ordinal = conn.execute(
            "SELECT coalesce(max(ordinal),0) FROM creator_run_items WHERE job_id=?", (job_id,)
        ).fetchone()[0]
        for work in works:
            previous = existing_rows.get(work.work_id)
            entry_row = conn.execute(
                "SELECT id FROM entries WHERE video_id=?", (work.work_id,)
            ).fetchone()
            entry_id = (
                entry_row["id"] if entry_row else (previous["entry_id"] if previous else None)
            )
            if entry_id:
                decision = CreatorWorkDecision.IMPORTED.value
            elif previous:
                decision = previous["decision"]
            else:
                decision = CreatorWorkDecision.PENDING.value
                new_ids.append(work.work_id)
            if previous and any(
                (
                    previous["title"] != work.title,
                    previous["source_kind"] != work.source_kind.value,
                    previous["canonical_url"] != work.canonical_url,
                )
            ):
                changed_ids.append(work.work_id)
            conn.execute(
                """INSERT INTO creator_works
                   (creator_id, work_id, source_kind, canonical_url, original_url, title,
                    published_at, duration_seconds, thumbnail_path, is_pinned, decision,
                    availability, missing_sync_count, entry_id, last_job_id,
                    first_seen_at, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'available', 0, ?, ?, ?, ?)
                   ON CONFLICT(creator_id, work_id) DO UPDATE SET
                     source_kind=excluded.source_kind,
                     canonical_url=excluded.canonical_url,
                     title=excluded.title,
                     published_at=COALESCE(excluded.published_at, creator_works.published_at),
                     duration_seconds=COALESCE(
                       excluded.duration_seconds, creator_works.duration_seconds),
                     thumbnail_path=COALESCE(
                       excluded.thumbnail_path, creator_works.thumbnail_path),
                     is_pinned=excluded.is_pinned,
                     decision=excluded.decision,
                     availability='available', missing_sync_count=0,
                     entry_id=COALESCE(excluded.entry_id, creator_works.entry_id),
                     last_seen_at=excluded.last_seen_at""",
                (
                    creator_id,
                    work.work_id,
                    work.source_kind.value,
                    work.canonical_url,
                    work.original_url,
                    work.title,
                    work.published_at.isoformat() if work.published_at else None,
                    work.duration_seconds,
                    work.thumbnail_path,
                    int(work.is_pinned),
                    decision,
                    entry_id,
                    previous["last_job_id"] if previous else None,
                    previous["first_seen_at"] if previous else now,
                    now,
                ),
            )
            include = not sync or previous is None
            if include and work.work_id not in run_ids:
                ordinal += 1
                run_ids.add(work.work_id)
                conn.execute(
                    """INSERT INTO creator_run_items
                       (job_id, creator_id, work_id, ordinal, is_new)
                       VALUES (?, ?, ?, ?, ?)""",
                    (job_id, creator_id, work.work_id, ordinal, int(previous is None)),
                )
        if complete and full_history:
            for work_id, previous in existing_rows.items():
                if work_id in seen_ids:
                    continue
                missing_count = int(previous["missing_sync_count"] or 0) + 1
                availability = (
                    CreatorWorkAvailability.SOURCE_UNAVAILABLE.value
                    if missing_count >= 2
                    else CreatorWorkAvailability.POSSIBLY_UNAVAILABLE.value
                )
                conn.execute(
                    """UPDATE creator_works SET missing_sync_count=?, availability=?
                       WHERE creator_id=? AND work_id=?""",
                    (missing_count, availability, creator_id, work_id),
                )
                missing_ids.append(work_id)
        if full_history:
            conn.execute(
                "UPDATE creators SET last_synced_at=?, updated_at=? WHERE id=?",
                (now, now, creator_id),
            )
        return {
            "new_work_ids": new_ids,
            "changed_work_ids": changed_ids,
            "missing_work_ids": missing_ids,
            "inventory_count": len(works) if full_history else len(run_ids),
            "selection_count": len(run_ids),
        }

    def persist_creator_inventory(
        self,
        job_id: str,
        inventory: CreatorInventoryResult,
        *,
        creator_id: str,
        folder_path: str,
        inspirations: list[InspirationInput],
        sync: bool,
        prepare_media: Callable[[CreatorInventoryResult, str], CreatorInventoryResult],
        full_history: bool = True,
        documents_missing: bool = False,
    ) -> tuple[CreatorRecord, dict[str, Any]]:
        """Publish a creator inventory under its worker's writer reservation."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.assert_job_claim(conn, job_id)
            row = conn.execute(
                "SELECT * FROM creators WHERE sec_uid=?", (inventory.profile.sec_uid,)
            ).fetchone()
            folder = row["folder_path"] if row else folder_path
            prepared = prepare_media(inventory, folder)
            # Media copies may take long enough for the original lease to expire.
            self.assert_job_claim(conn, job_id)
            profile = prepared.profile
            if row and not full_history:
                # Lightweight daily responses often lack the full profile fields.
                preserved = {
                    field: row[field] for field in ("signature", "reported_work_count")
                    if field not in profile.model_fields_set or getattr(profile, field) is None
                }
                if not profile.nickname or profile.nickname == "抖音博主":
                    preserved["nickname"] = row["nickname"]
                profile = profile.model_copy(update=preserved)
            creator = self._upsert_creator_conn(
                conn,
                profile,
                creator_id=creator_id,
                folder_path=folder,
                inspirations=inspirations,
            )
            result = self._record_creator_inventory_conn(
                conn,
                job_id,
                creator.id,
                prepared.works,
                complete=prepared.complete,
                sync=sync,
                full_history=full_history,
            )
            self.assert_job_claim(conn, job_id)
            stored = conn.execute("SELECT * FROM creators WHERE id=?", (creator.id,)).fetchone()
            persisted = self._creator_from_row(stored)
            if not full_history:
                root_changed = (
                    row is None or row["nickname"] != persisted.nickname or documents_missing
                )
                if root_changed or prepared.works or any(
                    row[key] != stored[key] for key in dict(stored) if key != "updated_at"
                ):
                    conn.execute(
                        "INSERT OR IGNORE INTO creator_daily_profile_pending VALUES (?)",
                        (creator.id,),
                    )
                if root_changed:
                    conn.execute("INSERT OR IGNORE INTO creator_daily_index_pending VALUES (1)")
        return persisted, result

    def list_creator_works(
        self, creator_id: str, *, connection: sqlite3.Connection | None = None,
    ) -> list[CreatorWorkRecord]:
        with self.connect() if connection is None else nullcontext(connection) as conn:
            rows = conn.execute(
                """SELECT * FROM creator_works WHERE creator_id=?
                   ORDER BY is_pinned DESC, published_at DESC, first_seen_at DESC""",
                (creator_id,),
            ).fetchall()
        return [self._creator_work_from_row(row) for row in rows]

    def get_creator_work(self, creator_id: str, work_id: str) -> CreatorWorkRecord:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM creator_works WHERE creator_id=? AND work_id=?",
                (creator_id, work_id),
            ).fetchone()
        if row is None:
            raise JobStateError(f"creator work not found: {creator_id}/{work_id}")
        return self._creator_work_from_row(row)

    def register_creator_work(
        self, creator_id: str, work: CreatorInventoryWork
    ) -> CreatorWorkRecord:
        """Remember a work found through direct capture without creating a selection run."""
        now = iso_now()
        with self.connect() as conn:
            previous = conn.execute(
                "SELECT * FROM creator_works WHERE creator_id=? AND work_id=?",
                (creator_id, work.work_id),
            ).fetchone()
            entry = conn.execute(
                "SELECT id FROM entries WHERE video_id=?", (work.work_id,)
            ).fetchone()
            decision = (
                CreatorWorkDecision.IMPORTED.value
                if entry
                else (previous["decision"] if previous else CreatorWorkDecision.PENDING.value)
            )
            conn.execute(
                """INSERT INTO creator_works
                   (creator_id, work_id, source_kind, canonical_url, original_url, title,
                    published_at, duration_seconds, thumbnail_path, is_pinned, decision,
                    availability, missing_sync_count, entry_id, last_job_id,
                    first_seen_at, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'available', 0, ?, NULL, ?, ?)
                   ON CONFLICT(creator_id, work_id) DO UPDATE SET
                     source_kind=excluded.source_kind,
                     canonical_url=excluded.canonical_url,
                     original_url=excluded.original_url,
                     title=excluded.title,
                     published_at=COALESCE(excluded.published_at, creator_works.published_at),
                     duration_seconds=COALESCE(
                       excluded.duration_seconds, creator_works.duration_seconds),
                     thumbnail_path=COALESCE(
                       excluded.thumbnail_path, creator_works.thumbnail_path),
                     availability='available', missing_sync_count=0,
                     entry_id=COALESCE(excluded.entry_id, creator_works.entry_id),
                     last_seen_at=excluded.last_seen_at""",
                (
                    creator_id,
                    work.work_id,
                    work.source_kind.value,
                    work.canonical_url,
                    work.original_url,
                    work.title,
                    work.published_at.isoformat() if work.published_at else None,
                    work.duration_seconds,
                    work.thumbnail_path,
                    int(work.is_pinned),
                    decision,
                    entry["id"] if entry else None,
                    previous["first_seen_at"] if previous else now,
                    now,
                ),
            )
        return self.get_creator_work(creator_id, work.work_id)

    def list_creator_inventory(
        self,
        job_id: str,
        *,
        offset: int = 0,
        limit: int = 10,
        decision: CreatorWorkDecision | None = None,
        source_kind: SourceKind | None = None,
        query: str | None = None,
        not_imported: bool = False,
    ) -> tuple[list[CreatorInventoryItem], int]:
        clauses = ["w.job_id=?"]
        params: list[Any] = [job_id]
        if decision:
            clauses.append("w.run_decision=?")
            params.append(decision.value)
        if not_imported:
            clauses.append("NOT EXISTS (SELECT 1 FROM entries e WHERE e.id = w.entry_id)")
        if source_kind:
            clauses.append("w.source_kind=?")
            params.append(source_kind.value)
        if query:
            clauses.append("w.title LIKE ?")
            params.append(f"%{query}%")
        where = " AND ".join(clauses)
        with self.connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) AS count FROM creator_run_inventory w WHERE {where}",
                params,
            ).fetchone()["count"]
            rows = conn.execute(
                f"""SELECT w.run_decision AS decision,w.* FROM creator_run_inventory w
                    WHERE {where} ORDER BY w.ordinal LIMIT ? OFFSET ?""",
                (*params, limit, offset),
            ).fetchall()
        return [
            CreatorInventoryItem(
                job_id=row["job_id"],
                ordinal=row["ordinal"],
                is_new=bool(row["is_new"]),
                work=self._creator_work_from_row(row),
            )
            for row in rows
        ], int(total)

    def set_creator_run_selection(
        self,
        job_id: str,
        decision: CreatorWorkDecision,
        *,
        ordinals: list[int] | None = None,
        work_ids: list[str] | None = None,
        pending_only: bool = False,
    ) -> int:
        """Mark works and merge the selection summary while the job is still waiting.

        Status, decisions, and the parent result are updated in one immediate
        transaction. The result write keeps every other key and only replaces
        ``selection``, using the ``updated_at`` read in that transaction.
        """
        if decision not in {CreatorWorkDecision.SELECTED, CreatorWorkDecision.SKIPPED}:
            raise JobStateError("作品只能标记为“已选入库”或“未入库”")
        if pending_only and decision != CreatorWorkDecision.SKIPPED:
            raise JobStateError("只可跳过尚未决定的作品")
        selective = ordinals is not None or work_ids is not None
        empty_selector = selective and not (ordinals or work_ids)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            parent_row = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
            if parent_row is None:
                raise JobStateError(f"job not found: {job_id}")
            parent = self._job_from_row(parent_row)
            if parent.kind != "creator_import" or parent.status != JobStatus.NEEDS_SELECTION:
                raise JobStateError("只有处于“待选择作品”状态的博主任务可以修改选择")
            changed = 0
            if not empty_selector:
                clauses = ["job_id=?"]
                params: list[Any] = [job_id]
                if ordinals:
                    placeholders = ",".join("?" for _ in ordinals)
                    clauses.append(f"ordinal IN ({placeholders})")
                    params.extend(ordinals)
                if work_ids:
                    placeholders = ",".join("?" for _ in work_ids)
                    clauses.append(f"work_id IN ({placeholders})")
                    params.extend(work_ids)
                rows = conn.execute(
                    "SELECT creator_id, work_id FROM creator_run_items "
                    f"WHERE {' AND '.join(clauses)}",
                    params,
                ).fetchall()
                for row in rows:
                    current = conn.execute(
                        """SELECT decision FROM creator_works
                           WHERE creator_id=? AND work_id=?""",
                        (row["creator_id"], row["work_id"]),
                    ).fetchone()
                    if pending_only and (
                        not current or current["decision"] != CreatorWorkDecision.PENDING.value
                    ):
                        continue
                    changed += 1
                    if current and current["decision"] != CreatorWorkDecision.IMPORTED.value:
                        conn.execute(
                            """UPDATE creator_works SET decision=?
                               WHERE creator_id=? AND work_id=?""",
                            (decision.value, row["creator_id"], row["work_id"]),
                        )
            summary = self._creator_inventory_summary_conn(conn, job_id)
            result = {**parent.result, "selection": summary}
            wrote = conn.execute(
                """UPDATE jobs_v17 SET result_json=?, updated_at=?
                   WHERE id=? AND status=? AND updated_at=?""",
                (
                    json.dumps(result, ensure_ascii=False),
                    iso_now(),
                    job_id,
                    JobStatus.NEEDS_SELECTION.value,
                    parent_row["updated_at"],
                ),
            ).rowcount
            if not wrote:
                raise JobStateError("任务已被其他操作更新，请重新读取后再操作")
        return changed

    def create_creator_run_items(self, job_id: str, creator_id: str, work_ids: list[str]) -> None:
        with self.connect() as conn:
            self._replace_creator_run_items_conn(conn, job_id, creator_id, work_ids)

    @staticmethod
    def _replace_creator_run_items_conn(
        conn: sqlite3.Connection, job_id: str, creator_id: str, work_ids: list[str],
    ) -> None:
        conn.execute("DELETE FROM creator_run_items WHERE job_id=?", (job_id,))
        for ordinal, work_id in enumerate(work_ids, start=1):
            inserted = conn.execute(
                """INSERT INTO creator_run_items (job_id, creator_id, work_id, ordinal, is_new)
                   SELECT ?, creator_id, work_id, ?, 0 FROM creator_works
                   WHERE creator_id=? AND work_id=?""",
                (job_id, ordinal, creator_id, work_id),
            ).rowcount
            if not inserted:
                raise JobStateError(f"creator work not found: {creator_id}/{work_id}")

    def create_manual_creator_import(
        self, request: CaptureRequest, creator_id: str, work_ids: list[str],
        *, publish_documents: Callable[[list[CreatorWorkRecord]], None] | None = None,
    ) -> JobRecord:
        """Commit the manual selection, parent, and dispatched children together."""
        unique_work_ids = list(dict.fromkeys(work_ids))
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job_id = self._insert_job_conn(
                conn, request, kind="creator_import",
                artifacts={
                    "creator_action": "manual-import",
                    "creator_id": creator_id,
                    "inventory_partial": False,
                },
                status=JobStatus.NEEDS_SELECTION,
                progress=0.5,
            )
            self._replace_creator_run_items_conn(conn, job_id, creator_id, unique_work_ids)
            conn.execute(
                """UPDATE creator_works SET decision=?
                   WHERE creator_id=? AND decision<>?
                   AND work_id IN (SELECT work_id FROM creator_run_items WHERE job_id=?)""",
                (
                    CreatorWorkDecision.SELECTED.value, creator_id,
                    CreatorWorkDecision.IMPORTED.value, job_id,
                ),
            )
            job = self.dispatch_creator_import(job_id, connection=conn)
            if publish_documents is not None:
                publish_documents(self.list_creator_works(creator_id, connection=conn))
            return job

    def dispatch_creator_import(
        self, job_id: str, *, accept_partial: bool = False,
        deleted_work_ids: set[str] | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> JobRecord:
        """Publish the complete child set and its parent in one transaction."""
        from .batch_capture import active_capture_jobs

        terminal = {
            JobStatus.CANCELLED,
            JobStatus.FAILED,
            JobStatus.COMPLETED,
            JobStatus.COMPLETED_WITH_WARNINGS,
        }
        transaction = self.connect() if connection is None else nullcontext(connection)
        with transaction as conn:
            if connection is None:
                conn.execute("BEGIN IMMEDIATE")
            self.assert_job_claim(conn, job_id)
            parent_row = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
            if parent_row is None:
                raise JobStateError(f"job not found: {job_id}")
            parent = self._job_from_row(parent_row)
            daily = parent.artifacts.get("creator_action") == "daily_report"
            required_status = JobStatus.INVENTORYING if daily else JobStatus.NEEDS_SELECTION
            if parent.kind != "creator_import" or parent.status != required_status:
                raise JobStateError("只有处于“待选择作品”状态的博主任务可以确认")
            if parent.artifacts.get("cancel_requested") or parent.artifacts.get("user_deleted"):
                raise JobCancelledError("博主采集已取消")
            if parent.artifacts.get("inventory_partial") and not accept_partial:
                raise JobStateError("清单不完整；如仍要处理已发现作品，请设置 accept_partial=true")
            creator_id = str(parent.artifacts["creator_id"])
            creator = self._creator_from_row(
                conn.execute("SELECT * FROM creators WHERE id=?", (creator_id,)).fetchone()
            )
            rows = conn.execute(
                """SELECT w.*,r.child_job_id,used.work_id AS reused_entry
                   FROM creator_run_items r JOIN creator_works w
                   ON w.creator_id=r.creator_id AND w.work_id=r.work_id
                   LEFT JOIN creator_daily_reused_entries used
                   ON used.job_id=r.job_id AND used.work_id=r.work_id
                   WHERE r.job_id=? ORDER BY r.ordinal""",
                (job_id,),
            ).fetchall()
            if not daily and any(
                row["decision"] == CreatorWorkDecision.PENDING.value for row in rows
            ):
                raise JobStateError("仍有未决定作品；请先选择或跳过全部作品")
            active = active_capture_jobs(conn) if rows else {}
            plans = []
            child_ids = []
            conflicts = []
            for row in rows:
                if daily and row["child_job_id"]:
                    child_ids.append(row["child_job_id"])
                    continue
                if daily and row["reused_entry"]:
                    continue
                if not daily and row["decision"] != CreatorWorkDecision.SELECTED.value:
                    continue
                work = self._creator_work_from_row(row)
                if (daily and not work.entry_id and deleted_work_ids
                        and work.work_id in deleted_work_ids):
                    # Keep the item in the report. A later explicit restore relinks it by video ID.
                    conn.execute(
                        "INSERT OR IGNORE INTO creator_daily_reused_entries VALUES (?,?)",
                        (job_id, work.work_id),
                    )
                    continue
                if work.entry_id:
                    plans.append((work, None))
                    continue
                child_row = conn.execute(
                    "SELECT * FROM jobs_v17 WHERE id=?", (work.last_job_id,)
                ).fetchone()
                if child_row is None:
                    # Recover children created before the old dispatch attached its work link.
                    child_row = conn.execute(
                        """SELECT * FROM jobs_v17 WHERE kind='capture'
                           AND json_extract(artifacts_json, '$.creator_context.parent_job_id')=?
                           AND json_extract(artifacts_json, '$.creator_context.work_id')=?
                           ORDER BY created_at DESC LIMIT 1""",
                        (job_id, work.work_id),
                    ).fetchone()
                child = self._job_from_row(child_row) if child_row is not None else None
                if child is None or child.status in terminal:
                    child = active.get(work.work_id) or active.get(work.canonical_url)
                if (
                    child
                    and child.request.options.processing_key()
                    != parent.request.options.processing_key()
                ):
                    if daily:
                        conflicts.append(work.work_id)
                        continue
                    raise JobStateError(f"作品 {work.work_id} 已有不同处理选项的活动任务")
                plans.append((work, child))
            for work, child in plans:
                if work.entry_id:
                    if daily:
                        conn.execute(
                            "INSERT INTO creator_daily_reused_entries(job_id,work_id) VALUES (?,?)",
                            (job_id, work.work_id),
                        )
                    conn.execute(
                        "UPDATE creator_works SET decision=?, availability='available' "
                        "WHERE creator_id=? AND work_id=?",
                        (CreatorWorkDecision.IMPORTED.value, creator_id, work.work_id),
                    )
                    continue
                child_id = (
                    child.id
                    if child
                    else self._insert_job_conn(
                        conn,
                        CaptureRequest(
                            share_text=work.canonical_url,
                            inspirations=[],
                            options=parent.request.options,
                            gateway_context=parent.request.gateway_context,
                        ),
                        artifacts={
                            "creator_context": {
                                "id": creator.id,
                                "folder_path": creator.folder_path,
                                "parent_job_id": parent.id,
                                "work_id": work.work_id,
                                "batch_silent": True,
                            }
                        },
                    )
                )
                conn.execute(
                    "UPDATE creator_works SET last_job_id=?, "
                    "decision=CASE WHEN ? THEN decision ELSE 'selected' END "
                    "WHERE creator_id=? AND work_id=?",
                    (child_id, daily, creator_id, work.work_id),
                )
                conn.execute(
                    "UPDATE creator_run_items SET child_job_id=? WHERE job_id=? AND work_id=?",
                    (child_id, job_id, work.work_id),
                )
                child_ids.append(child_id)
            result = {
                **parent.result,
                "selection": self._creator_inventory_summary_conn(conn, job_id),
                "child_job_ids": child_ids,
                "queued_count": len(child_ids),
                "accept_partial": accept_partial,
            }
            if daily:
                result["capture_conflicts"] = conflicts
            warnings = daily and (conflicts or parent.result.get("warnings") or accept_partial)
            finished = JobStatus.COMPLETED_WITH_WARNINGS if warnings else JobStatus.COMPLETED
            self.assert_job_claim(conn, job_id)
            conn.execute(
                """UPDATE jobs_v17 SET status=?, progress=?, result_json=?, updated_at=?,
                   locked_at=NULL, lock_owner=NULL, lease_expires_at=NULL WHERE id=?""",
                (
                    JobStatus.MONITORING.value if child_ids else finished.value,
                    0.65 if child_ids else 1,
                    json.dumps(result, ensure_ascii=False),
                    iso_now(),
                    job_id,
                ),
            )
            if not child_ids:
                self._emit_job_event_conn(conn, parent, finished, result)
            return self._job_from_row(
                conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
            )

    def creator_inventory_summary(self, job_id: str) -> dict[str, int]:
        with self.connect() as conn:
            return self._creator_inventory_summary_conn(conn, job_id)

    @staticmethod
    def _creator_inventory_summary_conn(conn, job_id: str) -> dict[str, int]:
        values = {item.value: 0 for item in CreatorWorkDecision}
        values.update(total=0, not_imported=0, new=0)
        for row in conn.execute(
            """SELECT w.run_decision,COUNT(*) AS count, SUM(w.is_new) AS new_count,
                      COUNT(*)-COUNT(e.id) AS not_imported
               FROM creator_run_inventory w LEFT JOIN entries e ON e.id=w.entry_id
               WHERE w.job_id=? GROUP BY w.run_decision""", (job_id,),
        ):
            values[row["run_decision"]] = row["count"]
            values["total"] += row["count"]
            values["new"] += row["new_count"]
            values["not_imported"] += row["not_imported"]
        return values

    def attach_creator_child_job(self, creator_id: str, work_id: str, job_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """UPDATE creator_works SET last_job_id=?
                   WHERE creator_id=? AND work_id=?""",
                (job_id, creator_id, work_id),
            )

    def mark_creator_work_imported(self, creator_id: str, work_id: str, entry_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """UPDATE creator_works
                   SET decision='imported', entry_id=?, availability='available'
                   WHERE creator_id=? AND work_id=?""",
                (entry_id, creator_id, work_id),
            )

    def restore_creator_bundle(
        self, creator: CreatorRecord, works: list[CreatorWorkRecord]
    ) -> None:
        """Restore the rebuildable creator projection from a tracked sidecar."""
        with self.connect() as conn:
            self._restore_creator_bundle_conn(conn, creator, works)

    def _restore_creator_bundle_conn(
        self,
        conn: sqlite3.Connection,
        creator: CreatorRecord,
        works: list[CreatorWorkRecord],
    ) -> None:
        """Restore one creator and its works using the caller's connection."""
        conn.execute(
            """INSERT INTO creators
               (id, sec_uid, canonical_url, original_url, nickname, folder_path, uid,
                unique_id, signature, avatar_path, inspirations_json, reported_work_count,
                last_synced_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 sec_uid=excluded.sec_uid, canonical_url=excluded.canonical_url,
                 original_url=excluded.original_url, nickname=excluded.nickname,
                 folder_path=excluded.folder_path, uid=excluded.uid,
                 unique_id=excluded.unique_id, signature=excluded.signature,
                 avatar_path=excluded.avatar_path,
                 inspirations_json=excluded.inspirations_json,
                 reported_work_count=excluded.reported_work_count,
                 last_synced_at=excluded.last_synced_at, created_at=excluded.created_at,
                 updated_at=excluded.updated_at""",
            (
                creator.id,
                creator.sec_uid,
                creator.canonical_url,
                creator.original_url,
                creator.nickname,
                creator.folder_path,
                creator.uid,
                creator.unique_id,
                creator.signature,
                creator.avatar_path,
                json.dumps(
                    [item.model_dump(mode="json") for item in creator.inspirations],
                    ensure_ascii=False,
                ),
                creator.reported_work_count,
                creator.last_synced_at.isoformat() if creator.last_synced_at else None,
                creator.created_at.isoformat(),
                creator.updated_at.isoformat(),
            ),
        )
        for work in works:
            entry_id = work.entry_id
            if (
                entry_id
                and not conn.execute("SELECT 1 FROM entries WHERE id=?", (entry_id,)).fetchone()
            ):
                entry_id = None
            conn.execute(
                """INSERT INTO creator_works
                   (creator_id, work_id, source_kind, canonical_url, original_url, title,
                    published_at, duration_seconds, thumbnail_path, is_pinned, decision,
                    availability, missing_sync_count, entry_id, last_job_id,
                    first_seen_at, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                   ON CONFLICT(creator_id, work_id) DO UPDATE SET
                     source_kind=excluded.source_kind, canonical_url=excluded.canonical_url,
                     original_url=excluded.original_url, title=excluded.title,
                     published_at=excluded.published_at, duration_seconds=excluded.duration_seconds,
                     thumbnail_path=excluded.thumbnail_path, is_pinned=excluded.is_pinned,
                     decision=excluded.decision, availability=excluded.availability,
                     missing_sync_count=excluded.missing_sync_count, entry_id=excluded.entry_id,
                     last_job_id=NULL, first_seen_at=excluded.first_seen_at,
                     last_seen_at=excluded.last_seen_at""",
                (
                    creator.id,
                    work.work_id,
                    work.source_kind.value,
                    work.canonical_url,
                    work.original_url,
                    work.title,
                    work.published_at.isoformat() if work.published_at else None,
                    work.duration_seconds,
                    work.thumbnail_path,
                    int(work.is_pinned),
                    work.decision.value,
                    work.availability.value,
                    work.missing_sync_count,
                    entry_id,
                    work.first_seen_at.isoformat(),
                    work.last_seen_at.isoformat(),
                ),
            )

    def get_entry(self, entry_id: str) -> EntryRecord:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
        if row is None:
            raise EntryNotFoundError(f"entry not found: {entry_id}")
        return self._entry_from_row(row)

    def get_entry_data(self, entry_id: str) -> dict[str, Any]:
        with self.connect() as conn:
            row = conn.execute("SELECT data_json FROM entries WHERE id=?", (entry_id,)).fetchone()
        if row is None:
            raise EntryNotFoundError(f"entry not found: {entry_id}")
        return json.loads(row["data_json"])

    def list_entries(self, *, creator_id: str | None = None) -> list[EntryRecord]:
        query = """SELECT id,video_id,title,original_url,canonical_url,raw_path,source_path,
                   status,media_status,retention,favorite,media_expires_at,summary,purposes_json,
                   tags_json,created_at,updated_at FROM entries"""
        params = ()
        if creator_id is not None:
            query += " WHERE id IN (SELECT entry_id FROM creator_works WHERE creator_id=?)"
            params = (creator_id,)
        with self.connect() as conn:
            rows = conn.execute(query + " ORDER BY created_at DESC", params).fetchall()
        return [self._entry_from_row(row) for row in rows]

    def snapshot_entry_dependencies(self, entry_id: str) -> dict[str, Any]:
        """Capture dependent projections before the entry files are moved."""
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM entries WHERE id=?", (entry_id,)).fetchone() is None:
                raise EntryNotFoundError(f"entry not found: {entry_id}")
            topic_ids = [
                row["topic_id"]
                for row in conn.execute(
                    "SELECT topic_id FROM topic_sources WHERE entry_id=? ORDER BY topic_id",
                    (entry_id,),
                ).fetchall()
            ]
            return {
                "topics": {
                    topic_id: [
                        dict(row)
                        for row in conn.execute(
                            """SELECT entry_id, position, enabled, source_revision
                               FROM topic_sources WHERE topic_id=? ORDER BY position""",
                            (topic_id,),
                        ).fetchall()
                    ]
                    for topic_id in topic_ids
                },
                "creator_works": [
                    dict(row)
                    for row in conn.execute(
                        """SELECT creator_id, work_id, decision, entry_id
                           FROM creator_works WHERE entry_id=?""",
                        (entry_id,),
                    ).fetchall()
                ],
                "reminders": [
                    dict(row)
                    for row in conn.execute(
                        "SELECT * FROM reminders WHERE entry_id=?", (entry_id,)
                    ).fetchall()
                ],
                "relations": [
                    dict(row)
                    for row in conn.execute(
                        """SELECT * FROM relations
                           WHERE source_entry_id=? OR target_entry_id=?""",
                        (entry_id, entry_id),
                    ).fetchall()
                ],
                "purposes": [
                    dict(row)
                    for row in conn.execute(
                        "SELECT * FROM purposes WHERE entry_id=?", (entry_id,)
                    ).fetchall()
                ],
            }

    def delete_entry_projection(
        self, entry_id: str, *, trash_id: str | None = None,
    ) -> dict[str, Any]:
        """Remove one rebuildable entry projection and return data needed for restoration."""
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM entries WHERE id=?", (entry_id,)).fetchone() is None:
                raise EntryNotFoundError(f"entry not found: {entry_id}")
            topic_ids = [
                row["topic_id"]
                for row in conn.execute(
                    "SELECT topic_id FROM topic_sources WHERE entry_id=? ORDER BY topic_id",
                    (entry_id,),
                ).fetchall()
            ]
            topic_sources: dict[str, list[dict[str, Any]]] = {}
            for topic_id in topic_ids:
                topic_sources[topic_id] = [
                    dict(row)
                    for row in conn.execute(
                        """SELECT entry_id, position, enabled, source_revision
                           FROM topic_sources WHERE topic_id=? ORDER BY position""",
                        (topic_id,),
                    ).fetchall()
                ]
            creator_works = [
                dict(row)
                for row in conn.execute(
                    """SELECT creator_id, work_id, decision, entry_id
                       FROM creator_works WHERE entry_id=?""",
                    (entry_id,),
                ).fetchall()
            ]
            reminders = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM reminders WHERE entry_id=?", (entry_id,)
                ).fetchall()
            ]
            relations = [
                dict(row)
                for row in conn.execute(
                    """SELECT * FROM relations
                       WHERE source_entry_id=? OR target_entry_id=?""",
                    (entry_id, entry_id),
                ).fetchall()
            ]
            purposes = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM purposes WHERE entry_id=?", (entry_id,)
                ).fetchall()
            ]
            chunk_ids = [
                row["id"]
                for row in conn.execute(
                    "SELECT id FROM chunks WHERE entry_id=?", (entry_id,)
                ).fetchall()
            ]
            if chunk_ids:
                placeholders = ",".join("?" for _ in chunk_ids)
                conn.execute(
                    f"DELETE FROM chunks_fts WHERE chunk_id IN ({placeholders})", chunk_ids
                )
            conn.execute(
                """UPDATE creator_works
                   SET decision='skipped', entry_id=NULL
                   WHERE entry_id=?""",
                (entry_id,),
            )
            if trash_id:
                conn.execute(
                    """INSERT OR REPLACE INTO trashed_entry_videos(trash_id,entry_id,video_id)
                       SELECT ?,id,video_id FROM entries WHERE id=?""", (trash_id, entry_id),
                )
            conn.execute("DELETE FROM entries WHERE id=?", (entry_id,))
        return {
            "topics": topic_sources,
            "creator_works": creator_works,
            "reminders": reminders,
            "relations": relations,
            "purposes": purposes,
        }

    def restore_entry_dependencies(
        self, entry_id: str, snapshot: dict[str, Any]
    ) -> dict[str, list[str]]:
        """Restore non-document projections after an entry has been recreated."""
        restored_creators: list[str] = []
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM entries WHERE id=?", (entry_id,)).fetchone() is None:
                raise EntryNotFoundError(f"entry not found: {entry_id}")
            for item in snapshot.get("creator_works", []):
                cursor = conn.execute(
                    """UPDATE creator_works SET decision='imported', entry_id=?
                       WHERE creator_id=? AND work_id=?""",
                    (entry_id, item.get("creator_id"), item.get("work_id")),
                )
                if cursor.rowcount:
                    restored_creators.append(str(item.get("creator_id")))
            for item in snapshot.get("reminders", []):
                conn.execute(
                    """INSERT OR REPLACE INTO reminders
                       (id, entry_id, data_json, status, system_id, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        item["id"],
                        entry_id,
                        item["data_json"],
                        item["status"],
                        item.get("system_id"),
                        item["updated_at"],
                    ),
                )
            for item in snapshot.get("relations", []):
                source_id = str(item.get("source_entry_id") or "")
                target_id = str(item.get("target_entry_id") or "")
                if not source_id or not target_id:
                    continue
                if not all(
                    conn.execute("SELECT 1 FROM entries WHERE id=?", (value,)).fetchone()
                    for value in (source_id, target_id)
                ):
                    continue
                conn.execute(
                    """INSERT OR REPLACE INTO relations
                       (source_entry_id, target_entry_id, relation_type, reason,
                        confidence, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        source_id,
                        target_id,
                        item["relation_type"],
                        item["reason"],
                        item["confidence"],
                        item["created_at"],
                    ),
                )
            for item in snapshot.get("purposes", []):
                conn.execute(
                    """INSERT OR REPLACE INTO purposes
                       (id, entry_id, data_json, created_at) VALUES (?, ?, ?, ?)""",
                    (item["id"], entry_id, item["data_json"], item["created_at"]),
                )
            conn.execute("DELETE FROM trashed_entry_videos WHERE entry_id=?", (entry_id,))
        return {"creator_ids": list(dict.fromkeys(restored_creators))}

    def upsert_entry(
        self,
        entry: EntryRecord,
        data: dict[str, Any],
        *,
        publish_documents: Callable[[], None] | None = None,
        publication_id: str | None = None,
        relations: list[dict[str, Any]] | None = None,
    ) -> EntryRecord:
        """Update metadata without rebuilding the existing search and reminder projections."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if active := _ACTIVE_CLAIM.get():
                self.assert_job_claim(conn, active[0])
            self._merge_created_reminder_states_conn(conn, entry.id, data)
            self._upsert_entry_conn(conn, self._entry_values(entry, data))
            if entry.status == "active":
                self._remember_tags_conn(conn, entry.tags, entry.created_at.isoformat())
            if relations is not None:
                self._replace_relations_conn(conn, entry.id, relations)
            if publish_documents is not None:
                publish_documents()
            if publication_id is not None:
                self._set_index_metadata_conn(conn, "entry_publication_id", publication_id)
            row = conn.execute("SELECT * FROM entries WHERE id=?", (entry.id,)).fetchone()
            persisted = self._entry_from_row(row)
        return persisted

    @staticmethod
    def _merge_created_reminder_states_conn(
        conn: sqlite3.Connection, entry_id: str, data: dict[str, Any]
    ) -> None:
        # System reminder creation can finish after the caller read the entry.
        states = {
            str(item.get("id")): item
            for item in data.get("reminder_states", [])
            if isinstance(item, dict)
        }
        for row in conn.execute(
            "SELECT data_json, system_id FROM reminders WHERE entry_id=? AND status='created'",
            (entry_id,),
        ):
            candidate = ReminderCandidate.model_validate_json(row["data_json"])
            states[candidate.id] = {
                "id": candidate.id,
                "status": "created",
                "system_id": row["system_id"],
            }
        if states:
            data["reminder_states"] = list(states.values())

    @staticmethod
    def _remember_tags_conn(conn: sqlite3.Connection, tags: list[str], captured_at: str) -> None:
        """Keep vocabulary history in the same transaction as entry publication."""
        from .tags import TagManager

        now = iso_now()
        captured_at = parse_datetime(captured_at).astimezone(UTC).isoformat()
        for name in TagManager._resolve(conn, tags):
            conn.execute(
                """INSERT INTO tags(name,last_used_at,created_at) VALUES (?,?,?)
                   ON CONFLICT(name) DO UPDATE SET
                   last_used_at=MAX(COALESCE(tags.last_used_at,''),excluded.last_used_at)""",
                (name, captured_at, now),
            )

    @staticmethod
    def _entry_values(entry: EntryRecord, data: dict[str, Any]) -> tuple[Any, ...]:
        return (
            entry.id,
            entry.video_id,
            entry.title,
            entry.original_url,
            entry.canonical_url,
            entry.raw_path,
            entry.source_path,
            entry.status,
            entry.media_status,
            entry.retention.value,
            int(entry.favorite),
            entry.media_expires_at.isoformat() if entry.media_expires_at else None,
            entry.summary,
            json.dumps(
                [item.model_dump(mode="json") for item in entry.inspirations],
                ensure_ascii=False,
            ),
            json.dumps(entry.tags, ensure_ascii=False),
            json.dumps(data, ensure_ascii=False),
            entry.created_at.isoformat(),
            entry.updated_at.isoformat(),
        )

    @staticmethod
    def _upsert_entry_conn(conn: sqlite3.Connection, values: tuple[Any, ...]) -> None:
        conn.execute(
            """INSERT INTO entries
                (id, video_id, title, original_url, canonical_url, raw_path, source_path, status,
                 media_status, retention, favorite, media_expires_at, summary,
                 purposes_json, tags_json, data_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                  title=excluded.title, canonical_url=excluded.canonical_url,
                  status=excluded.status, media_status=excluded.media_status,
                  retention=excluded.retention, favorite=excluded.favorite,
                  media_expires_at=excluded.media_expires_at,
                  summary=excluded.summary,
                  purposes_json=excluded.purposes_json, tags_json=excluded.tags_json,
                  data_json=excluded.data_json, updated_at=excluded.updated_at""",
            values,
        )

    def persist_entry_bundle(
        self,
        entry: EntryRecord,
        data: dict[str, Any],
        chunks: list[dict[str, Any]],
        relations: list[dict[str, Any]],
        reminders: list[ReminderCandidate],
        *,
        publish_documents: Callable[[], None] | None = None,
        finalize_job: Callable[[sqlite3.Connection], None] | None = None,
        publication_id: str | None = None,
    ) -> EntryRecord:
        """Atomically replace one entry and every rebuildable SQLite projection."""
        with self.connect() as conn:
            # Hold the writer reservation across publication: recovery/claiming
            # cannot transfer ownership after validation and before publication.
            conn.execute("BEGIN IMMEDIATE")
            if active := _ACTIVE_CLAIM.get():
                self.assert_job_claim(conn, active[0])
            self._persist_entry_bundle_conn(conn, entry, data, chunks, relations, reminders)
            if publish_documents is not None:
                publish_documents()
            if finalize_job is not None:
                finalize_job(conn)
            if publication_id is not None:
                self._set_index_metadata_conn(conn, "entry_publication_id", publication_id)
            # Read and decode the response before commit: a response failure must
            # not make the caller restore files after SQLite has already committed.
            row = conn.execute("SELECT * FROM entries WHERE id=?", (entry.id,)).fetchone()
            persisted = self._entry_from_row(row)
        return persisted

    def _persist_entry_bundle_conn(
        self,
        conn: sqlite3.Connection,
        entry: EntryRecord,
        data: dict[str, Any],
        chunks: list[dict[str, Any]],
        relations: list[dict[str, Any]],
        reminders: list[ReminderCandidate],
    ) -> None:
        """Persist one complete entry projection using the caller's connection."""
        now = iso_now()
        self._merge_created_reminder_states_conn(conn, entry.id, data)
        self._upsert_entry_conn(conn, self._entry_values(entry, data))
        if entry.status == "active":
            self._remember_tags_conn(conn, entry.tags, entry.created_at.isoformat())
        self._replace_chunks_conn(conn, entry.id, chunks)
        self._replace_relations_conn(conn, entry.id, relations)
        conn.execute("DELETE FROM reminders WHERE entry_id=? AND status='candidate'", (entry.id,))
        created_ids = {
            ReminderCandidate.model_validate_json(row["data_json"]).id
            for row in conn.execute(
                "SELECT data_json FROM reminders WHERE entry_id=? "
                "AND status IN ('created','creating')",
                (entry.id,),
            ).fetchall()
        }
        persisted_states = {
            str(item.get("id")): item
            for item in data.get("reminder_states", [])
            if isinstance(item, dict) and item.get("status") == "created"
        }
        conn.executemany(
            """INSERT INTO reminders
               (id, entry_id, data_json, status, system_id, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                (
                    self._reminder_storage_id(entry.id, reminder.id),
                    entry.id,
                    reminder.model_dump_json(),
                    "created" if reminder.id in persisted_states else "candidate",
                    persisted_states.get(reminder.id, {}).get("system_id"),
                    now,
                )
                for reminder in reminders
                if reminder.id not in created_ids
            ],
        )

    def replace_knowledge_cache(
        self,
        *,
        entries: list[
            tuple[
                EntryRecord,
                dict[str, Any],
                list[dict[str, Any]],
                list[dict[str, Any]],
                list[ReminderCandidate],
            ]
        ],
        creators: list[tuple[CreatorRecord, list[CreatorWorkRecord]]],
        topics: list[tuple[ResearchTopic, list[TopicArtifact]]],
        embedding_signature: str,
        collections=None,
    ) -> None:
        """Replace every rebuildable projection in one SQLite transaction."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run_items = [
                dict(row) for row in conn.execute("SELECT * FROM creator_run_items").fetchall()
            ]
            last_job_links = [
                dict(row)
                for row in conn.execute(
                    """SELECT creator_id, work_id, last_job_id
                       FROM creator_works WHERE last_job_id IS NOT NULL"""
                ).fetchall()
            ]
            self._clear_knowledge_cache_conn(conn, include_creators=True)
            # Every relation target must exist, including forward and cyclic links.
            for entry, data, _, _, _ in entries:
                self._upsert_entry_conn(conn, self._entry_values(entry, data))
            for entry, data, chunks, relations, reminders in entries:
                self._persist_entry_bundle_conn(conn, entry, data, chunks, relations, reminders)
            for creator, works in creators:
                self._restore_creator_bundle_conn(conn, creator, works)
            from .collection_store import CollectionStore

            for profile, works in collections or []:
                CollectionStore.restore_bundle_conn(conn, profile, works)
            for topic, artifacts in topics:
                self._restore_topic_bundle_conn(conn, topic, artifacts)

            for item in run_items:
                valid = (
                    conn.execute("SELECT 1 FROM jobs_v17 WHERE id=?", (item["job_id"],)).fetchone()
                    and conn.execute(
                        "SELECT 1 FROM creator_works WHERE creator_id=? AND work_id=?",
                        (item["creator_id"], item["work_id"]),
                    ).fetchone()
                )
                if not valid:
                    continue
                conn.execute(
                    """INSERT INTO creator_run_items
                       (job_id, creator_id, work_id, ordinal, is_new, child_job_id)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        item["job_id"],
                        item["creator_id"],
                        item["work_id"],
                        item["ordinal"],
                        item["is_new"],
                        item["child_job_id"],
                    ),
                )
            for item in last_job_links:
                if (
                    conn.execute(
                        "SELECT 1 FROM jobs_v17 WHERE id=?", (item["last_job_id"],)
                    ).fetchone()
                    is None
                ):
                    continue
                if (
                    conn.execute(
                        "SELECT 1 FROM creator_works WHERE creator_id=? AND work_id=?",
                        (item["creator_id"], item["work_id"]),
                    ).fetchone()
                    is None
                ):
                    continue
                conn.execute(
                    """UPDATE creator_works SET last_job_id=?
                       WHERE creator_id=? AND work_id=?""",
                    (item["last_job_id"], item["creator_id"], item["work_id"]),
                )
            self._set_index_metadata_conn(conn, "embedding_signature", embedding_signature)
            self._set_index_metadata_conn(conn, "lexical_version", _LEXICAL_VERSION)

    def clear_knowledge_cache(self, *, include_creators: bool = False) -> None:
        """Remove only rebuildable knowledge projections; keep jobs and maintenance history."""
        with self.connect() as conn:
            self._clear_knowledge_cache_conn(conn, include_creators=include_creators)

    @staticmethod
    def _clear_knowledge_cache_conn(
        conn: sqlite3.Connection, *, include_creators: bool = False
    ) -> None:
        conn.execute("DELETE FROM chunks_fts")
        conn.execute("DELETE FROM topic_artifacts")
        conn.execute("DELETE FROM research_topics")
        conn.execute("DELETE FROM entries")
        if include_creators:
            conn.execute("DELETE FROM creators")
            conn.execute("DELETE FROM collections")
        conn.execute("DELETE FROM index_metadata")

    def get_index_metadata(self, key: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM index_metadata WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_index_metadata(self, key: str, value: str) -> None:
        with self.connect() as conn:
            self._set_index_metadata_conn(conn, key, value)

    @staticmethod
    def _set_index_metadata_conn(conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            """INSERT INTO index_metadata(key, value, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value,
               updated_at=excluded.updated_at""",
            (key, value, iso_now()),
        )

    def add_inspiration(self, entry_id: str, inspiration: InspirationInput) -> EntryRecord:
        entry = self.get_entry(entry_id)
        if inspiration in entry.inspirations:
            return entry
        inspiration_id = uuid.uuid4().hex
        now = iso_now()
        inspirations = [*entry.inspirations, inspiration]
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO purposes(id, entry_id, data_json, created_at) VALUES (?, ?, ?, ?)",
                (inspiration_id, entry_id, inspiration.model_dump_json(), now),
            )
            conn.execute(
                "UPDATE entries SET purposes_json=?, updated_at=? WHERE id=?",
                (
                    json.dumps(
                        [item.model_dump(mode="json") for item in inspirations],
                        ensure_ascii=False,
                    ),
                    now,
                    entry_id,
                ),
            )
        return self.get_entry(entry_id)

    def add_purpose(self, entry_id: str, purpose: InspirationInput) -> EntryRecord:
        """Deprecated compatibility alias; use add_inspiration."""
        return self.add_inspiration(entry_id, purpose)

    def migrate_inspiration_vocabulary(self) -> int:
        """Rename user-facing JSON keys without changing the legacy SQLite schema."""
        changed = 0
        with self.connect() as conn:
            rows = conn.execute("SELECT id, data_json FROM entries").fetchall()
            for row in rows:
                data = json.loads(row["data_json"])
                row_changed = False
                if "purposes" in data and "inspirations" not in data:
                    data["inspirations"] = data.pop("purposes")
                    row_changed = True
                if analysis := data.get("analysis"):
                    rendered = json.dumps(analysis, ensure_ascii=False)
                    migrated = rendered.replace("用户用途：", "用户灵感：")
                    if migrated != rendered:
                        data["analysis"] = json.loads(migrated)
                        row_changed = True
                if relations := data.get("relations"):
                    rendered = json.dumps(relations, ensure_ascii=False)
                    migrated = rendered.replace("用途、摘要", "灵感、摘要")
                    if migrated != rendered:
                        data["relations"] = json.loads(migrated)
                        row_changed = True
                if row_changed:
                    conn.execute(
                        "UPDATE entries SET data_json=?, updated_at=? WHERE id=?",
                        (json.dumps(data, ensure_ascii=False), iso_now(), row["id"]),
                    )
                    changed += 1
            conn.execute("UPDATE chunks SET kind='inspiration' WHERE kind='purpose'")
        return changed

    def remove_external_validation(self) -> dict[str, int]:
        changed_entries = 0
        changed_jobs = 0
        with self.connect() as conn:
            entry_columns = {
                row["name"] for row in conn.execute("PRAGMA table_info(entries)").fetchall()
            }
            has_verification_column = "verification_status" in entry_columns
            has_fact_checks_table = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_checks'"
                ).fetchone()
                is not None
            )
            rows = conn.execute("SELECT id, data_json FROM entries").fetchall()
            for row in rows:
                data = json.loads(row["data_json"])
                changed = bool(data.pop("fact_checks", None))
                if analysis := data.get("analysis"):
                    rendered = json.dumps(analysis, ensure_ascii=False)
                    migrated = rendered.replace(
                        "具体版本和参数仍处于外部未核验状态。",
                        "具体版本和参数需结合原始配方与实际冲煮进一步确认。",
                    )
                    if migrated != rendered:
                        data["analysis"] = json.loads(migrated)
                        changed = True
                for claim in data.get("analysis", {}).get("claims", []):
                    if "verification_status" in claim:
                        claim.pop("verification_status")
                        changed = True
                if changed:
                    changed_entries += 1
                    conn.execute(
                        "UPDATE entries SET data_json=?, updated_at=? WHERE id=?",
                        (json.dumps(data, ensure_ascii=False), iso_now(), row["id"]),
                    )
            removed_checks = 0
            if has_fact_checks_table:
                removed_checks = conn.execute("DELETE FROM fact_checks").rowcount
                conn.execute("DROP TABLE fact_checks")
            jobs = conn.execute(
                "SELECT id, status, artifacts_json, result_json FROM jobs_v17"
            ).fetchall()
            for job in jobs:
                artifacts = json.loads(job["artifacts_json"])
                result = json.loads(job["result_json"])
                changed = "pending_fact_checks" in result
                result.pop("pending_fact_checks", None)
                if warnings := result.get("warnings"):
                    filtered = [item for item in warnings if "核验" not in item]
                    if filtered != warnings:
                        result["warnings"] = filtered
                        changed = True
                for claim in artifacts.get("analysis", {}).get("claims", []):
                    if "verification_status" in claim:
                        claim.pop("verification_status")
                        changed = True
                status = job["status"]
                if status == JobStatus.COMPLETED_WITH_WARNINGS.value and not result.get("warnings"):
                    status = JobStatus.COMPLETED.value
                    changed = True
                if changed:
                    conn.execute(
                        """UPDATE jobs_v17 SET status=?, artifacts_json=?, result_json=?,
                           updated_at=? WHERE id=?""",
                        (
                            status,
                            json.dumps(artifacts, ensure_ascii=False),
                            json.dumps(result, ensure_ascii=False),
                            iso_now(),
                            job["id"],
                        ),
                    )
                    changed_jobs += 1
            if has_verification_column:
                conn.execute("ALTER TABLE entries DROP COLUMN verification_status")
        return {
            "entries": changed_entries,
            "jobs": changed_jobs,
            "removed_checks": removed_checks,
        }

    def replace_review_issues(self, job_id: str, issues: list[ReviewIssue]) -> None:
        now = iso_now()
        with self.connect() as conn:
            conn.execute("DELETE FROM review_issues WHERE job_id=?", (job_id,))
            conn.executemany(
                """INSERT INTO review_issues(id, job_id, data_json, status, created_at, updated_at)
                   VALUES (?, ?, ?, 'open', ?, ?)""",
                [
                    (
                        f"{job_id}:{issue.id}",
                        job_id,
                        issue.model_dump_json(),
                        now,
                        now,
                    )
                    for issue in issues
                ],
            )

    def get_review_issues(self, job_id: str, *, open_only: bool = False) -> list[ReviewIssue]:
        query = "SELECT data_json FROM review_issues WHERE job_id=?"
        params: list[Any] = [job_id]
        if open_only:
            query += " AND status='open'"
        query += " ORDER BY created_at"
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [ReviewIssue.model_validate_json(row["data_json"]) for row in rows]

    def resolve_review_issues(self, job_id: str, resolutions: dict[str, str]) -> list[ReviewIssue]:
        issues = self.get_review_issues(job_id)
        known = {issue.id for issue in issues}
        unknown = set(resolutions) - known
        if unknown:
            raise JobStateError(f"unknown review issue ids: {sorted(unknown)}")
        now = iso_now()
        resolved: list[ReviewIssue] = []
        with self.connect() as conn:
            for issue in issues:
                issue.resolution = resolutions.get(issue.id, issue.raw_text)
                conn.execute(
                    """UPDATE review_issues SET data_json=?, status='resolved', updated_at=?
                       WHERE job_id=? AND (id=? OR id=?)""",
                    (
                        issue.model_dump_json(),
                        now,
                        job_id,
                        issue.id,
                        f"{job_id}:{issue.id}",
                    ),
                )
                resolved.append(issue)
        return resolved

    def replace_reminders(self, entry_id: str, reminders: list[ReminderCandidate]) -> None:
        now = iso_now()
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM reminders WHERE entry_id=? AND status='candidate'", (entry_id,)
            )
            conn.executemany(
                """INSERT OR REPLACE INTO reminders
                   (id, entry_id, data_json, status, system_id, updated_at)
                   VALUES (?, ?, ?, 'candidate', NULL, ?)""",
                [
                    (
                        self._reminder_storage_id(entry_id, reminder.id),
                        entry_id,
                        reminder.model_dump_json(),
                        now,
                    )
                    for reminder in reminders
                ],
            )

    def get_reminder(
        self, entry_id: str, reminder_id: str
    ) -> tuple[ReminderCandidate, str, str | None]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM reminders WHERE entry_id=? AND id IN (?, ?)",
                (entry_id, reminder_id, self._reminder_storage_id(entry_id, reminder_id)),
            ).fetchone()
        if row is None:
            raise EntryNotFoundError(f"reminder not found: {reminder_id}")
        return (
            ReminderCandidate.model_validate_json(row["data_json"]),
            row["status"],
            row["system_id"],
        )

    def mark_reminder_created(self, entry_id: str, reminder_id: str, system_id: str) -> None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT data_json FROM reminders WHERE entry_id=? AND id IN (?, ?)",
                (entry_id, reminder_id, self._reminder_storage_id(entry_id, reminder_id)),
            ).fetchone()
            if row is None:
                raise EntryNotFoundError(f"reminder not found: {reminder_id}")
            candidate = ReminderCandidate.model_validate_json(row["data_json"])
            conn.execute(
                """UPDATE reminders SET status='created', system_id=?, updated_at=?
                   WHERE entry_id=? AND id IN (?, ?)""",
                (
                    system_id,
                    iso_now(),
                    entry_id,
                    reminder_id,
                    self._reminder_storage_id(entry_id, reminder_id),
                ),
            )
            entry_row = conn.execute(
                "SELECT data_json FROM entries WHERE id=?", (entry_id,)
            ).fetchone()
            if entry_row is None:
                raise EntryNotFoundError(f"entry not found: {entry_id}")
            data = json.loads(entry_row["data_json"])
            states = [
                item
                for item in data.get("reminder_states", [])
                if isinstance(item, dict) and str(item.get("id")) != candidate.id
            ]
            states.append(
                {
                    "id": candidate.id,
                    "status": "created",
                    "system_id": system_id,
                }
            )
            data["reminder_states"] = states
            conn.execute(
                "UPDATE entries SET data_json=?, updated_at=? WHERE id=?",
                (json.dumps(data, ensure_ascii=False), iso_now(), entry_id),
            )

    def claim_reminder_creation(
        self, entry_id: str, reminder_id: str, candidate: ReminderCandidate
    ) -> bool:
        storage_id = self._reminder_storage_id(entry_id, reminder_id)
        stale_before = (utc_now() - timedelta(minutes=10)).isoformat()
        with self.connect() as conn:
            changed = conn.execute(
                """UPDATE reminders SET status='creating', data_json=?, updated_at=?
                   WHERE entry_id=? AND id IN (?, ?)
                     AND (status='candidate' OR (status='creating' AND updated_at<=?))""",
                (
                    candidate.model_dump_json(),
                    iso_now(),
                    entry_id,
                    reminder_id,
                    storage_id,
                    stale_before,
                ),
            ).rowcount
            if changed:
                return True
            row = conn.execute(
                "SELECT status FROM reminders WHERE entry_id=? AND id IN (?, ?)",
                (entry_id, reminder_id, storage_id),
            ).fetchone()
        if row and row["status"] in {"created", "creating"}:
            return False
        raise JobStateError("该提醒正在由另一个进程创建，请稍后重试")

    def release_reminder_creation(self, entry_id: str, reminder_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """UPDATE reminders SET status='candidate', updated_at=?
                   WHERE entry_id=? AND id IN (?, ?) AND status='creating'""",
                (
                    iso_now(),
                    entry_id,
                    reminder_id,
                    self._reminder_storage_id(entry_id, reminder_id),
                ),
            )

    @staticmethod
    def _reminder_storage_id(entry_id: str, reminder_id: str) -> str:
        """Namespace model-provided reminder IDs without changing the public ID."""
        return f"{entry_id}:{reminder_id}"

    def replace_chunks(self, entry_id: str, chunks: list[dict[str, Any]]) -> None:
        with self.connect() as conn:
            self._replace_chunks_conn(conn, entry_id, chunks)

    @staticmethod
    def _replace_chunks_conn(
        conn: sqlite3.Connection, entry_id: str, chunks: list[dict[str, Any]]
    ) -> None:
        now = iso_now()
        old_ids = [
            row["id"]
            for row in conn.execute(
                "SELECT id FROM chunks WHERE entry_id=?", (entry_id,)
            ).fetchall()
        ]
        if old_ids:
            placeholders = ",".join("?" for _ in old_ids)
            conn.execute(f"DELETE FROM chunks_fts WHERE chunk_id IN ({placeholders})", old_ids)
        conn.execute("DELETE FROM chunks WHERE entry_id=?", (entry_id,))
        for chunk in chunks:
            chunk_id = chunk.get("id") or uuid.uuid4().hex
            embedding = chunk.get("embedding")
            conn.execute(
                """INSERT INTO chunks
                   (id, entry_id, kind, text, timestamp_ms, image_index,
                    purposes_text, tags_text, embedding_json, stale, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    chunk_id,
                    entry_id,
                    chunk.get("kind", "text"),
                    chunk["text"],
                    chunk.get("timestamp_ms"),
                    chunk.get("image_index"),
                    chunk.get("purposes_text", ""),
                    chunk.get("tags_text", ""),
                    json.dumps(embedding) if embedding is not None else None,
                    int(chunk.get("stale", False)),
                    now,
                ),
            )
            # Keep the JSON projection for existing consumers. The float32 cache
            # is disposable and deleted with the owning chunk in this transaction.
            conn.execute(
                """INSERT INTO chunk_vectors
                   (chunk_id, embedding, relation_source, relation_target) VALUES (?, ?, ?, ?)""",
                (chunk_id, *(
                    np.asarray(chunk[key], dtype="<f4").tobytes()
                    if chunk.get(key) is not None else None
                    for key in ("embedding", "relation_source", "relation_target")
                )),
            )
            conn.execute(
                """INSERT INTO chunks_fts(chunk_id, entry_id, text, purposes, tags)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    chunk_id,
                    entry_id,
                    lexical_document(chunk["text"]),
                    lexical_document(chunk.get("purposes_text", "")),
                    lexical_document(chunk.get("tags_text", "")),
                ),
            )

    def cached_embeddings(self, entry_id: str, signature: str) -> dict[str, list[float]]:
        """Reuse only the same entry's unchanged text in the same vector space."""
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT c.text, v.embedding FROM chunks c
                   JOIN chunk_vectors v ON v.chunk_id=c.id
                   WHERE c.entry_id=? AND v.embedding IS NOT NULL AND
                        (SELECT value FROM index_metadata WHERE key='embedding_signature')=?""",
                (entry_id, signature),
            )
            return {
                row["text"]: np.frombuffer(row["embedding"], dtype="<f4").tolist()
                for row in rows
            }

    def relation_vectors(self) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(
                """SELECT c.entry_id, e.title, e.source_path, v.relation_source,
                          COALESCE(v.relation_target, v.embedding) AS relation_target
                   FROM chunks c JOIN chunk_vectors v ON v.chunk_id=c.id
                   JOIN entries e ON e.id=c.entry_id
                   WHERE c.kind='summary' AND c.stale=0 ORDER BY c.rowid"""
            ).fetchall()

    @staticmethod
    def vector_batches(
        conn: sqlite3.Connection,
        *,
        include_stale: bool = False,
        entry_ids: Collection[str] | None = None,
        chunk_ids: Collection[str] | None = None,
        claims_only: bool = False,
    ) -> Iterable[list[sqlite3.Row]]:
        clauses = [] if include_stale else ["c.stale=0"]
        values = []
        for column, ids in (("entry_id", entry_ids), ("id", chunk_ids)):
            if ids is None:
                continue
            if not ids:
                return
            placeholders = ",".join("?" for _ in ids)
            clauses.append(f"c.{column} IN ({placeholders})")
            values.extend(ids)
        if claims_only:
            clauses.append("c.kind IN ('knowledge_atom', 'claim')")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        cursor = conn.execute(
            """SELECT c.id, c.entry_id, c.kind, v.embedding
               FROM chunks c LEFT JOIN chunk_vectors v ON v.chunk_id=c.id""" + where,
            values,
        )
        while batch := cursor.fetchmany(512):
            yield batch

    def search_entries(
        self, conn: sqlite3.Connection, entry_ids: Collection[str],
    ) -> dict[str, tuple[EntryRecord, dict[str, Any]]]:
        if not entry_ids:
            return {}
        placeholders = ",".join("?" for _ in entry_ids)
        return {
            row["id"]: (self._entry_from_row(row), json.loads(row["data_json"]))
            for row in conn.execute(
                f"SELECT * FROM entries WHERE id IN ({placeholders})", tuple(entry_ids)
            )
        }

    @staticmethod
    def search_chunks(
        conn: sqlite3.Connection, ids: Collection[str],
    ) -> dict[str, sqlite3.Row]:
        if not ids:
            return {}
        placeholders = ",".join("?" for _ in ids)
        return {
            row["id"]: row
            for row in conn.execute(
                f"""SELECT id, entry_id, text, kind, timestamp_ms, image_index
                    FROM chunks WHERE id IN ({placeholders})""", tuple(ids)
            )
        }

    def fetch_chunks(
        self,
        *,
        include_stale: bool = False,
        entry_ids: Collection[str] | None = None,
    ) -> list[dict[str, Any]]:
        if entry_ids is not None and not entry_ids:
            return []
        query = "SELECT * FROM chunks"
        clauses: list[str] = []
        values: list[Any] = []
        if not include_stale:
            clauses.append("stale=0")
        if entry_ids is not None:
            placeholders = ",".join("?" for _ in entry_ids)
            clauses.append(f"entry_id IN ({placeholders})")
            values.extend(entry_ids)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        with self.connect() as conn:
            rows = conn.execute(query, values).fetchall()
        return [dict(row) for row in rows]

    def entry_chunk_count(self, entry_id: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS count FROM chunks WHERE entry_id=?", (entry_id,)
            ).fetchone()
        return int(row["count"])

    def fts_search(
        self,
        query: str,
        *,
        relaxed_query: str | None = None,
        raw_query: str | None = None,
        include_stale: bool = False,
        limit: int = 50,
        entry_ids: Collection[str] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        if entry_ids is not None and not entry_ids:
            return []
        conditions = [] if include_stale else ["c.stale=0"]
        filter_values: list[Any] = []
        if entry_ids is not None:
            placeholders = ",".join("?" for _ in entry_ids)
            conditions.append(f"c.entry_id IN ({placeholders})")
            filter_values.extend(entry_ids)
        filter_clause = "" if not conditions else "AND " + " AND ".join(conditions)
        rows: list[dict[str, Any]] = []
        # Search only passage text. Tags are work-level matches on the summary.
        fields = "c.*" if conn is None else "c.id, c.entry_id"
        with (self.connect() if conn is None else nullcontext(conn)) as reader:

            def append_fts(
                match_query: str, match_kind: str, quality: float, *, tags: bool = False
            ) -> None:
                if not match_query or len(rows) >= limit:
                    return
                column = "tags" if tags else "text"
                restrict = "AND c.kind='summary'" if tags else ""
                # Only partial matches need passage text before ranking.
                projection = fields
                if conn is not None and match_kind == "fts_relaxed":
                    projection += ", c.text"
                try:
                    matched = reader.execute(
                        f"""SELECT {projection}, bm25(chunks_fts, 0, 0, 1.0, 1.6, 0.8) AS rank
                            FROM chunks_fts JOIN chunks c ON c.id=chunks_fts.chunk_id
                            WHERE chunks_fts MATCH ? {filter_clause} {restrict}
                            ORDER BY rank LIMIT ?""",
                        (f"{column} : ({match_query})", *filter_values, limit),
                    ).fetchall()
                except sqlite3.OperationalError:
                    return
                seen = {row["id"] for row in rows}
                rows.extend(
                    {
                        **dict(row),
                        "match_kind": match_kind,
                        "match_quality": quality,
                    }
                    for row in matched
                    if row["id"] not in seen
                )

            append_fts(query, "fts_strict", 1.0)
            exact_query = (raw_query if raw_query is not None else query).strip()
            if exact_query:
                escaped = exact_query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                like_conditions = ["c.text LIKE ? ESCAPE '\\'"]
                if not include_stale:
                    like_conditions.append("c.stale=0")
                if entry_ids is not None:
                    placeholders = ",".join("?" for _ in entry_ids)
                    like_conditions.append(f"c.entry_id IN ({placeholders})")
                like_rows = reader.execute(
                    f"""SELECT {fields} FROM chunks c
                        WHERE {" AND ".join(like_conditions)} LIMIT ?""",
                    (f"%{escaped}%", *filter_values, limit),
                ).fetchall()
                seen = {row["id"] for row in rows}
                rows.extend(
                    {
                        **dict(row),
                        "rank": None,
                        "match_kind": "exact_substring",
                        "match_quality": 0.95,
                    }
                    for row in like_rows
                    if row["id"] not in seen
                )
            append_fts(query, "tags", 0.85, tags=True)
            if relaxed_query:
                append_fts(relaxed_query, "fts_relaxed", 0.72)
        return rows[:limit]

    def replace_relations(self, source_entry_id: str, relations: list[dict[str, Any]]) -> None:
        with self.connect() as conn:
            self._replace_relations_conn(conn, source_entry_id, relations)

    @staticmethod
    def _replace_relations_conn(
        conn: sqlite3.Connection, source_entry_id: str, relations: list[dict[str, Any]]
    ) -> None:
        now = iso_now()
        conn.execute("DELETE FROM relations WHERE source_entry_id=?", (source_entry_id,))
        conn.executemany(
            """INSERT OR REPLACE INTO relations
               (source_entry_id, target_entry_id, relation_type, reason, confidence, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            [
                (
                    source_entry_id,
                    relation["target_entry_id"],
                    relation.get("relation_type", "related"),
                    relation.get("reason", "语义相关"),
                    float(relation.get("confidence", 0)),
                    now,
                )
                for relation in relations
            ],
        )

    def get_relations(self, entry_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT r.*, e.title AS target_title, e.source_path AS target_source_path
                   FROM relations r JOIN entries e ON e.id=r.target_entry_id
                   WHERE r.source_entry_id=? ORDER BY r.confidence DESC""",
                (entry_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    @contextmanager
    def topic_publication(self, publication_id: str) -> Iterable[sqlite3.Connection]:
        """Commit the topic, source selection and file recovery receipt together."""
        with self.connect() as conn:
            self._set_index_metadata_conn(conn, "entry_publication_id", publication_id)
            yield conn

    def create_topic(
        self,
        *,
        topic_id: str,
        title: str,
        goal: str = "",
        instructions: str = "",
        source_revision: str,
        creation_digest: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> ResearchTopic:
        now = iso_now()
        with (self.connect() if conn is None else nullcontext(conn)) as conn:
            conn.execute(
                """INSERT INTO research_topics
                   (id,title,goal,instructions,source_revision,created_at,updated_at,creation_digest)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (topic_id, title, goal, instructions, source_revision, now, now, creation_digest),
            )
            return self.get_topic(topic_id, conn=conn)

    def get_topic(
        self, topic_id: str, *, conn: sqlite3.Connection | None = None,
    ) -> ResearchTopic:
        with (self.connect() if conn is None else nullcontext(conn)) as conn:
            row = conn.execute("SELECT * FROM research_topics WHERE id=?", (topic_id,)).fetchone()
            sources = conn.execute(
                """SELECT s.*, e.title
                   FROM topic_sources s JOIN entries e ON e.id=s.entry_id
                   WHERE s.topic_id=? ORDER BY s.position""",
                (topic_id,),
            ).fetchall()
        if row is None:
            raise KeyError(f"专题不存在：{topic_id}")
        return self._topic_from_rows(row, sources)

    def list_topics(self, *, conn: sqlite3.Connection | None = None) -> list[ResearchTopic]:
        with (self.connect() if conn is None else nullcontext(conn)) as conn:
            rows = conn.execute("SELECT * FROM research_topics ORDER BY updated_at DESC").fetchall()
            return [self.get_topic(row["id"], conn=conn) for row in rows]

    def delete_topic_projection(self, topic_id: str) -> None:
        """Remove only the topic, its source associations, and its saved notes."""
        with self.connect() as conn:
            if not conn.execute("DELETE FROM research_topics WHERE id=?", (topic_id,)).rowcount:
                raise KeyError(f"专题不存在：{topic_id}")

    def set_topic_sources(
        self,
        topic_id: str,
        sources: list[tuple[str, bool, str]],
        *,
        source_revision: str,
        conn: sqlite3.Connection | None = None,
    ) -> ResearchTopic:
        if len({entry_id for entry_id, _, _ in sources}) != len(sources):
            raise ValueError("专题来源不能重复")
        with (self.connect() if conn is None else nullcontext(conn)) as conn:
            self.get_topic(topic_id, conn=conn)
            for entry_id, _, _ in sources:
                if conn.execute("SELECT 1 FROM entries WHERE id=?", (entry_id,)).fetchone() is None:
                    raise EntryNotFoundError(f"entry not found: {entry_id}")
            conn.execute("DELETE FROM topic_sources WHERE topic_id=?", (topic_id,))
            conn.executemany(
                """INSERT INTO topic_sources
                   (topic_id, entry_id, position, enabled, source_revision)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (topic_id, entry_id, position, int(enabled), revision)
                    for position, (entry_id, enabled, revision) in enumerate(sources, start=1)
                ],
            )
            now = iso_now()
            conn.execute(
                """UPDATE research_topics SET source_revision=?, updated_at=? WHERE id=?""",
                (source_revision, now, topic_id),
            )
            conn.execute(
                """UPDATE topic_artifacts SET status='needs_update', updated_at=?
                   WHERE topic_id=? AND user_authored=0 AND source_revision<>?""",
                (now, topic_id, source_revision),
            )
            return self.get_topic(topic_id, conn=conn)

    def update_topic_revision(
        self,
        topic_id: str,
        *,
        source_revision: str,
        source_versions: dict[str, str],
        conn: sqlite3.Connection | None = None,
    ) -> ResearchTopic:
        now = iso_now()
        with (self.connect() if conn is None else nullcontext(conn)) as conn:
            conn.execute(
                "UPDATE research_topics SET source_revision=?, updated_at=? WHERE id=?",
                (source_revision, now, topic_id),
            )
            conn.executemany(
                """UPDATE topic_sources SET source_revision=?
                   WHERE topic_id=? AND entry_id=?""",
                [(revision, topic_id, entry_id) for entry_id, revision in source_versions.items()],
            )
            conn.execute(
                """UPDATE topic_artifacts SET status='needs_update', updated_at=?
                   WHERE topic_id=? AND user_authored=0 AND source_revision<>?""",
                (now, topic_id, source_revision),
            )
            return self.get_topic(topic_id, conn=conn)

    def enabled_topic_entry_ids(
        self, topic_id: str, *, conn: sqlite3.Connection | None = None
    ) -> list[str]:
        with (self.connect() if conn is None else nullcontext(conn)) as reader:
            exists = reader.execute("SELECT 1 FROM research_topics WHERE id=?", (topic_id,))
            if not exists.fetchone():
                raise KeyError(f"专题不存在：{topic_id}")
            rows = reader.execute(
                """SELECT entry_id FROM topic_sources
                   WHERE topic_id=? AND enabled=1 ORDER BY position""",
                (topic_id,),
            ).fetchall()
        return [row["entry_id"] for row in rows]

    def save_topic_artifact(
        self,
        artifact: TopicArtifact,
        *,
        publish_documents: Callable[
            [list[TopicArtifact]], list[TopicArtifact] | None
        ] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> TopicArtifact:
        """Save a note and any handwritten edits returned by its publisher in one transaction."""
        with (self.connect() if conn is None else nullcontext(conn)) as conn:
            self._save_topic_artifact_conn(conn, artifact)
            row = conn.execute(
                "SELECT * FROM topic_artifacts WHERE id=?", (artifact.id,)
            ).fetchone()
            persisted = self._topic_artifact_from_row(row)
            if publish_documents is not None:
                edits = publish_documents(self._list_topic_artifacts_conn(conn, persisted.topic_id))
                for edited in edits or ():
                    self._save_topic_artifact_conn(conn, edited)
        return persisted

    @staticmethod
    def _save_topic_artifact_conn(conn: sqlite3.Connection, artifact: TopicArtifact) -> None:
        conn.execute(
            """INSERT INTO topic_artifacts
               (id, topic_id, kind, title, content_markdown, source_revision,
                source_revisions_json, status, prompt_version, user_authored,
                created_at, updated_at, note_type, open_questions_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                title=excluded.title, content_markdown=excluded.content_markdown,
                note_type=excluded.note_type, open_questions_json=excluded.open_questions_json,
                source_revision=excluded.source_revision,
                source_revisions_json=excluded.source_revisions_json,
                status=excluded.status, prompt_version=excluded.prompt_version,
                updated_at=excluded.updated_at""",
            (
                artifact.id, artifact.topic_id, artifact.kind, artifact.title,
                artifact.content_markdown, artifact.source_revision,
                json.dumps([item.model_dump(mode="json") for item in artifact.source_revisions],
                           ensure_ascii=False, default=str),
                artifact.status, artifact.prompt_version, int(artifact.user_authored),
                artifact.created_at.isoformat(), artifact.updated_at.isoformat(),
                artifact.note_type, json.dumps(artifact.open_questions, ensure_ascii=False),
            ),
        )

    def restore_topic_bundle(
        self, topic: ResearchTopic, artifacts: list[TopicArtifact]
    ) -> ResearchTopic:
        """Restore a topic projection after its entry rows have been rebuilt."""
        with self.connect() as conn:
            self._restore_topic_bundle_conn(conn, topic, artifacts)
        return self.get_topic(topic.id)

    def _restore_topic_bundle_conn(
        self,
        conn: sqlite3.Connection,
        topic: ResearchTopic,
        artifacts: list[TopicArtifact],
    ) -> None:
        """Restore one topic, its sources, and artifacts using one connection."""
        conn.execute(
            """INSERT INTO research_topics
               (id,title,goal,instructions,source_revision,created_at,updated_at,creation_digest)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET title=excluded.title, goal=excluded.goal,
               creation_digest=excluded.creation_digest,
               instructions=excluded.instructions, source_revision=excluded.source_revision,
               created_at=excluded.created_at, updated_at=excluded.updated_at""",
            (
                topic.id,
                topic.title,
                topic.goal,
                topic.instructions,
                topic.source_revision,
                topic.created_at.isoformat(),
                topic.updated_at.isoformat(),
                topic.creation_digest,
            ),
        )
        conn.execute("DELETE FROM topic_sources WHERE topic_id=?", (topic.id,))
        valid_sources = [
            source
            for source in topic.sources
            if conn.execute("SELECT 1 FROM entries WHERE id=?", (source.entry_id,)).fetchone()
        ]
        conn.executemany(
            """INSERT INTO topic_sources
               (topic_id, entry_id, position, enabled, source_revision)
               VALUES (?, ?, ?, ?, ?)""",
            [
                (
                    topic.id,
                    source.entry_id,
                    position,
                    int(source.enabled),
                    source.source_revision.isoformat(),
                )
                for position, source in enumerate(valid_sources, start=1)
            ],
        )
        for artifact in artifacts:
            self._save_topic_artifact_conn(conn, artifact)

    def get_topic_artifact(self, artifact_id: str) -> TopicArtifact:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM topic_artifacts WHERE id=?", (artifact_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"专题成果不存在：{artifact_id}")
        return self._topic_artifact_from_row(row)

    def list_topic_artifacts(
        self, topic_id: str, *, conn: sqlite3.Connection | None = None,
    ) -> list[TopicArtifact]:
        with (self.connect() if conn is None else nullcontext(conn)) as conn:
            self.get_topic(topic_id, conn=conn)
            return self._list_topic_artifacts_conn(conn, topic_id)

    def _list_topic_artifacts_conn(
        self, conn: sqlite3.Connection, topic_id: str
    ) -> list[TopicArtifact]:
        rows = conn.execute("SELECT * FROM topic_artifacts WHERE topic_id=?", (topic_id,))
        # Vault rebuilds restore Beijing timestamps, whereas new notes use UTC.
        # Compare instants (including microseconds), not the ISO text.
        return sorted(
            (self._topic_artifact_from_row(row) for row in rows),
            key=lambda note: note.created_at, reverse=True,
        )


    def entries_with_expired_media(self, now: datetime | None = None) -> list[EntryRecord]:
        timestamp = (now or utc_now()).isoformat()
        with self.connect() as conn:
            rows = conn.execute(
                """SELECT * FROM entries WHERE favorite=0
                   AND retention='temporary' AND media_status='present'
                   AND media_expires_at IS NOT NULL AND media_expires_at <= ?""",
                (timestamp,),
            ).fetchall()
        return [self._entry_from_row(row) for row in rows]

    def mark_media_removed(self, entry_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE entries SET media_status='removed', updated_at=? WHERE id=?",
                (iso_now(), entry_id),
            )

    @staticmethod
    def _claim_due(item: dict[str, Any], now: datetime) -> bool:
        return not item.get("stale") and any(
            (value := parse_datetime(item.get(field))) is not None and value <= now
            for field in ("valid_until", "review_after")
        )

    def entries_due_for_review(self, now: datetime) -> list[str]:
        """Find candidates without opening a write transaction for every entry."""
        ids = []
        with self.connect() as conn:
            for row in conn.execute("SELECT id, data_json FROM entries"):
                analysis = json.loads(row["data_json"]).get("analysis", {})
                if any(
                    self._claim_due(item, now)
                    for key in ("claims", "knowledge_atoms") for item in analysis.get(key, [])
                ):
                    ids.append(row["id"])
        return ids

    def mark_stale_claims(
        self,
        now: datetime | None = None,
        *,
        entry_id: str | None = None,
        publish_entry: Callable[[EntryRecord, dict[str, Any]], None] | None = None,
        publication_id: str | None = None,
    ) -> tuple[int, list[str]]:
        current = now or utc_now()
        changed = 0
        entry_ids: list[str] = []
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            query = "SELECT id, data_json FROM entries"
            rows = (
                conn.execute(query) if entry_id is None
                else conn.execute(query + " WHERE id=?", (entry_id,))
            ).fetchall()
            for row in rows:
                data = json.loads(row["data_json"])
                analysis = data.get("analysis", {})
                claims = analysis.get("claims", [])
                atoms = analysis.get("knowledge_atoms", [])
                changed_keys: set[str] = set()
                for item in [*claims, *atoms]:
                    if self._claim_due(item, current):
                        item["stale"] = True
                        changed_keys.add(str(item.get("id") or item.get("text") or id(item)))
                if changed_keys:
                    changed += len(changed_keys)
                    entry_ids.append(row["id"])
                    for claim in claims:
                        if claim.get("stale"):
                            conn.execute(
                                """UPDATE chunks SET stale=1
                                   WHERE entry_id=? AND kind='claim' AND text=?""",
                                (row["id"], claim.get("text", "")),
                            )
                    for atom in atoms:
                        if atom.get("stale"):
                            conn.execute(
                                "UPDATE chunks SET stale=1 WHERE id=?",
                                (f"{row['id']}:atom:{atom.get('id')}",),
                            )
                    conn.execute(
                        "UPDATE entries SET data_json=?, updated_at=? WHERE id=?",
                        (json.dumps(data, ensure_ascii=False), iso_now(), row["id"]),
                    )
                    if publish_entry is not None:
                        updated = conn.execute(
                            "SELECT * FROM entries WHERE id=?", (row["id"],)
                        ).fetchone()
                        publish_entry(self._entry_from_row(updated), data)
            if publication_id is not None and entry_ids:
                self._set_index_metadata_conn(conn, "entry_publication_id", publication_id)
        return changed, entry_ids

    def record_maintenance(self, kind: str, report: dict[str, Any]) -> str:
        run_id = uuid.uuid4().hex
        with self.connect() as conn:
            conn.execute(
                """INSERT INTO maintenance_runs(id, kind, report_json, created_at)
                   VALUES (?, ?, ?, ?)""",
                (run_id, kind, json.dumps(report, ensure_ascii=False), iso_now()),
            )
        return run_id

    def last_maintenance_at(self, kind: str) -> datetime | None:
        with self.connect() as conn:
            row = conn.execute(
                """SELECT created_at FROM maintenance_runs
                   WHERE kind=? ORDER BY created_at DESC LIMIT 1""",
                (kind,),
            ).fetchone()
        return parse_datetime(row["created_at"]) if row else None

    @staticmethod
    def _job_from_row(row: sqlite3.Row) -> JobRecord:
        return JobRecord(
            id=row["id"],
            kind=row["kind"],
            status=JobStatus(row["status"]),
            progress=row["progress"],
            request=CaptureRequest.model_validate_json(row["request_json"]),
            artifacts=json.loads(row["artifacts_json"]),
            result=json.loads(row["result_json"]),
            error_code=row["error_code"],
            error_message=row["error_message"],
            created_at=parse_datetime(row["created_at"]),
            updated_at=parse_datetime(row["updated_at"]),
        )

    @staticmethod
    def _entry_from_row(row: sqlite3.Row) -> EntryRecord:
        return EntryRecord(
            id=row["id"],
            video_id=row["video_id"],
            title=row["title"],
            original_url=row["original_url"],
            canonical_url=row["canonical_url"],
            raw_path=row["raw_path"],
            source_path=row["source_path"],
            status=row["status"],
            media_status=row["media_status"],
            retention=RetentionPolicy(row["retention"]),
            favorite=bool(row["favorite"]),
            media_expires_at=parse_datetime(row["media_expires_at"]),
            summary=row["summary"],
            inspirations=[
                InspirationInput.model_validate(item) for item in json.loads(row["purposes_json"])
            ],
            tags=json.loads(row["tags_json"]),
            created_at=parse_datetime(row["created_at"]),
            updated_at=parse_datetime(row["updated_at"]),
        )

    @staticmethod
    def _creator_from_row(row: sqlite3.Row) -> CreatorRecord:
        return CreatorRecord(
            id=row["id"],
            sec_uid=row["sec_uid"],
            canonical_url=row["canonical_url"],
            original_url=row["original_url"],
            nickname=row["nickname"],
            folder_path=row["folder_path"],
            uid=row["uid"],
            unique_id=row["unique_id"],
            signature=row["signature"],
            avatar_path=row["avatar_path"],
            inspirations=[
                InspirationInput.model_validate(item)
                for item in json.loads(row["inspirations_json"])
            ],
            reported_work_count=row["reported_work_count"],
            last_synced_at=parse_datetime(row["last_synced_at"]),
            created_at=parse_datetime(row["created_at"]),
            updated_at=parse_datetime(row["updated_at"]),
        )

    @staticmethod
    def _creator_work_from_row(row: sqlite3.Row) -> CreatorWorkRecord:
        return CreatorWorkRecord(
            creator_id=row["creator_id"],
            work_id=row["work_id"],
            source_kind=SourceKind(row["source_kind"]),
            canonical_url=row["canonical_url"],
            original_url=row["original_url"],
            title=row["title"],
            published_at=parse_datetime(row["published_at"]),
            duration_seconds=row["duration_seconds"],
            thumbnail_path=row["thumbnail_path"],
            is_pinned=bool(row["is_pinned"]),
            decision=CreatorWorkDecision(row["decision"]),
            availability=CreatorWorkAvailability(row["availability"]),
            missing_sync_count=int(row["missing_sync_count"] or 0),
            entry_id=row["entry_id"],
            last_job_id=row["last_job_id"],
            first_seen_at=parse_datetime(row["first_seen_at"]),
            last_seen_at=parse_datetime(row["last_seen_at"]),
        )

    @staticmethod
    def _topic_from_rows(row: sqlite3.Row, source_rows: Iterable[sqlite3.Row]) -> ResearchTopic:
        return ResearchTopic(
            id=row["id"],
            creation_digest=row["creation_digest"],
            title=row["title"],
            goal=row["goal"],
            instructions=row["instructions"],
            sources=[
                TopicSource(
                    entry_id=source["entry_id"],
                    position=source["position"],
                    enabled=bool(source["enabled"]),
                    source_revision=parse_datetime(source["source_revision"]),
                    title=source["title"],
                )
                for source in source_rows
            ],
            source_revision=row["source_revision"],
            created_at=parse_datetime(row["created_at"]),
            updated_at=parse_datetime(row["updated_at"]),
        )

    @staticmethod
    def _topic_artifact_from_row(row: sqlite3.Row) -> TopicArtifact:
        return TopicArtifact(
            id=row["id"],
            topic_id=row["topic_id"],
            kind=row["kind"],
            note_type=row["note_type"],
            open_questions=json.loads(row["open_questions_json"]),
            title=row["title"],
            content_markdown=row["content_markdown"],
            source_revision=row["source_revision"],
            source_revisions=[
                SourceRevision.model_validate(item)
                for item in json.loads(row["source_revisions_json"])
            ],
            status=row["status"],
            prompt_version=row["prompt_version"],
            user_authored=bool(row["user_authored"]),
            created_at=parse_datetime(row["created_at"]),
            updated_at=parse_datetime(row["updated_at"]),
        )
