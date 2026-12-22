"""Checkpoint and dispatch transaction for dated favorites. No browser access."""

from __future__ import annotations

import json
from contextlib import nullcontext

from .errors import JobCancelledError, JobLeaseLostError, JobStateError
from .favorites_access import WrongAccount
from .favorites_store import FavoritesStore
from .favorites_time import HOUR, Progress, Row
from .models import JobStatus


def progress_json(p: Progress):
    data = p.model_dump(exclude={"first": {"rows"}, "current": {"rows"}})
    data["sizes"] = [len(p.first.rows) if p.first else 0, len(p.current.rows)]
    return json.dumps(data)


def read_progress(conn, run):
    data = json.loads(run["progress"])
    sizes = data.pop("sizes")
    p = Progress.model_validate(data)
    # A failed early check may have discarded a half-read pair. Its rows are
    # diagnostic only. The next scheduled stage always starts with a new pair.
    if p.state == "waiting" and p.stage < 2:
        return p
    for index, scan in enumerate([p.first, p.current]):
        if scan is None:
            continue
        number = 1 if p.first is not None and index else 0
        rows = conn.execute(
            "SELECT position,data FROM favorites_daily_reads WHERE run_id=?"
            " AND stage=? AND attempt=? AND pass=? ORDER BY position",
            (run["id"], p.stage, p.attempt, number),
        )
        expected = scan.head
        for pos, raw in rows:
            record = Row.model_validate_json(raw)
            if expected != record.timestamp or pos != len(scan.rows):
                raise JobStateError("按日清点断点不连续")
            expected = record.following
            scan.rows.append(record)
        if len(scan.rows) != sizes[index] or expected != scan.cursor:
            raise JobStateError("按日清点断点缺失")
    return p


def append_tail(conn, run_id, p):
    for index, scan in enumerate([p.first, p.current]):
        if not scan or not scan.rows:
            continue
        number = 1 if p.first is not None and index else 0
        conn.execute(
            "INSERT OR IGNORE INTO favorites_daily_reads VALUES(?,?,?,?,?,?)",
            (
                run_id,
                p.stage,
                p.attempt,
                number,
                len(scan.rows) - 1,
                scan.rows[-1].model_dump_json(),
            ),
        )


def archive(conn, job_id, *, cache=False):
    row = conn.execute(
        "SELECT d.receipt,d.review_reason,j.status FROM favorites_daily_runs d "
        "JOIN jobs_v17 j ON j.id=d.parent_id WHERE d.parent_id=?",
        (job_id,),
    ).fetchone()
    if not row:
        return
    if (
        cache
        or not row["receipt"]
        or row["review_reason"]
        or row["status"] not in ("completed", "completed_with_warnings")
    ):
        raise JobStateError("按日清点尚未结束或属于保留记录")
    conn.execute(
        "UPDATE favorites_daily_runs SET archived=1,parent_id=NULL WHERE parent_id=?", (job_id,)
    )


