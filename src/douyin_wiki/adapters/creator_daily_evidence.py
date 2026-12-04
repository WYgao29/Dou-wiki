"""Keep verified page observations across retries of the same creator inventory."""

import hashlib
import re
import sqlite3
import uuid
from contextlib import closing, contextmanager, suppress
from datetime import datetime
from pathlib import Path

from ..models import CreatorInventoryWork


class DailyPageEvidence:
    def __init__(self, folder: Path, profile_url: str, since: datetime):
        key = hashlib.sha256(f"{profile_url}\n{since.isoformat()}".encode()).hexdigest()
        self.path = folder / f"daily-works-{key}.sqlite3"
        self.attempt = uuid.uuid4().hex
        self.since = since

    def exists(self) -> bool:
        try:
            self.path.stat()
        except FileNotFoundError:
            return False
        return True

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS works(
                attempt TEXT, sec_uid TEXT, required_uid TEXT, work_id TEXT, work TEXT)""")
            yield conn

    def record(self, sec_uid: str, observed: list[tuple[CreatorInventoryWork, str]],
               *, replace_attempt: bool, conflicts: set[str]) -> None:
        # An identity change can invalidate a numeric-only attribution. Replace that
        # attempt's observations together so a restart cannot see half of the revision.
        rows = [
            (self.attempt, sec_uid, required_uid, work.work_id,
             work.model_dump_json(exclude={"thumbnail_url", "thumbnail_path"}))
            for work, required_uid in observed
            if (work.work_id not in conflicts and work.published_at
                and work.published_at >= self.since)
        ]
        if not rows and not ((replace_attempt or conflicts) and self.exists()):
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            if replace_attempt:
                conn.execute("DELETE FROM works WHERE attempt=?", (self.attempt,))
            if conflicts:
                conn.executemany("DELETE FROM works WHERE sec_uid=? AND work_id=?",
                                 [(sec_uid, work_id) for work_id in conflicts])
            conn.executemany("INSERT INTO works VALUES (?,?,?,?,?)", rows)

    def previous_owner(self) -> str | None:
        if not self.exists():
            return None
        with self._connect() as conn:
            owners = {owner for (owner,) in conn.execute(
                "SELECT DISTINCT sec_uid FROM works WHERE attempt!=?", (self.attempt,),
            ) if not owner.isdigit()}
        return next(iter(owners)) if len(owners) == 1 else None

    def previous(self, sec_uid: str, uid: str | None, *, conflicting_uid: bool):
        if self.exists():
            with self._connect() as conn:
                for (work,) in conn.execute(
                    """SELECT work FROM works WHERE attempt!=? AND sec_uid=?
                       AND (required_uid='' OR (?=0 AND (? IS NULL OR required_uid=?)))
                       ORDER BY rowid""", (self.attempt, sec_uid, conflicting_uid, uid, uid),
                ):
                    yield CreatorInventoryWork.model_validate_json(work)

    @staticmethod
    def discard_committed(folder: Path) -> None:
        # The worker gives each source job its own folder. Its inventory is now
        # committed in creator_run_items, including works found on earlier pages.
        for path in folder.glob("daily-works-*.sqlite3"):
            if re.fullmatch(r"daily-works-[0-9a-f]{64}\.sqlite3", path.name):
                with suppress(OSError):
                    path.unlink()
