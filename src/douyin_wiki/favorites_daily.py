"""Dated favorites. The default service has no qualified reader or proof."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from .daily_reports import _slot
from .errors import BrowserAuthRequiredError, JobCancelledError, JobStateError
from .favorites import FAVORITES_URL
from .favorites_access import DailyAccess, WrongAccount
from .favorites_daily_store import DailyWriter, progress_json, read_progress
from .favorites_store import FavoritesStore
from .favorites_time import Evidence, Progress, Reader, ReadError, instant, micros, scan_round
from .favorites_verification import InvalidEvidence
from .models import CaptureRequest, GatewayContext, JobStatus
from .time_utils import utc_now

DAY = timedelta(days=1)


def parse_day(day: str):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        raise ValueError("请使用 YYYY-MM-DD 格式")
    return date.fromisoformat(day)


def context(value):
    return GatewayContext.model_validate(value) if value else None


def route_key(route):
    return hashlib.sha256((route.model_dump_json() if route else "").encode()).hexdigest()


def stamp(value, zone):
    return instant(value, zone).isoformat() if value else None


class FavoritesDaily:
    def __init__(self, core, reader: Reader | None = None, *, clock=utc_now):
        self.core = core
        self.db = core.database
        self.access = DailyAccess(self, reader)
        self.clock = clock
        self.zone = core.config.timezone

    def now(self):
        return micros(self.clock())

    @property
    def reader(self):
        return self.access.reader

    def require_evidence(self, conn, revision=None, *, local_only=False, enroll=False):
        return self.access.check(conn, revision, local_only=local_only, enroll=enroll)

    def record_evidence(self, proof: Evidence):
        """Internal only. There is no user-facing force-enable / accept-partial API."""
        if self.access.injected is None:
            raise JobStateError("没有可验证的日期读取器")
        account, generation = self.reader.identity()
        accepted = bool(
            generation and proof.accepts(account, self.zone, self.reader.version, self.now())
        )
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT * FROM favorites_daily_evidence").fetchone()
            if accepted:
                self.access.check_replacement(old, proof)
            if not accepted:
                self.revoke(conn)
            elif not old or not old["valid"] or old["proof"] != proof.model_dump_json():
                conn.execute(
                    "INSERT OR REPLACE INTO favorites_daily_evidence VALUES(1,?,?,?,1,NULL)",
                    (account, uuid.uuid4().hex, proof.model_dump_json()),
                )
        if not accepted:
            raise JobStateError("收藏日期验证未通过")

    def revoke(self, conn, reason="收藏日期或可见性验证未通过，需复核"):
        conn.execute(
            "UPDATE favorites_daily_evidence SET valid=0, invalid_reason=? WHERE valid=1",
            (reason,),
        )
        conn.execute(
            "UPDATE favorites_daily_runs SET review_reason=? WHERE receipt IS NOT NULL "
            "AND review_reason IS NULL",
            (reason,),
        )
        conn.execute("UPDATE favorites_daily_schedule SET enabled=0")
        # No subsequent tick can resume a stale proof. End idle scans explicitly
        # so a frozen provisional result cannot keep advertising a future check.
        idle = conn.execute(
            "SELECT d.id FROM favorites_daily_runs d JOIN jobs_v17 j ON j.id=d.parent_id "
            "WHERE d.receipt IS NULL AND j.locked_at IS NULL "
            "AND j.status IN ('queued','monitoring')"
        ).fetchall()
        for row in idle:
            conn.execute(
                "UPDATE favorites_daily_runs SET next_us=NULL,version=version+1 WHERE id=?",
                (row[0],),
            )
            self.db.update_job(
                row[0],
                status=JobStatus.FAILED,
                error_code="favorites_blocked",
                error_message=reason,
                connection=conn,
            )

    @staticmethod
    def bounds(run):
        data = json.loads(run["progress"])
        return data["start"], data["end"], run["zone"], run["account"], data["due"]

    def _due(self, day, clock):
        return micros(_slot(day + DAY, clock, ZoneInfo(self.zone)))

    def _create(
        self, conn, day, *, proof, activation=None, start=0, due=None, request_id=None, route=None
    ):
        account, revision = proof
        end = self._due(day, "00:00")
        origin = "daily" if activation else "backfill"
        p = Progress(
            account=account.account,
            zone=self.zone,
            start=max(start, self._due(day - DAY, "00:00")),
            end=end,
            due=due or end,
        )
        request = CaptureRequest(
            share_text=FAVORITES_URL,
            gateway_context=route,
            options=self.core.resolve_capture_options(),
        )
        job_id = FavoritesStore.create_conn(
            conn,
            request,
            {
                "source": origin,
                "day": day.isoformat(),
                "include_images": False,
                "directory_only": False,
                "folder_ids": None,
            },
        )
        conn.execute(
            """INSERT INTO favorites_daily_runs
            (id,parent_id,account,day,zone,origin,activation,request_id,proof_revision,progress,
             request_key) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (
                job_id,
                job_id,
                p.account,
                day.isoformat(),
                self.zone,
                origin,
                activation,
                request_id,
                revision,
                progress_json(p),
                route_key(route),
            ),
        )
        return job_id

    def backfill(self, day: str, request_id: str, gateway_context=None):
        target = parse_day(day)
        if not request_id.strip() or target >= instant(self.now(), self.zone).date():
            raise ValueError("请提供请求编号和已结束的收藏日期")
        route = context(gateway_context)

        def submit():
            return self._backfill(day, target, request_id, route)

        if self.access.enabled:
            with self.db.connect() as conn:
                replay = conn.execute(
                    "SELECT 1 FROM favorites_daily_runs WHERE request_id=?", (request_id,)
                ).fetchone()
            if replay:
                return submit()
        return self.access.run(submit, enroll=True)

    def _backfill(self, day, target, request_id, route):
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM favorites_daily_runs WHERE request_id=?", (request_id,)
            ).fetchone()
            if row:
                if (
                    row["day"] != day
                    or row["zone"] != self.zone
                    or row["request_key"] != route_key(route)
                ):
                    raise JobStateError("补录请求编号与原参数不匹配")
                if not row["parent_id"]:
                    return {"status": "archived", "day": day}
                job_id = row["parent_id"]
                run = FavoritesStore._run(conn, job_id)
                if run["request"].gateway_context != route:
                    raise JobStateError("补录请求的会话不同")
                return {"job_id": job_id, "status": run["status"]}
            job_id = self._create(
                conn,
                target,
                proof=self.require_evidence(conn, enroll=True),
                request_id=request_id,
                route=route,
            )
        return {"job_id": job_id, "status": "queued"}

    def configure(self, enabled: bool, daily_time=None, gateway_context=None):
        if daily_time is not None and not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", daily_time):
            raise ValueError("检查时间应为 HH:MM")
        if not enabled:
            return self._configure(False, None, None)
        route = context(gateway_context)
        return self.access.run(lambda: self._configure(True, daily_time, route), enroll=True)

    def _configure(self, enabled, daily_time, route):
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT * FROM favorites_daily_schedule").fetchone()
            if not enabled:
                conn.execute("UPDATE favorites_daily_schedule SET enabled=0")
                pending = conn.execute(
                    "SELECT parent_id FROM favorites_daily_runs WHERE "
                    "origin='daily' AND receipt IS NULL AND parent_id IS NOT NULL"
                ).fetchall()
                for row in pending:
                    job = conn.execute("SELECT status FROM jobs_v17 WHERE id=?", row).fetchone()
                    if job and job[0] != "cancelled":
                        self.db.update_job(
                            row[0], status=JobStatus.CANCELLED, unlock=True, connection=conn
                        )
                conn.execute(
                    "UPDATE favorites_daily_runs SET next_us=NULL WHERE "
                    "origin='daily' AND receipt IS NULL"
                )
            else:
                proof = self.require_evidence(conn, enroll=True)
                active = old and old["enabled"]
                if active and (old["account"] != proof[0].account or old["timezone"] != self.zone):
                    raise JobStateError("订阅账号或时区已变化")
                now = self.now()
                clock = daily_time or (old["daily_time"] if old else "00:00")
                if active:
                    self._enqueue(conn, old, proof, now)
                    old = conn.execute("SELECT * FROM favorites_daily_schedule").fetchone()
                start = old["start"] if active else now
                day = parse_day(old["next_day"]) if active else instant(start, self.zone).date()
                activation = old["activation"] if active else uuid.uuid4().hex
                gateway = route.model_dump_json() if route else (old["gateway"] if active else None)
                conn.execute(
                    "INSERT OR REPLACE INTO favorites_daily_schedule VALUES(1,?,1,?,?,?,?,?,?,?,0)",
                    (
                        proof[0].account,
                        activation,
                        self.zone,
                        clock,
                        start,
                        day.isoformat(),
                        self._due(day, clock),
                        gateway,
                    ),
                )
                self._enqueue(
                    conn,
                    conn.execute("SELECT * FROM favorites_daily_schedule").fetchone(),
                    proof,
                    now,
                )
        return self.get()

    def _enqueue(self, conn, plan, proof, now):
        if not plan or not plan["enabled"] or plan["auth_paused"] or now < plan["next_us"]:
            return
        if (plan["account"], plan["timezone"]) != (proof[0].account, self.zone):
            raise JobStateError("订阅账号或时区不一致")
        day = parse_day(plan["next_day"])
        due = plan["next_us"]
        route = GatewayContext.model_validate_json(plan["gateway"]) if plan["gateway"] else None
        while due <= now:
            self._create(
                conn,
                day,
                proof=proof,
                activation=plan["activation"],
                start=plan["start"],
                due=due,
                route=route,
            )
            day += DAY
            due = self._due(day, plan["daily_time"])
        conn.execute(
            "UPDATE favorites_daily_schedule SET next_day=?,next_us=?", (day.isoformat(), due)
        )

    def tick(self):
        if self.access.enabled:
            now = self.now()
            with self.db.connect() as conn:
                plan = conn.execute(
                    "SELECT next_us FROM favorites_daily_schedule WHERE enabled=1 AND auth_paused=0"
                ).fetchone()
                waiting = conn.execute(
                    """SELECT min(d.next_us) FROM favorites_daily_runs d JOIN jobs_v17 j
                    ON j.id=d.parent_id WHERE d.receipt IS NULL AND j.status='monitoring'
                    AND (d.origin='backfill' OR d.activation IN
                         (SELECT activation FROM favorites_daily_schedule
                          WHERE enabled=1 AND auth_paused=0))"""
                ).fetchone()[0]
            if plan is None and waiting is None:
                return
            if (not plan or plan[0] > now) and (waiting is None or waiting > now):
                self.access.recheck_invalid()
                return
            try:
                return self.access.run(self._tick)
            except (WrongAccount, InvalidEvidence):
                return
        self._tick()

    def _tick(self):
        if self.reader is None:
            return
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = self.now()
            try:
                proof = self.require_evidence(conn)
            except WrongAccount:
                conn.execute("UPDATE favorites_daily_schedule SET auth_paused=1 WHERE enabled=1")
                return
            except JobStateError as exc:
                if conn.execute("SELECT 1 FROM favorites_daily_evidence WHERE valid=1").fetchone():
                    self.revoke(conn, str(exc))
                return
            plan = conn.execute("SELECT * FROM favorites_daily_schedule").fetchone()
            self._enqueue(conn, plan, proof, now)
            waiting = conn.execute(
                """SELECT d.* FROM favorites_daily_runs d JOIN jobs_v17 j
                ON j.id=d.parent_id WHERE d.receipt IS NULL AND d.next_us<=?
                AND j.status='monitoring'""",
                (now,),
            ).fetchall()
            for run in waiting:
                if run["origin"] == "daily" and (
                    not plan
                    or not plan["enabled"]
                    or plan["auth_paused"]
                    or run["activation"] != plan["activation"]
                ):
                    continue
                self.db.update_job(run["id"], status=JobStatus.QUEUED, connection=conn)

    def retry(self, job):
        if job.status == JobStatus.CANCELLED or job.artifacts.get("cancel_requested"):
            raise JobCancelledError("任务已取消或已请求取消，不能重试")
        if job.status not in {JobStatus.FAILED, JobStatus.NEEDS_AUTH}:
            raise JobStateError("当前按日任务不能重试")
        return self.access.run(lambda: self._retry(job))

    def _retry(self, job):
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM favorites_daily_runs WHERE parent_id=?", (job.id,)
            ).fetchone()
            if not row or row["receipt"]:
                raise JobStateError("已派发的日期批次只能重试失败的子任务")
            if (
                row["origin"] == "daily"
                and not conn.execute(
                    "SELECT 1 FROM favorites_daily_schedule WHERE enabled=1 AND activation=?",
                    (row["activation"],),
                ).fetchone()
            ):
                raise JobStateError("原订阅已停用")
            proof, rev = self.require_evidence(conn)
            if proof.account != row["account"] or self.zone != row["zone"]:
                raise JobStateError("账号或时区变化")
            p = Progress.model_validate_json(row["progress"])
            status = JobStatus.QUEUED
            if job.status == JobStatus.NEEDS_AUTH:
                conn.execute(
                    "UPDATE favorites_daily_schedule SET auth_paused=0 WHERE account=?",
                    (proof.account,),
                )
                if (
                    p.attempt >= 3
                    or p.rounds >= 12
                    or p.requests >= 600
                    or (p.stage == 2 and self.now() >= p.deadline)
                ):
                    p.stop("授权恢复时检查已超限")
                    status = JobStatus.FAILED if p.state == "review" else JobStatus.MONITORING
                else:
                    p.reset_pair()
                    p.attempt += 1
                    p.state = "unread"
                    p.problem = ""
            else:
                p = Progress(
                    account=p.account,
                    zone=p.zone,
                    start=p.start,
                    end=p.end,
                    due=p.due,
                    provisional=p.provisional,
                )
                conn.execute("DELETE FROM favorites_daily_reads WHERE run_id=?", (row["id"],))
            conn.execute(
                "UPDATE favorites_daily_runs SET progress=?,proof_revision=?,"
                "version=version+1,next_us=? WHERE id=?",
                (progress_json(p), rev, p.resume or None, row["id"]),
            )
            return self.db.update_job(
                job.id,
                status=status,
                result={"inventory_state": p.state, "complete": False, "day": row["day"]},
                error_code="favorites_review" if p.problem else "",
                error_message=p.problem,
                expected_statuses={JobStatus.FAILED, JobStatus.NEEDS_AUTH},
                expected_updated_at=job.updated_at,
                connection=conn,
            )

    async def process(self, job):
        try:
            return await self._process(job)
        except InvalidEvidence:
            self.access.recheck_invalid()
            raise

    async def _process(self, job):
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.db.assert_job_claim(conn, job.id, required=True)
            run = conn.execute(
                "SELECT * FROM favorites_daily_runs WHERE parent_id=?", (job.id,)
            ).fetchone()
            if not run or run["receipt"]:
                raise JobStateError("日期批次缺失或已经派发")
            evidence, _ = self.require_evidence(conn, run["proof_revision"], local_only=True)
            p = read_progress(conn, run)
            self.db.update_job(job.id, status=JobStatus.INVENTORYING, connection=conn)
        writer = DailyWriter(self, run)
        if self.access.enabled:
            await self._read_qualified(p, evidence, writer)
        else:
            await scan_round(p, self.reader, evidence, self.now, writer.save)
        # The dispatch transaction has already released the worker lease.
        return self.db.get_job(job.id)

    async def _read_qualified(self, p, evidence, writer):
        started = time.monotonic()
        due = p.begin(self.now())
        try:
            # Commit the round before opening a page, including failed opens.
            writer.save(p, local_only=True)
            if not due:
                return
            async with asyncio.timeout(120) as opening:
                async with self.access.session(revision=writer.run["proof_revision"]) as reader:
                    # The scanner includes setup time in its own deadline. A
                    # slow shutdown must not cancel an already committed receipt.
                    opening.reschedule(None)
                    await scan_round(p, reader, evidence, self.now, writer.save, started=started)
        except (BrowserAuthRequiredError, WrongAccount):
            if writer.released:
                return
            p.reset_pair()
            p.state, p.problem, p.resume = "auth", "需要恢复原收藏账号授权", 0
            writer.save(p)
        except (ReadError, TimeoutError):
            if writer.released:
                return
            p.fail("读取失败或已超时", self.now())
            writer.save(p, local_only=True)

    def get(self, day: str | None = None):
        if day:
            parse_day(day)
        with self.db.connect() as conn:
            conn.execute("BEGIN")
            plan = conn.execute("SELECT * FROM favorites_daily_schedule").fetchone()
            evidence = conn.execute("SELECT * FROM favorites_daily_evidence").fetchone()
            try:
                self.require_evidence(conn, local_only=True)
                verified = True
            except (JobStateError, ValueError):
                verified = False
            paused = bool(plan and plan["enabled"] and plan["auth_paused"])
            enabled = bool(plan and plan["enabled"] and verified and not paused)
            account = plan["account"] if plan else evidence["account"] if evidence else None
            zone = plan["timezone"] if plan else self.zone
            recent = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT day FROM favorites_daily_runs "
                    "WHERE account=? ORDER BY day DESC LIMIT 30",
                    (account,),
                )
            ]
            target = day or (recent[0] if recent else None)
            data = {
                "day": target,
                "timezone": zone,
                "enabled": enabled,
                "auth_paused": paused,
                "recent_days": recent,
                "daily_time": plan["daily_time"] if plan else None,
                "enabled_at": stamp(plan["start"], zone) if plan else None,
                "next_run_at": stamp(plan["next_us"], zone) if enabled else None,
                "time_verified": verified,
                "ai_autonomous": False,
            }
            from .favorites_daily_store import inventory

            return {**data, **inventory(conn, self.core, account, target, zone)}