class DailyWriter:
    def __init__(self, service, run):
        self.service = service
        self.core = service.core
        self.run = run
        self.job_id = run["parent_id"]
        self.version = run["version"]
        self.released = False

    def _check(self, conn, p, *, local_only=False):
        db = self.core.database
        db.assert_job_claim(conn, self.job_id, required=True)
        live = conn.execute(
            "SELECT * FROM favorites_daily_runs WHERE id=?", (self.run["id"],)
        ).fetchone()
        if (
            not live
            or any(
                live[key] != self.run[key]
                for key in (
                    "parent_id",
                    "account",
                    "day",
                    "zone",
                    "origin",
                    "activation",
                    "request_id",
                    "request_key",
                    "proof_revision",
                )
            )
            or self.service.bounds(live) != self.service.bounds(self.run)
        ):
            raise JobStateError("日期批次或请求参数已变化")
        job = conn.execute(
            "SELECT status,artifacts_json,lock_owner,lease_expires_at FROM jobs_v17 WHERE id=?",
            (self.job_id,),
        ).fetchone()
        if (
            not job
            or job["status"] == "cancelled"
            or json.loads(job["artifacts_json"]).get("cancel_requested")
        ):
            raise JobCancelledError("清点已取消")
        if not job["lock_owner"] or job["status"] != "inventorying":
            raise JobLeaseLostError("按日清点失去处理权")
        if self.run["origin"] == "daily":
            plan = conn.execute(
                "SELECT auth_paused FROM favorites_daily_schedule WHERE enabled=1 "
                "AND activation=? AND account=?",
                (self.run["activation"], p.account),
            ).fetchone()
            if not plan:
                raise JobStateError("订阅已停用")
            if plan[0] and p.state != "auth":
                raise WrongAccount("请恢复原收藏账号授权")
        if (p.start, p.end, p.zone, p.account, p.due) != self.service.bounds(self.run):
            raise JobStateError("清点时段不匹配")
        if p.state not in ("auth", "blocked"):
            local_only = local_only or p.state in {"retry", "waiting", "review"}
            self.service.require_evidence(conn, self.run["proof_revision"], local_only=local_only)
            if (
                not local_only
                and p.generation
                and self.service.reader.identity() != (p.account, p.generation)
            ):
                raise JobStateError("账号或授权状态已更改")

    def save(self, p: Progress, *, local_only=False):
        final = p.state == "complete"
        with (
            self.core.vault.entry_operations_locked() if final else nullcontext(),
            self.core.database.connect() as conn,
        ):
            conn.execute("BEGIN IMMEDIATE")
            self._check(conn, p, local_only=local_only and not final)
            count = conn.execute(
                "UPDATE favorites_daily_runs SET progress=?,version=version+1,"
                "next_us=? WHERE id=? AND parent_id=? AND version=? AND receipt IS NULL",
                (progress_json(p), p.resume or None, self.run["id"], self.job_id, self.version),
            )
            if count.rowcount != 1:
                raise JobLeaseLostError("按日清点进度已变化")
            append_tail(conn, self.run["id"], p)
            if final:
                summary = self._dispatch(conn, p)
            elif p.state == "blocked":
                self.service.revoke(conn, p.problem)
            if p.state != "reading":
                status = {
                    "auth": JobStatus.NEEDS_AUTH,
                    "blocked": JobStatus.FAILED,
                    "review": JobStatus.FAILED,
                }.get(p.state, JobStatus.MONITORING)
                result = {
                    "inventory_state": p.state,
                    "complete": final,
                    "provisional": len(p.provisional),
                    "day": self.run["day"],
                }
                if p.state == "auth":
                    result["auth_scope"] = "favorites"
                    conn.execute(
                        "UPDATE favorites_daily_schedule SET auth_paused=1 WHERE account=?",
                        (p.account,),
                    )
                if final:
                    result.update(summary)
                    if not result["child_job_ids"]:
                        status = (
                            JobStatus.COMPLETED_WITH_WARNINGS
                            if result["warnings"]
                            else JobStatus.COMPLETED
                        )
                self.core.database.update_job(
                    self.job_id,
                    status=status,
                    progress=1
                    if status in (JobStatus.COMPLETED, JobStatus.COMPLETED_WITH_WARNINGS)
                    else 0,
                    result=result,
                    error_code="favorites_" + p.state if p.problem else "",
                    error_message=p.problem,
                    unlock=True,
                    connection=conn,
                )
        self.version += 1
        self.released = p.state != "reading"

    def _dispatch(self, conn, p):
        if (
            p.stage != 2
            or not p.as_of
            or not p.due + 2 * HOUR <= p.as_of <= self.service.now() < p.deadline
        ):
            raise JobStateError("最终检查时间无效")
        records = p.verified()
        day = self.run["day"]
        videos = [r for r in records if r.work.source_kind == "video" and r.work.available]
        for i, row in enumerate(videos):
            work = row.work.model_dump()
            work["collected_at_us"] = row.timestamp
            conn.execute(
                "INSERT INTO favorites_items_v17(parent_id,work_id,position,data_json,"
                "selected,selection_explicit) VALUES(?,?,?,?,1,0)",
                (self.job_id, row.work.work_id, i, json.dumps(work)),
            )
        batch = FavoritesStore._run(conn, self.job_id)
        blocked = FavoritesStore.dispatch_conn(
            conn, self.job_id, batch, self.core.favorites._entry_intact, daily=True
        )
        snapshot = {
            "complete": True,
            "account_id": p.account,
            "as_of": p.as_of,
            "warnings": [f"{len(blocked)} 条作品存在选项冲突或仍在废纸篓"] if blocked else [],
            "skipped": len(records) - len(videos),
            "blocked": blocked,
        }
        conn.execute(
            "UPDATE favorites_runs_v17 SET snapshot_json=? WHERE parent_id=?",
            (json.dumps(snapshot), self.job_id),
        )
        for row in videos:
            work_id = row.work.work_id
            child, entry = conn.execute(
                "SELECT child_id,entry_id FROM favorites_items_v17 WHERE parent_id=? AND work_id=?",
                (self.job_id, work_id),
            ).fetchone()
            payload = {
                **row.work.model_dump(),
                "published": row.published,
                "job_id": child,
                "reason": blocked.get(work_id),
            }
            conn.execute(
                """INSERT INTO favorites_daily_items VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(account,work_id,collected_us) DO UPDATE SET
                first_seen=MIN(first_seen,excluded.first_seen),data=excluded.data,
                entry_id=excluded.entry_id""",
                (
                    p.account,
                    work_id,
                    row.timestamp,
                    day,
                    json.dumps(payload),
                    row.first_seen,
                    self.run["id"],
                    entry,
                ),
            )
        conn.execute(
            "UPDATE favorites_daily_runs SET receipt=? WHERE id=? AND receipt IS NULL",
            (
                json.dumps(
                    {"as_of": p.as_of, "count": len(videos), "skipped": snapshot["skipped"]}
                ),
                self.run["id"],
            ),
        )
        # A fresh, complete check can clear a warning only for a range it covers.
        conn.execute(
            "UPDATE favorites_daily_runs SET review_reason=NULL WHERE account=? AND day=? "
            "AND zone=? AND review_reason IS NOT NULL AND json_extract(progress,'$.start')>=? "
            "AND json_extract(progress,'$.end')<=?",
            (p.account, day, p.zone, p.start, p.end),
        )
        self._check(conn, p)
        if self.service.now() >= p.deadline:
            raise JobStateError("最终清点已过截止时间")
        return {
            "child_job_ids": [
                r[0]
                for r in conn.execute(
                    "SELECT child_id FROM favorites_items_v17 "
                    "WHERE parent_id=? AND child_id IS NOT NULL",
                    (self.job_id,),
                )
            ],
            "warnings": snapshot["warnings"],
            "summary": {"discovered": len(videos), "skipped": snapshot["skipped"]},
        }


