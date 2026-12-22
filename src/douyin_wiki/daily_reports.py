"""Persistent schedule and publication of one creator digest per local calendar date."""

from __future__ import annotations

import json
import re
from contextlib import nullcontext
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .adapters.share import assert_creator_share, extract_creator_sec_uid, is_douyin_short_link
from .daily_report_file import DailyReportPublication, DailyReportUnavailable
from .daily_report_render import render_daily_report
from .errors import InvalidShareTextError, JobStateError
from .models import CaptureRequest, GatewayContext, JobRecord, JobStatus
from .time_utils import iso_now, utc_now

_RETRY_DELAYS = (timedelta(minutes=15), timedelta(hours=1), timedelta(hours=4))
_PARTIAL_RETRY_STATUSES = {
    JobStatus.MONITORING, JobStatus.COMPLETED_WITH_WARNINGS, JobStatus.FAILED,
}


class _EditorSavedDuringPublication(Exception):
    """Retry the transaction before its ready event can be observed."""


def can_retry_partial_scan(job: JobRecord) -> bool:
    return (
        job.artifacts.get("creator_action") == "daily_report"
        and bool(job.artifacts.get("inventory_partial"))
        and job.status in _PARTIAL_RETRY_STATUSES
        and not job.artifacts.get("cancel_requested") and not job.artifacts.get("user_deleted")
    )


def is_automatic_scan_retry(job: JobRecord) -> bool:
    artifacts = job.artifacts
    return (
        artifacts.get("creator_action") == "daily_report"
        and bool(artifacts.get("daily_retry_count"))
        and ("daily_auto_retry" not in artifacts or isinstance(artifacts["daily_auto_retry"], dict))
    )


def next_scan_retry(attempt: int, now: datetime | None = None) -> str | None:
    if attempt >= len(_RETRY_DELAYS):
        return None
    return ((now or utc_now()) + _RETRY_DELAYS[attempt]).astimezone(UTC).isoformat()


def _slot(day: date, clock: str, zone: ZoneInfo) -> datetime:
    """UTC instant for a local clock. A spring-forward gap uses the next valid minute."""
    clock_time = time.fromisoformat(clock)
    naive = datetime.combine(day, clock_time)
    utc = naive.replace(tzinfo=zone).astimezone(UTC)
    back = utc.astimezone(zone)
    if (back.date(), back.hour, back.minute) == (naive.date(), naive.hour, naive.minute):
        return utc
    probe = naive.replace(second=0, microsecond=0)
    for _ in range(3 * 60):
        probe += timedelta(minutes=1)
        candidate_utc = probe.replace(tzinfo=zone).astimezone(UTC)
        landed = candidate_utc.astimezone(zone)
        if (landed.date(), landed.hour, landed.minute) == (probe.date(), probe.hour, probe.minute):
            return candidate_utc
    raise JobStateError(f"{day.isoformat()} {clock} 在时区 {zone.key} 中没有对应时刻。")


