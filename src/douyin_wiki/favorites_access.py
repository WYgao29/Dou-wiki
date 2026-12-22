"""Borrow the browser only for an explicitly requested, qualified operation."""

from __future__ import annotations

import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import ContextVar

from .adapters.favorites_time_browser import TimeBrowserReader, open_time_reader
from .errors import BrowserAuthRequiredError, JobStateError
from .favorites_time import Evidence, Reader, ReadError
from .favorites_verification import InvalidEvidence, account_binding, verified_evidence
from .models import JobStatus

LOGIN_KEY = "favorites_login_generation"


def _run(coro):
    # Synchronous MCP and Web entry points can be invoked inside an event loop.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class WrongAccount(JobStateError):
    pass


class DailyAccess:
    def __init__(self, service, injected: Reader | None):
        if injected is not None and (
            isinstance(injected, TimeBrowserReader) or injected.version == TimeBrowserReader.version
        ):
            raise JobStateError("网页读取器必须经过本机核验")
        self.service = service
        self.db = service.db
        self.config = service.core.config
        self.injected = injected
        self._active = ContextVar("daily_favorites_session", default=None)

    @property
    def enabled(self):
        return self.injected is None and self.config.favorites_daily.allow_browser

    @property
    def reader(self):
        active = self._active.get()
        return active[0] if active else self.injected

    @staticmethod
    def generation(conn):
        value = conn.execute(
            "SELECT value FROM index_metadata WHERE key=?", (LOGIN_KEY,)
        ).fetchone()
        return value[0] if value else "initial"

    def login_changed(self):
        if self.enabled:
            self.db.set_index_metadata(LOGIN_KEY, uuid.uuid4().hex)

    @staticmethod
    def check_replacement(row, proof):
        if row and row["account"] != proof.account:
            raise WrongAccount("不能切换绑定账号")
        if row and not row["valid"]:
            previous = Evidence.model_validate_json(row["proof"])
            old_ids = {obs.work_id for obs in previous.samples}
            if old_ids.intersection(obs.work_id for obs in proof.samples) or (
                min(obs.clicked_us for obs in proof.samples)
                <= max(obs.clicked_us for obs in previous.samples)
            ):
                raise JobStateError("已撤销的证据不能重复使用，请重新核验")

    def check(self, conn, revision=None, *, local_only=False, enroll=False):
        """No network under a state transaction. Enrollment is atomic with the request."""
        row = conn.execute("SELECT * FROM favorites_daily_evidence").fetchone()
        if revision and (not row or revision != row["revision"]):
            raise JobStateError("收藏日期验证版本已变化")
        registered = row is not None and row["valid"]
        if not (registered or (enroll and self.enabled)):
            raise JobStateError("收藏日期未验证，按日派发已关闭")
        now = self.service.now()
        if self.enabled:
            proof = verified_evidence(self.config, now)
            active = self._active.get()
            if active and active[1] != proof.observation_set:
                raise InvalidEvidence("读取期间核验报告已变更")
            if registered and (
                proof.model_dump_json() != row["proof"] or row["account"] != proof.account
            ):
                raise InvalidEvidence("当前核验材料与已登记的证据不一致")
            self.check_replacement(row, proof)
        elif self.injected is not None:
            proof = Evidence.model_validate_json(row["proof"])
            if not proof.accepts(row["account"], self.service.zone, self.injected.version, now):
                raise InvalidEvidence("收藏日期验证已失效")
        else:
            raise JobStateError("收藏日期未验证，按日派发已关闭")
        if local_only:
            return proof, row["revision"] if registered else None
        reader = self.reader
        if reader is None or reader.version != proof.reader_version:
            raise JobStateError("尚未确认本次读取器")
        account, generation = reader.identity()
        if not generation or account != proof.account:
            raise WrongAccount("需要恢复原收藏账号授权")
        if self.enabled and generation != self.generation(conn):
            raise WrongAccount("专用浏览器授权已变化")
        if not registered:
            revision = uuid.uuid4().hex
            conn.execute(
                "INSERT OR REPLACE INTO favorites_daily_evidence VALUES(1,?,?,?,1,NULL)",
                (proof.account, revision, proof.model_dump_json()),
            )
            return proof, revision
        return proof, row["revision"]

    @asynccontextmanager
    async def session(self, *, enroll=False, revision=None):
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            proof, _ = self.check(conn, revision, local_only=True, enroll=enroll)
            generation = self.generation(conn)
        async with open_time_reader(self.config, generation) as reader:
            account, current = reader.identity()
            reader.binding = account_binding(self.config, account)
            if (
                reader.binding != proof.account
                or current != generation
                or reader.version != TimeBrowserReader.version
            ):
                raise WrongAccount("需要恢复原收藏账号授权")
            token = self._active.set((reader, proof.observation_set))
            try:
                yield reader
            finally:
                self._active.reset(token)

    def run(self, callback, *, enroll=False):
        if not self.enabled:
            return callback()

        async def authenticated():
            async with self.session(enroll=enroll):
                return callback()

        try:
            return _run(authenticated())
        except InvalidEvidence:
            self.recheck_invalid()
            raise
        except (WrongAccount, BrowserAuthRequiredError, ReadError):
            self.pause_auth()
            raise WrongAccount("已暂停按日读取，请核对原账号和专用浏览器授权") from None

    def pause_auth(self):
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE favorites_daily_schedule SET auth_paused=1 WHERE enabled=1")
            # Independent backfills have no schedule row to keep them parked.
            due = conn.execute(
                "SELECT d.parent_id, d.day FROM favorites_daily_runs d JOIN jobs_v17 j "
                "ON j.id=d.parent_id WHERE d.origin='backfill' AND d.receipt IS NULL "
                "AND j.status='monitoring' AND j.locked_at IS NULL AND d.next_us<=?",
                (self.service.now(),),
            ).fetchall()
            for parent, day in due:
                conn.execute(
                    "UPDATE favorites_daily_runs SET next_us=NULL,version=version+1 "
                    "WHERE parent_id=?",
                    (parent,),
                )
                self.db.update_job(
                    parent,
                    status=JobStatus.NEEDS_AUTH,
                    error_code="favorites_auth",
                    error_message="需要恢复原收藏账号授权",
                    result={"day": day, "inventory_state": "auth", "auth_scope": "favorites"},
                    connection=conn,
                )

    def recheck_invalid(self):
        with self.db.connect() as conn:
            try:
                self.check(conn, local_only=True)
                return
            except InvalidEvidence:
                pass
            except JobStateError:
                return
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM favorites_daily_evidence WHERE valid=1").fetchone():
                try:
                    self.check(conn, local_only=True)
                except InvalidEvidence as exc:
                    self.service.revoke(conn, str(exc))