def inventory(conn, core, account, day, zone):
    """Read-only projection. Never poll the browser or refresh a batch on GET."""
    from collections import Counter

    from .favorites_time import instant

    def iso(t):
        return instant(t, zone).isoformat() if t else None

    windows = []
    jobs = []
    pending = set()
    warnings = []
    for r in conn.execute(
        """SELECT d.*,j.status,j.error_message FROM favorites_daily_runs d
            LEFT JOIN jobs_v17 j ON j.id=d.parent_id WHERE d.account=? AND d.day=?
            ORDER BY d.rowid""",
        (account, day),
    ):
        if r["parent_id"]:
            jobs.append(r["parent_id"])
        p = Progress.model_validate_json(r["progress"])
        state = p.state
        if r["review_reason"]:
            state = "review"
            warnings.append(r["review_reason"])
        if not r["receipt"] and r["status"] == "needs_auth":
            state = "auth"
        if not r["receipt"] and r["status"] in {"cancelled", "failed"}:
            state = "cancelled" if r["status"] == "cancelled" else "review"
        if problem := r["error_message"] or p.problem:
            warnings.append(problem)
        windows.append(
            {
                "start": iso(p.start),
                "end": iso(p.end),
                "inventory_state": state,
                "as_of": iso(p.as_of),
                "stage": p.stage,
                "origin": r["origin"],
                "skipped": json.loads(r["receipt"]).get("skipped", 0) if r["receipt"] else 0,
                "provisional": len(p.provisional) if not r["receipt"] else 0,
                "remaining_rounds": max(0, 12 - p.rounds),
                "job_id": r["parent_id"],
                "next_check_at": iso(p.resume)
                if state in {"waiting", "continue", "provisional"}
                else None,
                "next_retry_at": iso(p.resume) if state == "retry" else None,
            }
        )
    items = {}
    for r in conn.execute(
        """SELECT * FROM favorites_daily_items WHERE account=? AND day=?
                            ORDER BY collected_us DESC""",
        (account, day),
    ):
        work_id = r["work_id"]
        if work_id in items:
            items[work_id]["times"].append(iso(r["collected_us"]))
            continue
        data = json.loads(r["data"])
        entry = conn.execute("SELECT * FROM entries WHERE video_id=?", (work_id,)).fetchone()
        entry_id = entry["id"] if entry and core.favorites._entry_intact(entry) else None
        child_id = data["job_id"]
        status = data["reason"] or "pending"
        if entry_id:
            status = "completed" if child_id else "existing"
        elif child_id:
            child = conn.execute(
                "SELECT status,result_json FROM jobs_v17 WHERE id=?", (child_id,)
            ).fetchone()
            if child and (owner := json.loads(child["result_json"]).get("shared_capture_job_id")):
                child_id = owner
                child = conn.execute("SELECT status FROM jobs_v17 WHERE id=?", (owner,)).fetchone()
            status = child["status"] if child else "missing"
            if status in ("completed", "completed_with_warnings"):
                status = "missing"
            if status == "awaiting_agent_analysis":
                pending.add(child_id)
        items[work_id] = {
            "work_id": work_id,
            "title": data["title"],
            "author": data["author"],
            "original_url": data["canonical_url"],
            "collected_at": iso(r["collected_us"]),
            "times": [iso(r["collected_us"])],
            "time_source": "listcollection_cursor",
            "first_seen_at": iso(r["first_seen"]),
            "published_at": iso(data["published"] * 1000000),
            "entry_id": entry_id,
            "job_id": child_id,
            "status": status,
        }
    counts = Counter(row["status"] for row in items.values())
    return {
        "windows": windows,
        "job_ids": jobs,
        "items": list(items.values()),
        "summary": {
            "total": len(items),
            "in_library": sum(bool(i["entry_id"]) for i in items.values()),
            "by_status": dict(counts),
        },
        "inventory_complete": bool(windows)
        and all(w["inventory_state"] == "complete" for w in windows),
        "warnings": list(dict.fromkeys(warnings)),
        "awaiting_analysis_job_ids": sorted(pending),
    }