class CreatorDailyReports:
    def __init__(self, service):
        self.service = service
        self.db = service.database
        self.vault = service.vault
        self._last_checked_day = ""

    def _source_url(self, source: str) -> str:
        if source.strip().startswith("dyc-"):
            return self.db.get_creator(source.strip()).canonical_url
        url = assert_creator_share(source)
        parts = urlsplit(url)
        if sec_uid := extract_creator_sec_uid(parts.path):
            return f"https://www.douyin.com/user/{sec_uid}"
        if not is_douyin_short_link(url) or not parts.path.strip("/"):
            raise InvalidShareTextError("请提供博主主页或完整的抖音分享短链。")
        return parts._replace(query="", fragment="").geturl().rstrip("/") + "/"

    def configure(
        self, sources: list[str], daily_time: str | None = None,
        gateway_context: GatewayContext | None = None, *, now: datetime | None = None,
    ) -> dict:
        sources = list(dict.fromkeys(self._source_url(source) for source in sources))
        if daily_time is not None and not re.fullmatch(
            r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", daily_time
        ):
            raise JobStateError("日报时间请使用 24 小时制 HH:MM，例如 09:00。")
        now = (now or utc_now()).astimezone(UTC)
        zone = ZoneInfo(self.service.config.timezone)
        # A pause may revoke a claimed retry, but must not split the inventory and
        # child-publication steps of a scan already committing its results.
        pause_lock = self.vault.entry_operations_locked() if not sources else nullcontext()
        with pause_lock, self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT * FROM creator_daily_schedule").fetchone()
            clock = daily_time or (old["daily_time"] if old else "09:00")
            start = due = None
            if sources:
                if old and old["next_run_at"]:
                    # Dates already due retain the people and delivery time then in force.
                    self._enqueue_due(conn, old, now)
                    old = conn.execute("SELECT * FROM creator_daily_schedule").fetchone()
                    if (old["daily_time"], old["timezone"]) == (clock, zone.key):
                        start, due = old["window_start"], old["next_run_at"]
                if due is None:
                    today = now.astimezone(zone).date()
                    last = conn.execute(
                        "SELECT day,window_end FROM creator_daily_reports ORDER BY day DESC LIMIT 1"
                    ).fetchone()
                    clock_passed = _slot(today, clock, zone) < now
                    day = today + timedelta(days=1) if clock_passed else today
                    if last:
                        day = max(day, date.fromisoformat(last["day"]) + timedelta(days=1))
                    due = _slot(day, clock, zone).isoformat()
                    start = _slot(day - timedelta(days=1), clock, zone).isoformat()
                    if last:
                        # The next calendar day still starts at the previous cutoff, including
                        # after a pause that only moves the clock later. The same join applies
                        # when today is the day after the last report and the new clock has
                        # already passed, so the next run lands one day further out. Days
                        # skipped while paused are not backfilled.
                        last_day = date.fromisoformat(last["day"])
                        successor = last_day + timedelta(days=1) == day
                        past_clock_on_successor_day = (
                            clock_passed
                            and today == last_day + timedelta(days=1)
                            and day == today + timedelta(days=1)
                        )
                        continuous = bool(old and old["window_start"] == last["window_end"])
                        if continuous or (
                            (successor or past_clock_on_successor_day)
                            and last["window_end"] < due
                        ):
                            start = last["window_end"]
                        else:
                            start = max(start, last["window_end"])
            context = gateway_context.model_dump_json() if gateway_context else (
                old["gateway_context"] if old and old["next_run_at"] else None
            )
            conn.execute(
                "INSERT OR REPLACE INTO creator_daily_schedule VALUES (1,?,?,?,?,?,?)",
                (json.dumps(sources), clock, zone.key, context if sources else None, start, due),
            )
            if not sources:
                self._withdraw_auto_retries(conn)
            if bool(sources) != bool(old and old["next_run_at"]):
                conn.execute(
                    """UPDATE creator_daily_reports SET dirty=1 WHERE day IN (
                           SELECT s.day FROM creator_daily_sources s
                               JOIN jobs_v17 j ON j.id=s.job_id
                           WHERE json_extract(j.artifacts_json,'$.inventory_partial')=1
                       )"""
                )
            return self._settings(conn)

    @staticmethod
    def _withdraw_auto_retries(conn) -> None:
        # Revoking the lease also fences a scanner already waiting on a browser response.
        conn.execute(
            """UPDATE jobs_v17 SET
               status=coalesce(json_extract(artifacts_json,'$.daily_auto_retry.status'),
                               'completed_with_warnings'),
               progress=coalesce(json_extract(artifacts_json,'$.daily_auto_retry.progress'),1),
               error_code=json_extract(artifacts_json,'$.daily_auto_retry.error_code'),
               error_message=json_extract(artifacts_json,'$.daily_auto_retry.error_message'),
               locked_at=NULL,lock_owner=NULL,lease_expires_at=NULL,updated_at=?,
               artifacts_json=json_remove(json_set(artifacts_json,
                   '$.daily_evidence_epoch',coalesce(json_extract(artifacts_json,
                       '$.daily_evidence_epoch'),0)+1,
                   '$.daily_retry_count',json_extract(artifacts_json,'$.daily_retry_count')-1,
                   '$.daily_retry_at',coalesce(json_extract(artifacts_json,
                       '$.daily_auto_retry.retry_at'),updated_at)), '$.daily_auto_retry')
               WHERE kind='creator_import'
               AND json_extract(artifacts_json,'$.creator_action')='daily_report'
               AND json_extract(artifacts_json,'$.daily_retry_count')>0
               AND coalesce(json_type(artifacts_json,'$.daily_auto_retry'),'object')='object'
               AND status IN ('queued','resolving','inventorying')""", (iso_now(),),
        )

    def stop_if_paused(self) -> bool:
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                "SELECT 1 FROM creator_daily_schedule WHERE next_run_at IS NOT NULL"
            ).fetchone():
                return False
            self._withdraw_auto_retries(conn)
            return True

    def _settings(self, conn) -> dict:
        row = conn.execute("SELECT * FROM creator_daily_schedule").fetchone()
        return {
            "enabled": bool(row and row["next_run_at"]),
            "sources": json.loads(row["sources"]) if row else [],
            "daily_time": row["daily_time"] if row else "09:00",
            "timezone": row["timezone"] if row else self.service.config.timezone,
            "next_run_at": row["next_run_at"] if row else None,
        }

    def settings(self) -> dict:
        with self.db.connect() as conn:
            return self._settings(conn)

    def _enqueue_due(self, conn, schedule, now: datetime) -> None:
        zone = ZoneInfo(schedule["timezone"])
        due = datetime.fromisoformat(schedule["next_run_at"])
        start = schedule["window_start"]
        sources = json.loads(schedule["sources"])
        context = (
            GatewayContext.model_validate_json(schedule["gateway_context"])
            if schedule["gateway_context"] else None
        )
        options = self.service.resolve_capture_options()
        while due <= now:
            day = due.astimezone(zone).date()
            end = due.isoformat()
            conn.execute(
                "INSERT INTO creator_daily_reports(day,window_start,window_end,timezone) "
                "VALUES (?,?,?,?)", (day.isoformat(), start, end, zone.key),
            )
            if context:
                conn.execute(
                    "INSERT INTO creator_daily_deliveries(day,gateway_context) VALUES (?,?)",
                    (day.isoformat(), context.model_dump_json()),
                )
            for position, source in enumerate(sources):
                # A share short link can expire. Reuse its verified stable profile after discovery.
                known = conn.execute(
                    "SELECT canonical_url FROM creator_daily_scans "
                    "WHERE source=? AND canonical_url IS NOT NULL ORDER BY day DESC LIMIT 1",
                    (source,),
                ).fetchone()
                request = CaptureRequest(
                    share_text=known[0] if known else source, options=options,
                    gateway_context=context,
                )
                job_id = self.db._insert_job_conn(conn, request, kind="creator_import", artifacts={
                    "creator_action": "daily_report", "report_date": day.isoformat(),
                    "window_start": start, "window_end": end,
                })
                conn.execute(
                    "INSERT INTO creator_daily_sources VALUES (?,?,?,?)",
                    (day.isoformat(), position, source, job_id),
                )
            start = end
            due = _slot(day + timedelta(days=1), schedule["daily_time"], zone)
        conn.execute(
            "UPDATE creator_daily_schedule SET window_start=?,next_run_at=? WHERE id=1",
            (start, due.isoformat()),
        )

    def tick(self, now: datetime | None = None, *, blocking: bool = True) -> None:
        now = (now or utc_now()).astimezone(UTC)
        with self.db.connect() as conn:
            if conn.execute(
                "SELECT 1 FROM creator_daily_schedule WHERE next_run_at<=? UNION ALL "
                "SELECT 1 FROM creator_daily_pending_retries "
                "WHERE julianday(retry_at)<=julianday(?) LIMIT 1",
                (now.isoformat(), now.isoformat()),
            ).fetchone():
                conn.execute("BEGIN IMMEDIATE")
                schedule = conn.execute(
                    "SELECT * FROM creator_daily_schedule WHERE next_run_at<=?", (now.isoformat(),)
                ).fetchone()
                if schedule:
                    self._enqueue_due(conn, schedule, now)
                self._enqueue_retries(conn, now)
        try:
            self.publish_pending(blocking=blocking)
        finally:
            self._refresh_creator_views(blocking=blocking)

    def _refresh_creator_views(self, *, blocking: bool) -> None:
        profiles = "SELECT creator_id FROM creator_daily_profile_pending ORDER BY creator_id"
        index_due = """SELECT 1 FROM creator_daily_index_pending
            WHERE NOT EXISTS (SELECT 1 FROM creator_daily_profile_pending) AND NOT EXISTS (
                SELECT 1 FROM jobs_v17 j WHERE j.kind='creator_import'
                AND j.status IN ('queued','resolving','inventorying')
                AND json_extract(j.artifacts_json,'$.creator_action')='daily_report')"""
        with self.db.connect() as conn:
            if not (conn.execute(profiles).fetchone() or conn.execute(index_due).fetchone()):
                return
        with self.vault.entry_operations_locked(blocking=blocking) as acquired:
            if not acquired:
                return
            with self.vault.locked(blocking=blocking) as acquired:
                if not acquired:
                    return
                with self.db.connect() as conn:
                    pending = conn.execute(profiles).fetchall()
                failure = None
                for row in pending:
                    creator_id = row["creator_id"]
                    try:
                        with self.vault.reversible_writes():
                            self.service._write_creator_documents_locked(
                                creator_id, action="inventory-daily_report", rebuild_index=False,
                            )
                    except OSError as exc:
                        failure = exc
                        continue
                    with self.db.connect() as conn:
                        conn.execute(
                            "DELETE FROM creator_daily_profile_pending WHERE creator_id=?",
                            (creator_id,),
                        )
                if failure:
                    raise failure
                with self.db.connect() as conn:
                    if not conn.execute(index_due).fetchone():
                        return
                path = self.vault.rebuild_index(self.db.list_entries())
                self.service.commit_vault([path], "docs: 更新博主索引")
                with self.db.connect() as conn:
                    conn.execute("DELETE FROM creator_daily_index_pending")

    @staticmethod
    def _enqueue_retries(conn, now: datetime) -> None:
        # Eligibility (including subscription pause) and requeue share one write reservation.
        rows = conn.execute(
            """SELECT j.id,coalesce(json_extract(j.artifacts_json,'$.daily_retry_count'),0) AS n,
                      r.retry_at
               FROM creator_daily_pending_retries r JOIN jobs_v17 j ON j.id=r.job_id
               WHERE julianday(r.retry_at)<=julianday(?)""", (now.isoformat(),),
        ).fetchall()
        for row in rows:
            attempt = row["n"] + 1
            if attempt <= len(_RETRY_DELAYS):
                conn.execute(
                    """UPDATE jobs_v17 SET status='queued',progress=0,error_code='',
                        error_message='',
                              locked_at=NULL,lock_owner=NULL,lease_expires_at=NULL,updated_at=?,
                              artifacts_json=json_set(artifacts_json,'$.daily_auto_retry',
                                  json_object('status',status,'progress',progress,'retry_at',?,
                                              'error_code',error_code,'error_message',error_message),
                                                      '$.daily_retry_count',?,
                                                      '$.daily_retry_at',?)
                       WHERE id=?""",
                    (iso_now(), row["retry_at"], attempt, next_scan_retry(attempt, now), row["id"]),
                )

    def retry_partial(self, job: JobRecord) -> JobRecord:
        needs_auth = (
            job.status == JobStatus.NEEDS_AUTH
            and job.artifacts.get("creator_action") == "daily_report"
            and not job.artifacts.get("cancel_requested") and not job.artifacts.get("user_deleted")
        )
        if not (can_retry_partial_scan(job) or needs_auth):
            raise JobStateError("这次日报清点当前无法补抓")
        return self.db.update_job(
            job.id, status=JobStatus.QUEUED, progress=0,
            artifacts={"daily_retry_count": 0, "daily_retry_at": next_scan_retry(0),
                       "daily_auto_retry": None},
            expected_statuses={job.status}, expected_updated_at=job.updated_at,
            remove_artifacts={"user_dismissed"},
            result=self.service._daily_report_result_to_retain(job) if needs_auth else None,
            error_code="", error_message="", unlock=True,
        )

    def publish_pending(self, *, blocking: bool = True) -> None:
        with self.db.connect() as conn:
            days = {r[0] for r in conn.execute(
                "SELECT day FROM creator_daily_reports WHERE dirty=1 ORDER BY day"
            )}
            # Rotate through clean notes too. An external editor can save an older revision
            # long after the originating Worker has exited. Check at most one per idle poll.
            row = conn.execute(
                "SELECT day,file_index,markdown,detached_markdown FROM creator_daily_reports "
                "WHERE day>? AND dirty=0 ORDER BY day LIMIT 1", (self._last_checked_day,),
            ).fetchone()
            self._last_checked_day = row["day"] if row else ""
        if row and self._needs_file_update(
            DailyReportPublication(self.vault, date.fromisoformat(row["day"])), row,
        ):
            days.add(row["day"])
        journals = self.vault.vault_path / ".douyin-wiki/daily-publications"
        for journal in journals.glob("????-??-??"):
            if journal.is_dir() and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", journal.name):
                days.add(journal.name)
        write_error = None
        for day in sorted(days):
            try:
                self._publish(day, blocking=blocking)
            except OSError as exc:
                write_error = exc
        if write_error:
            raise write_error

    def _publish(self, day: str, *, blocking: bool = True) -> None:
        with self.vault.entry_operations_locked(blocking=blocking) as acquired:
            if not acquired:
                return
            with self.vault.locked(blocking=blocking) as acquired:
                if not acquired:
                    return
                publication = DailyReportPublication(self.vault, date.fromisoformat(day))
                # A busy editor may win more than once. Leave the journal for the next poll.
                for _ in range(5):
                    if self._publish_locked(publication, day):
                        return
                raise OSError("编辑器正在保存博主日报，稍后重新合并。")

    def _publish_locked(self, publication, day: str) -> bool:
        report_day = publication.day
        path = None
        if recovered := publication.recover():
            index, body = recovered
            # Record the proven file identity before removing its journal. A second
            # interruption between recovery and rendering is safe as well.
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE creator_daily_reports SET file_index=?,markdown=?,dirty=1 "
                    "WHERE day=? AND (file_index!=? OR markdown!=?)",
                    (index, body, day, index, body),
                )
            path = publication.target(index)
            publication.finish()
        try:
            with self.db.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                report = conn.execute(
                    "SELECT * FROM creator_daily_reports WHERE day=?", (day,)
                ).fetchone()
                if report:
                    file_index, markdown = report["file_index"], report["markdown"]
                repair = report and self._needs_file_update(publication, report, acknowledge=True)
                if report and (report["dirty"] or repair):
                    markdown, status = render_daily_report(conn, report)
                    file_index = report["file_index"]
                    previous = report["detached_markdown"] or report["markdown"]
                    detached = None
                    if previous and not publication.target(file_index).exists():
                        detached = previous
                    elif markdown != previous or repair:
                        try:
                            path, file_index = self.vault.write_creator_daily_report(
                                report_day, markdown, previous=previous, file_index=file_index,
                            )
                        except DailyReportUnavailable:
                            detached = previous
                    conn.execute(
                        "UPDATE creator_daily_reports SET dirty=0,markdown=?,status=?,"
                        "file_index=?,detached_markdown=? WHERE day=?",
                        (markdown, status.value, file_index, detached, day),
                    )
                    relative = (
                        self._visible_path(report_day, file_index) if detached is None else None
                    )
                    self._sync_delivery_path(conn, day, relative)
                    if status in {JobStatus.COMPLETED, JobStatus.COMPLETED_WITH_WARNINGS}:
                        self._notify_ready(conn, day, status, relative)
                    if path:
                        try:
                            on_disk = path.read_bytes()
                        except FileNotFoundError:
                            conn.execute(
                                "UPDATE creator_daily_reports SET detached_markdown=? WHERE day=?",
                                (markdown, day),
                            )
                            self._sync_delivery_path(conn, day, None)
                        else:
                            if markdown.encode() not in on_disk:
                                raise _EditorSavedDuringPublication
        except _EditorSavedDuringPublication:
            return False
        except Exception:
            publication.rollback()
            raise
        publication.finish(accepted=path is not None)
        if path and path.is_file():
            self.service.commit_vault([path], f"docs: 更新博主日报 {day}")
        return not (report and publication.needs_repair(file_index, markdown, acknowledge=True))

    @staticmethod
    def _sync_delivery_path(conn, day: str, path: str | None) -> None:
        delivery = "(SELECT job_id FROM creator_daily_deliveries WHERE day=?)"
        conn.execute(
            f"UPDATE jobs_v17 SET result_json=json_set(result_json,'$.path',?) WHERE id={delivery} "
            "AND json_extract(result_json,'$.path') IS NOT ?", (path, day, path),
        )
        conn.execute(
            f"UPDATE job_events_v17 SET result_json=json_set(result_json,'$.path',?) "
            f"WHERE job_id={delivery} AND acknowledged_at IS NULL AND superseded_at IS NULL "
            "AND json_extract(result_json,'$.path') IS NOT ?", (path, day, path),
        )

    def _notify_ready(self, conn, day: str, status: JobStatus, path: str | None) -> None:
        delivery = conn.execute(
            "SELECT gateway_context FROM creator_daily_deliveries WHERE day=? AND job_id IS NULL",
            (day,),
        ).fetchone()
        if delivery is None:
            return
        request = CaptureRequest(
            share_text=f"博主日报 {day}",
            gateway_context=GatewayContext.model_validate_json(delivery["gateway_context"]),
        )
        job_id = self.db._insert_job_conn(
            conn, request, kind="creator_daily_report", status=status, progress=1,
        )
        result = {
            "event_type": "creator_daily_report_ready", "report_date": day, "path": path,
            "next_tool": "get_creator_daily_report",
        }
        conn.execute(
            "UPDATE jobs_v17 SET result_json=? WHERE id=?",
            (json.dumps(result, ensure_ascii=False), job_id),
        )
        row = conn.execute("SELECT * FROM jobs_v17 WHERE id=?", (job_id,)).fetchone()
        job = self.db._job_from_row(row)
        self.db._emit_job_event_conn(conn, job, status, result)
        conn.execute("UPDATE creator_daily_deliveries SET job_id=? WHERE day=?", (job_id, day))

    def get(self, report_date: date | None = None) -> dict:
        day = report_date.isoformat() if report_date else None
        while True:
            with self.db.connect() as conn:
                # Read the published text and its pending jobs from the same SQLite snapshot.
                conn.execute("BEGIN")
                report = conn.execute(
                    "SELECT * FROM creator_daily_reports WHERE day=coalesce(?,"
                    "(SELECT MAX(day) FROM creator_daily_reports))", (day,),
                ).fetchone()
                if report is None:
                    return {"report_date": day, "path": None, "message": "这一天还没有博主日报。"}
                day = report["day"]
                publication = DailyReportPublication(self.vault, date.fromisoformat(day))
                pending = report["dirty"] or publication.intent.exists()
                if not pending and not self._needs_file_update(publication, report):
                    return self._report_payload(conn, report)
            self._publish(day)

    def neighboring_dates(self, day: str | None) -> dict[str, str | None]:
        with self.db.connect() as conn:
            row = conn.execute(
                """SELECT
                  (SELECT MAX(day) FROM creator_daily_reports) AS latest,
                  (SELECT MAX(day) FROM creator_daily_reports WHERE day<?) AS previous,
                  (SELECT MIN(day) FROM creator_daily_reports WHERE day>?) AS next""",
                (day, day),
            ).fetchone()
        return dict(row)

    @staticmethod
    def _needs_file_update(publication, report, *, acknowledge: bool = False) -> bool:
        index = report["file_index"]
        if report["detached_markdown"] is not None:
            return publication.target(index).is_file()
        return publication.needs_repair(index, report["markdown"], acknowledge=acknowledge)

    def _visible_path(self, day: date, file_index: int) -> str | None:
        path = self.vault.creator_daily_report_path(day, file_index)
        file = self.vault.vault_path / path
        try:
            self.vault._reject_vault_symlinks(file, field="daily_report")
        except ValueError:
            return None
        return str(path) if file.is_file() else None

    def current_path(self, day: str) -> str | None:
        with self.db.connect() as conn:
            report = conn.execute(
                "SELECT file_index FROM creator_daily_reports WHERE day=? AND markdown!=''", (day,),
            ).fetchone()
        return self._visible_path(date.fromisoformat(day), report["file_index"]) if report else None

    def refresh_delivery_path(self, result: dict) -> None:
        if result.get("event_type") == "creator_daily_report_ready" and result.get("report_date"):
            result["path"] = self.current_path(result["report_date"])

    @staticmethod
    def _topic_candidates(conn, day: str) -> list[dict]:
        rows = conn.execute(
            """SELECT e.id AS entry_id, w.work_id, e.title, e.original_url, w.published_at,
                      coalesce(s.nickname, json_extract(e.data_json,'$.metadata.author')) AS author
               FROM creator_daily_work_refs w
               JOIN creator_daily_scans s ON s.job_id=w.job_id AND s.day=w.day
               JOIN entries e ON e.video_id=w.work_id AND e.status='active'
               WHERE w.day=?
               ORDER BY s.position, julianday(w.published_at) DESC, w.work_id DESC""",
            (day,),
        )
        candidates = {}
        for row in rows:
            candidates.setdefault(row["entry_id"], dict(row))
        return list(candidates.values())

    def validate_topic_selection(self, report_date: date, entry_ids: list[str]) -> None:
        with self.db.connect() as conn:
            available = {
                row["entry_id"] for row in self._topic_candidates(conn, report_date.isoformat())
            }
        if not entry_ids or not available.issuperset(entry_ids):
            raise ValueError("请选择这期日报中已入库的作品，刷新日报后重试")

    def _report_payload(self, conn, report) -> dict:
        day = report["day"]
        sources = conn.execute(
            """SELECT s.source,s.job_id,s.archived,r.retry_at FROM creator_daily_scans s
               LEFT JOIN creator_daily_pending_retries r ON r.job_id=s.job_id
               WHERE s.day=? ORDER BY s.position""",
            (day,),
        )
        jobs = []
        for row in sources:
            source = {"source": row["source"], "job_id": row["job_id"]}
            if row["archived"]:
                source.update(job_id=None, archived_job_id=row["job_id"])
            if row["retry_at"]:
                source["next_retry_at"] = row["retry_at"]
            jobs.append(source)
        awaiting_analysis = [r[0] for r in conn.execute(
            "SELECT DISTINCT j.id FROM creator_daily_work_refs r "
            "JOIN jobs_v17 j ON j.id=r.child_job_id "
            "WHERE r.day=? AND j.status='awaiting_agent_analysis' ORDER BY j.id", (day,),
        )]
        path = self._visible_path(date.fromisoformat(day), report["file_index"])
        payload = {
            "report_date": day, "timezone": report["timezone"], "status": report["status"],
            "window_start": report["window_start"], "window_end": report["window_end"],
            "path": path,
            "sources": jobs, "awaiting_analysis_job_ids": awaiting_analysis,
            "topic_candidates": self._topic_candidates(conn, day),
            "markdown": report["markdown"],
        }
        if path is None and report["markdown"]:
            payload["message"] = "日报文件已被移动或删除，可在这里读取日报正文。"
        return payload
