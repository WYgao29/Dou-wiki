"""Service-side operations used by the Web primary entry."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .errors import EntryNotFoundError, FeatureDisabledError, JobStateError
from .models import CaptureOptions, InspirationInput, JobRecord, JobStatus, RetentionPolicy
from .operation import (
    RUNNING_STATUSES,
    USER_ACTION_STATUSES,
    analysis_presentation,
    child_job_ids,
    chinese_conclusion,
    job_display_title,
    present_auth_check,
    present_job,
    sanitize_public_payload,
    shared_capture_job_id,
    worker_is_fresh,
)
from .runtime import LOADED_BUILD
from .setup import doctor
from .time_utils import beijing_iso, format_beijing, parse_datetime
from .web_auth import WebAuthManager

_DOUYIN_URL_RE = re.compile(r"https?://[^\s]+(?:douyin|iesdouyin)\.com/[^\s]+", re.I)
_USER_PROBE_PATH = re.compile(r"/(?:share/)?user(?:/|$)", re.I)
_WORK_PROBE_PATH = re.compile(r"/(?:video|note|article)/\d+", re.I)


def _warnings_from_result_json(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(result, dict):
        return []
    return [text for item in result.get("warnings") or [] if (text := str(item).strip())]


def _probe_work_url(value: str) -> str | None:
    """Return a Douyin work URL. Profile and user-share links are skipped."""
    match = _DOUYIN_URL_RE.search(value or "")
    if match is None:
        return None
    url = match.group(0).rstrip("，。,.")
    path = urlsplit(url).path
    if _USER_PROBE_PATH.search(path) or not _WORK_PROBE_PATH.search(path):
        return None
    return url


class WebOperationService:
    def __init__(self, core, *, auth_manager: WebAuthManager | None = None) -> None:
        self.core = core
        self.auth = auth_manager or WebAuthManager(core)

    @property
    def analysis_mode(self) -> str:
        return self.core.config.analysis_mode.value

    def present(
        self,
        job,
        extra: dict[str, Any] | None = None,
        *,
        warning_preview: list[str] | None = None,
    ) -> dict[str, Any]:
        merged = dict(extra or {})
        if job.artifacts.get("creator_action") == "daily_report":
            merged["daily_report_date"] = job.artifacts.get("report_date")
            if job.artifacts.get("inventory_partial"):
                with self.core.database.connect() as conn:
                    row = conn.execute(
                        "SELECT retry_at FROM creator_daily_pending_retries WHERE job_id=?",
                        (job.id,),
                    ).fetchone()
                if row and row["retry_at"]:
                    merged["next_retry_at"] = row["retry_at"]
        owner_id = shared_capture_job_id(job)
        if owner_id:
            owner = self.core.database.get_job(owner_id)
            job = job.model_copy(
                update={"result": {**job.result, "shared_job_status": owner.status.value}}
            )
            executor = present_job(owner, analysis_mode=self.analysis_mode)
            merged.update(
                {key: executor[key] for key in ("stage", "stage_label", "progress", "auth_scope")}
            )
            merged["state_label"] = "等待同一作品处理"
            merged["message_for_user"] = f"同一作品已有任务。{executor['message_for_user']}"
        merged["display_title"] = job_display_title(job, hints=self._title_hints(job))
        own = [
            text for item in (job.result or {}).get("warnings") or [] if (text := str(item).strip())
        ]
        if own:
            preview = own
        elif warning_preview is None and "result" not in merged:
            preview = self._warning_previews([job]).get(job.id, [])
        else:
            preview = list(warning_preview or [])
        if preview and not own:
            merged.setdefault(
                "result",
                {
                    **(job.result or {}),
                    "warnings": preview,
                    "warnings_from_children": True,
                },
            )
        return present_job(job, analysis_mode=self.analysis_mode, extra=merged)

    def _warning_previews(self, jobs: list[JobRecord]) -> dict[str, list[str]]:
        """One query for list-page warning text. Detail pages pass an empty preview."""
        needed: dict[str, list[str]] = {}
        for job in jobs:
            own = [
                text
                for item in (job.result or {}).get("warnings") or []
                if (text := str(item).strip())
            ]
            if own or job.status != JobStatus.COMPLETED_WITH_WARNINGS:
                continue
            child_ids = child_job_ids(job)[:12]
            if child_ids:
                needed[job.id] = child_ids
        if not needed:
            return {}
        unique_ids = list(dict.fromkeys(child_id for ids in needed.values() for child_id in ids))
        raw_results: dict[str, str] = {}
        with self.core.database.connect() as conn:
            for start in range(0, len(unique_ids), 400):
                chunk = unique_ids[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT id, result_json FROM jobs_v17 WHERE id IN ({placeholders})",
                    chunk,
                ).fetchall()
                raw_results.update({row["id"]: row["result_json"] for row in rows})
        previews: dict[str, list[str]] = {}
        for parent_id, child_ids in needed.items():
            preview: list[str] = []
            for child_id in child_ids:
                for text in _warnings_from_result_json(raw_results.get(child_id)):
                    if text not in preview:
                        preview.append(text)
                    if len(preview) >= 3:
                        break
                if len(preview) >= 3:
                    break
            previews[parent_id] = preview
        return previews

    def dismiss_job(self, job_id: str):
        job = self.core.database.get_job(job_id)
        if job.status != JobStatus.FAILED:
            raise JobStateError("只有失败任务可以不再提醒")
        if job.artifacts.get("user_dismissed"):
            return job
        return self.core.database.update_job(job_id, artifacts={"user_dismissed": True})

    def _title_hints(self, job: JobRecord) -> dict[str, str]:
        hints: dict[str, str] = {}
        artifacts = job.artifacts or {}
        result = job.result or {}
        if job.kind == "collection_import":
            try:
                profile = self.core.collections.store.load(job.id)["snapshot"].get("profile", {})
                hints["collection_name"] = str(profile.get("name") or "")
            except JobStateError:
                pass
        if job.kind == "favorites_import":
            try:
                snapshot = self.core.favorites.store.load(job.id).get("snapshot") or {}
            except JobStateError:
                snapshot = {}
            nickname = snapshot.get("nickname")
            if isinstance(nickname, str) and nickname.strip():
                hints["nickname"] = nickname.strip()
        if job.kind == "creator_import":
            creator_id = str(result.get("creator_id") or artifacts.get("creator_id") or "")
            if creator_id:
                try:
                    creator = self.core.database.get_creator(creator_id)
                except JobStateError:
                    creator = None
                if creator and creator.nickname:
                    hints["creator_name"] = creator.nickname
        context = artifacts.get("creator_context")
        if isinstance(context, dict) and context.get("id") and context.get("work_id"):
            try:
                work = self.core.database.get_creator_work(
                    str(context["id"]), str(context["work_id"])
                )
            except JobStateError:
                work = None
            if work and work.title:
                hints["work_title"] = work.title
        entry_id = (
            result.get("entry_id")
            or artifacts.get("entry_id")
            or artifacts.get("reanalyze_entry_id")
        )
        if entry_id:
            try:
                entry = self.core.database.get_entry(str(entry_id))
            except EntryNotFoundError:
                entry = None
            if entry is not None:
                if entry.title:
                    hints["entry_title"] = entry.title
                if entry.summary:
                    hints["entry_summary"] = entry.summary
        return hints

    def list_jobs(
        self,
        *,
        kind: str | None = None,
        status: str | None = None,
        requires_user_action: bool | None = None,
        parents_only: bool = True,
        page: int = 1,
        limit: int = 50,
    ) -> dict[str, Any]:
        if page < 1 or not 1 <= limit <= 200:
            raise ValueError("page 必须大于零，limit 必须在 1 到 200 之间")
        in_progress = status in {"in_progress", "进行中"}
        if status and not in_progress:
            try:
                JobStatus(status)
            except ValueError as exc:
                raise ValueError("不支持的任务状态") from exc
        self._refresh_operation_jobs()
        # Failed children and anything waiting on the user stay visible. The default
        # list still shows only parent rows.
        hide_children = parents_only and requires_user_action is not True and status != "failed"
        start = (page - 1) * limit
        jobs, total = self.core.database.query_operation_jobs(
            kind=kind,
            status=None if in_progress or status == JobStatus.COMPLETED.value else status,
            in_progress=in_progress,
            completed_group=status == JobStatus.COMPLETED.value,
            requires_user_action=requires_user_action,
            hide_children=hide_children,
            offset=start,
            limit=limit,
        )
        for job in jobs:
            self.core._apply_live_creator_selection(job)
            if job.kind == "creator_daily_report":
                self.core.daily_reports.refresh_delivery_path(job.result)
        previews = self._warning_previews(jobs)
        return {
            "items": [
                self.present(job, warning_preview=previews.get(job.id, [])) for job in jobs
            ],
            "total": total,
            "page": page,
            "limit": limit,
            "has_more": start + limit < total,
        }

    def _refresh_operation_jobs(self) -> None:
        """Write batch status before the page query. Capture children are not loaded."""
        self.core.capture_sharing.refresh_all()
        with self.core.database.connect() as conn:
            favorite_ids = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM jobs_v17 WHERE kind='favorites_import' ORDER BY created_at DESC"
                )
            ]
            collection_ids = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM jobs_v17 WHERE kind='collection_import'"
                    " ORDER BY created_at DESC"
                )
            ]
        for job_id in favorite_ids:
            self.core.favorites.refresh(job_id)
        for job_id in collection_ids:
            self.core.collections.refresh(job_id)

    def get_job(self, job_id: str) -> dict[str, Any]:
        job = self.core.get_job(job_id)
        if job.artifacts.get("user_deleted"):
            raise JobStateError("任务不存在")
        timeline = []
        for event in self.core.database.list_job_timeline(job_id):
            event_job = present_job(
                job.model_copy(update={"status": event.status, "result": event.result}),
                analysis_mode=self.analysis_mode,
            )
            timeline.append({
                "id": event.id,
                "status": event.status.value,
                "state_label": event_job["state_label"],
                "result": event_job["result"],
                "created_at": beijing_iso(event.created_at),
                "created_display": format_beijing(event.created_at),
            })
        children = []
        for child_id in job.result.get("child_job_ids") or []:
            try:
                child = self.core.get_job(child_id)
                if not child.artifacts.get("user_deleted"):
                    children.append(self.present(child, warning_preview=[]))
            except JobStateError:
                continue
        if job.kind == "favorites_import":
            detail = self.core.favorites.get(job_id, page=1, limit=1)
            extra = {
                "batch": {
                    "summary": detail.get("summary"),
                    "complete": detail.get("complete"),
                    "folders_complete": detail.get("folders_complete"),
                    "warnings": detail.get("warnings"),
                    "confirmed": detail.get("confirmed"),
                    "nickname": detail.get("nickname"),
                },
                "imported_entry_ids": detail.get("imported_entry_ids", []),
            }
        elif job.kind == "collection_import":
            detail = self.core.collections.get(job_id, page=1, limit=1)
            extra = {
                "batch": {
                    key: detail.get(key)
                    for key in ("summary", "complete", "warnings", "confirmed", "profile")
                },
                "imported_entry_ids": detail.get("imported_entry_ids", []),
            }
        elif job.kind == "creator_import":
            extra = {
                "batch": {
                    "summary": job.result.get("selection")
                    or self.core.database.creator_inventory_summary(job_id),
                    "partial": bool(job.artifacts.get("inventory_partial")),
                    "creator_id": job.artifacts.get("creator_id"),
                }
            }
        else:
            extra = {}
        extra["timeline"] = timeline
        extra["analysis_evidence_audit"] = job.artifacts.get("analysis_evidence_audit", [])
        extra["media_provenance"] = job.artifacts.get("media_provenance", {})
        extra["children"] = children
        extra["child_stats"] = self._child_stats(children)
        imported_ids: list[str] = []
        child_warnings: list[str] = []
        own_warnings = [
            str(item).strip()
            for item in (job.result or {}).get("warnings") or []
            if str(item).strip()
        ]
        for child in children:
            entry_id = child.get("entry_id")
            if entry_id and entry_id not in imported_ids:
                imported_ids.append(str(entry_id))
            for warning in (child.get("result") or {}).get("warnings") or []:
                text = str(warning).strip()
                if text and text not in own_warnings and text not in child_warnings:
                    child_warnings.append(text)
        if imported_ids:
            extra["imported_entry_ids"] = list(
                dict.fromkeys([*extra.get("imported_entry_ids", []), *imported_ids])
            )
        extra["imported_entries"] = self._imported_entry_titles(
            extra.get("imported_entry_ids") or []
        )
        if child_warnings:
            extra["result"] = {
                **(job.result or {}),
                "warnings": [*own_warnings, *child_warnings],
                "warnings_from_children": not own_warnings,
            }
        if job.status == JobStatus.NEEDS_REVIEW:
            extra["review_issues"] = [
                issue.model_dump(mode="json")
                for issue in self.core.database.get_review_issues(job_id, open_only=True)
            ]
        return self.present(job, extra=extra, warning_preview=[])

    def _imported_entry_titles(self, entry_ids: list[str]) -> list[dict[str, str]]:
        """Titles for the first five imported entries. The full id list stays elsewhere."""
        unique = list(dict.fromkeys(str(entry_id) for entry_id in entry_ids if entry_id))[:5]
        if not unique:
            return []
        placeholders = ",".join("?" for _ in unique)
        with self.core.database.connect() as conn:
            rows = conn.execute(
                f"SELECT id, title FROM entries WHERE id IN ({placeholders})",
                unique,
            ).fetchall()
        titles = {row["id"]: (row["title"] or "").strip() for row in rows}
        return [{"entry_id": entry_id, "title": titles.get(entry_id, "")} for entry_id in unique]

    @staticmethod
    def _child_stats(children: list[dict[str, Any]]) -> dict[str, int]:
        stats = {
            "total": len(children),
            "completed": 0,
            "skipped": 0,
            "running": 0,
            "waiting_user": 0,
            "failed": 0,
            "unavailable": 0,
        }
        for child in children:
            status = child.get("status")
            if status in {"completed", "completed_with_warnings"}:
                stats["completed"] += 1
            elif status == "failed":
                stats["failed"] += 1
            elif status in {item.value for item in USER_ACTION_STATUSES}:
                stats["waiting_user"] += 1
            elif status in {item.value for item in RUNNING_STATUSES}:
                stats["running"] += 1
        return stats

    def _default_list_action_count(self) -> int:
        """Actionable jobs the default /jobs list shows.

        The sidebar badge opens that list. Failed children stay out of it, while the
        「需要本人操作」 filter still includes them via requires_user_action.
        """
        self._refresh_operation_jobs()
        _jobs, total = self.core.database.query_operation_jobs(
            requires_user_action=True,
            hide_children=True,
            limit=0,
        )
        return total

    def job_counts(self) -> dict[str, int]:
        counts = self.core.database.job_status_counts()
        running = sum(counts.get(status.value, 0) for status in RUNNING_STATUSES)
        waiting = sum(counts.get(status.value, 0) for status in USER_ACTION_STATUSES)
        return {
            "running": running,
            "waiting_user": waiting,
            "failed": counts.get(JobStatus.FAILED.value, 0),
            "completed": counts.get(JobStatus.COMPLETED.value, 0)
            + counts.get(JobStatus.COMPLETED_WITH_WARNINGS.value, 0),
            "queued": counts.get(JobStatus.QUEUED.value, 0),
        }

    async def overview(self) -> dict[str, Any]:
        auth = await self.auth_status()
        counts = self.job_counts()
        counts["requires_user_action"] = self.list_jobs(requires_user_action=True, limit=1)["total"]
        counts["requires_user_action_visible"] = self._default_list_action_count()
        recent_jobs = [
            job
            for job in self.core.list_jobs(limit=8)
            if job.kind in {"capture", "creator_import", "favorites_import", "collection_import"}
            and not job.artifacts.get("user_deleted")
        ]
        previews = self._warning_previews(recent_jobs)
        recent = [
            self.present(job, warning_preview=previews.get(job.id, [])) for job in recent_jobs
        ]
        alerts = []
        video = auth["channels"]["video"]
        douyin = auth["channels"]["douyin"]
        if video["affected_job_count"] and video["user_state"] not in {"authorized", "authorizing"}:
            alerts.append(
                {
                    "code": "video_auth",
                    "message": f"视频授权已失效，{video['affected_job_count']} 个任务已暂停。",
                    "actions": [
                        {"label": "立即授权", "href": "/settings/auth"},
                        {
                            "label": f"查看这 {video['affected_job_count']} 个任务",
                            "href": "/jobs?requires_user_action=1&kind=capture",
                        },
                    ],
                }
            )
        elif video["user_state"] in {"unverified", "unconfirmed"}:
            reason = str(video.get("message") or "视频下载暂时无法确认。").strip()
            if "设置 › 授权状态" not in reason:
                reason = f"{reason} 请到「设置 › 授权状态」查看原因和下一步。"
            alerts.append(
                {
                    "code": "video_auth_unverified",
                    "message": reason,
                    "actions": [
                        {"label": "打开授权状态", "href": "/settings/auth"},
                    ],
                }
            )
        douyin_blocked = douyin["user_state"] not in {"authorized", "authorizing"}
        if douyin["affected_job_count"] and douyin_blocked:
            alerts.append(
                {
                    "code": "douyin_auth",
                    "message": f"抖音账号授权已失效，{douyin['affected_job_count']} 个任务已暂停。",
                    "actions": [
                        {"label": "立即授权", "href": "/settings/auth"},
                        {"label": "查看受影响任务", "href": "/jobs?requires_user_action=1"},
                    ],
                }
            )
        health = self.system_health()
        if not health["worker"]["running"]:
            alerts.append(
                {
                    "code": "worker",
                    "message": "后台处理程序没在运行，新提交的任务会排队等待。",
                    "actions": [{"label": "查看系统状态", "href": "/settings/system"}],
                }
            )
        return sanitize_public_payload(
            {
                "auth": auth,
                "worker": health["worker"],
                "analysis": analysis_presentation(self.analysis_mode),
                "jobs": counts,
                "recent_imports": recent,
                "alerts": alerts,
            }
        )

    def _auth_cache(self) -> dict[str, Any] | None:
        raw = self.core.database.get_index_metadata("web_auth_status_cache")
        if not raw:
            return None
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return payload if isinstance(payload, dict) else None

    def _store_auth_cache(self, payload: dict[str, Any]) -> None:
        self.core.database.set_index_metadata(
            "web_auth_status_cache", json.dumps(payload, ensure_ascii=False)
        )

    def _decorate_auth_status(self, payload: dict[str, Any], *, cached: bool) -> dict[str, Any]:
        channels = dict(payload.get("channels") or {})
        for name in ("video", "douyin"):
            card = dict(channels.get(name) or {})
            session = self.core.database.latest_auth_session(name)
            card["affected_job_count"] = self.auth.affected_count(name)
            card["session_stage"] = (session or {}).get("stage")
            card["session_stage_label"] = card.get("session_stage_label") or ""
            if not str(card.get("conclusion") or "").strip():
                card["conclusion"] = chinese_conclusion(
                    str(card.get("message") or ""),
                    str(card.get("user_state_label") or ""),
                )
            channels[name] = card
        payload = {**payload, "channels": channels, "cached": cached}
        return sanitize_public_payload(payload)

    def _video_probe_url(self) -> str | None:
        """Pick a recent library work. Creator profile links are not works."""
        try:
            with self.core.database.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT canonical_url FROM entries
                    WHERE canonical_url LIKE '%/video/%'
                       OR canonical_url LIKE '%/note/%'
                    ORDER BY created_at DESC
                    LIMIT 20
                    """
                ).fetchall()
        except sqlite3.Error:
            rows = []
        video_urls = []
        other_works = []
        for row in rows:
            url = _probe_work_url(str(row["canonical_url"] or ""))
            if not url:
                continue
            if "/video/" in urlsplit(url).path:
                video_urls.append(url)
            else:
                other_works.append(url)
        if video_urls:
            return video_urls[0]
        if other_works:
            return other_works[0]
        for job in self.core.list_jobs(limit=80):
            if getattr(job, "kind", None) not in {
                "capture",
                "creator_import",
                "favorites_import",
                "collection_import",
            }:
                continue
            artifacts = getattr(job, "artifacts", None) or {}
            resolved = artifacts.get("resolved") or {}
            for key in ("canonical_url", "url", "share_url"):
                found = _probe_work_url(str(resolved.get(key) or ""))
                if found:
                    return found
            request = getattr(job, "request", None)
            found = _probe_work_url(str(getattr(request, "share_text", "") or ""))
            if found:
                return found
        return None

    def _pending_auth_status(self) -> dict[str, Any]:
        def card(channel: str, label: str) -> dict[str, Any]:
            return {
                "channel": channel,
                "channel_label": label,
                "purpose": "",
                "state": "checking",
                "user_state": "checking",
                "user_state_label": "正在检查…",
                "ok": False,
                "server_verified": False,
                "cookie_source_label": "",
                "account_hint": "",
                "message": "正在检查…",
                "conclusion": "",
                "detail": "",
                "checked_at": None,
                "checked_display": "",
                "affected_job_count": self.auth.affected_count(channel),
                "session_stage": None,
                "session_stage_label": "",
                "pending": True,
            }

        return {
            "channels": {"video": card("video", "视频下载"), "douyin": card("douyin", "抖音账号")},
            "scopes": {},
            "cookie_values_exposed": False,
            "pending": True,
        }

    async def auth_status(self, *, refresh: bool = False) -> dict[str, Any]:
        if not refresh:
            cached = self._auth_cache()
            if cached:
                payload = self._decorate_auth_status(cached, cached=True)
                payload["pending"] = False
                return payload
            return self._decorate_auth_status(self._pending_auth_status(), cached=False)
        import asyncio

        probe_url = self._video_probe_url() if refresh else None
        video, image_note = await asyncio.gather(
            self.core.check_auth_scope("video", video_url=probe_url),
            self.core.check_auth_scope("image_note"),
        )
        if (
            refresh
            and probe_url is None
            and not bool(getattr(video, "server_verified", False))
            and str(getattr(video, "state", "")) in {"available", "unverified", "ready"}
        ):
            video = video.model_copy(
                update={
                    "state": "unavailable",
                    "ok": False,
                    "server_verified": False,
                    "message": (
                        "暂时无法确认。原因：库内没有可用来试下载的作品。"
                        "下一步：先导入一条视频，然后再试。"
                    ),
                    "detail": "没有作品链接时，不会用本地 Cookie 或 yt-dlp 判定能否下载。",
                }
            )
        raw_video = video.model_dump(mode="json")
        raw_douyin = image_note.model_dump(mode="json")
        account_hint = ""
        try:
            history = self.core.favorites.history(limit=1)
            if history:
                account_hint = str(history[0].get("nickname") or "")
        except Exception:
            account_hint = ""
        video_session = self.core.database.latest_auth_session("video")
        douyin_session = self.core.database.latest_auth_session("douyin")
        payload = {
            "channels": {
                "video": present_auth_check(
                    raw_video,
                    channel="video",
                    session_stage=(video_session or {}).get("stage"),
                    affected_job_count=self.auth.affected_count("video"),
                    checked_at=parse_datetime(raw_video.get("checked_at"))
                    if raw_video.get("checked_at")
                    else None,
                ),
                "douyin": present_auth_check(
                    raw_douyin,
                    channel="douyin",
                    session_stage=(douyin_session or {}).get("stage"),
                    affected_job_count=self.auth.affected_count("douyin"),
                    account_hint=account_hint,
                    checked_at=parse_datetime(raw_douyin.get("checked_at"))
                    if raw_douyin.get("checked_at")
                    else None,
                ),
            },
            "scopes": {
                "video": raw_video,
                "image_note": raw_douyin,
                "creator": raw_douyin,
                "favorites": raw_douyin,
            },
            "cookie_values_exposed": False,
        }
        self._store_auth_cache(payload)
        return self._decorate_auth_status(payload, cached=False)

    def capture(
        self,
        share_text: str,
        *,
        inspirations: list[InspirationInput] | None = None,
        retention: RetentionPolicy = RetentionPolicy.TEMPORARY,
        allow_long: bool = False,
        approve_cloud_analysis: bool = False,
    ):
        job = self.core.capture_douyin(
            share_text,
            inspirations=inspirations or [],
            options=CaptureOptions(
                retention=retention,
                allow_long=allow_long,
                approve_cloud_analysis=approve_cloud_analysis,
            ),
        )
        return self.present(self.core.get_job(job.id))

    def system_health(self) -> dict[str, Any]:
        from douyin_wiki.webapp.version import WEB_VERSION

        heartbeat = self.core.database.get_worker_heartbeat()
        raw_heartbeat = heartbeat.get("at") if heartbeat else None
        heartbeat_at = parse_datetime(raw_heartbeat) if raw_heartbeat else None
        running = worker_is_fresh(heartbeat_at)
        counts = self.job_counts()
        last_maintenance = self.core.database.last_maintenance_at("weekly")
        asr = self.core.config.media.asr_provider
        ocr = self.core.config.media.ocr_provider
        asr_labels = {
            "qwen3": "Qwen3-ASR",
        }
        ocr_labels = {
            "auto": "自动（优先 RapidOCR，否则苹果 Vision）",
            "rapidocr": "RapidOCR",
            "vision": "苹果 Vision",
        }
        return sanitize_public_payload(
            {
                "web": {
                    "version": WEB_VERSION,
                    "build": LOADED_BUILD,
                    "running": True,
                    "bind": f"{self.core.config.web.host}:{self.core.config.web.port}",
                },
                "media": {
                    "asr_provider": asr,
                    "asr_label": asr_labels.get(asr, asr),
                    "ocr_provider": ocr,
                    "ocr_label": ocr_labels.get(ocr, ocr),
                },
                "worker": {
                    "running": running,
                    "last_heartbeat": beijing_iso(heartbeat_at) if heartbeat_at else None,
                    "last_heartbeat_display": (
                        format_beijing(heartbeat_at) if heartbeat_at else "尚无心跳"
                    ),
                    "worker_id": (heartbeat or {}).get("worker_id"),
                    "build": (heartbeat or {}).get("build"),
                    "running_job_id": (heartbeat or {}).get("running_job_id"),
                    "queue_length": counts["queued"],
                    "reload_requested_at": self.core.database.worker_reload_requested_at(),
                },
                "analysis": analysis_presentation(self.analysis_mode),
                "jobs": counts,
                "last_maintenance_at": beijing_iso(last_maintenance) if last_maintenance else None,
                "last_maintenance_display": format_beijing(last_maintenance)
                if last_maintenance
                else "尚未执行",
            }
        )

    async def model_health(self) -> dict[str, str]:
        raise FeatureDisabledError("模型健康检查已停用")

    def run_doctor(self) -> dict[str, Any]:
        return sanitize_public_payload(doctor(self.core.config))

    def maintenance(self, *, confirmed: bool) -> dict[str, Any]:
        report = self.core.run_maintenance(apply=confirmed)
        titles = {entry.id: entry.title for entry in self.core.database.list_entries()}
        kept_frames = [
            f"按策略保留关键帧：{titles.get(entry_id, entry_id)}"
            for entry_id in report.get("keyframes_retained", [])
        ]
        return sanitize_public_payload(
            {
                "preview": not confirmed,
                "executed": confirmed,
                "will_delete": ["过期且未永久保留的媒体文件"],
                "will_keep": ["知识资料正文", "任务历史", *kept_frames],
                "report": report,
            }
        )

    def rebuild(self, *, confirmed: bool) -> dict[str, Any]:
        report = self.core.rebuild_database_from_vault(apply=confirmed)
        return sanitize_public_payload(
            {
                "preview": not confirmed,
                "executed": confirmed,
                "will_delete": ["可重建的 SQLite 知识缓存"],
                "will_keep": ["资料库文件夹中的知识资料", "任务队列", "收藏导入历史"],
                "report": report,
            }
        )

    def request_worker_reload(self) -> dict[str, Any]:
        self.core.database.request_worker_reload()
        health = self.system_health()
        return {
            "status": "已请求后台处理程序在当前循环结束后退出，由系统服务重新拉起",
            "worker": health["worker"],
            "note": "若未安装常驻后台程序，需要在终端运行 douyin-wiki worker run，或安装系统服务",
        }

    def storage(self) -> dict[str, Any]:
        vault = self.core.config.vault_path
        database = self.core.config.database_path
        entries = self.core.database.list_entries()
        kept = sum(1 for item in entries if item.retention.value == "keep" or item.favorite)
        return sanitize_public_payload(
            {
                "vault_exists": vault.exists(),
                "database_exists": database.exists(),
                "vault_bytes": _path_size(vault),
                "database_bytes": database.stat().st_size if database.exists() else 0,
                "entry_count": len(entries),
                "kept_media_count": kept,
                "retention_days": self.core.config.media.retention_days,
                "retention_label": f"临时媒体保留 {self.core.config.media.retention_days} 天",
            }
        )

    def delete_import_history(self, job_id: str, *, confirmed: bool) -> dict[str, Any]:
        job = self.core.get_job(job_id)
        if job.kind not in {"favorites_import", "creator_import", "collection_import"}:
            raise JobStateError("只能删除博主、收藏或合集导入批次的展示历史")
        if job.status in RUNNING_STATUSES:
            raise JobStateError("进行中的导入批次不能删除")
        child_ids = list(job.result.get("child_job_ids") or [])
        preview = {
            "job_id": job_id,
            "kind": job.kind,
            "will_delete": ["该批次的展示历史和本地清点清单"],
            "will_keep": ["已入库知识资料", "抖音平台内容", "已创建的采集子任务"],
            "child_job_count": len(child_ids),
        }
        if not confirmed:
            return {"preview": True, "executed": False, **preview}
        self.core.database.delete_idle_jobs(
            [(job_id, job.updated_at)],
            blocked_statuses={status.value for status in RUNNING_STATUSES},
        )
        return {"preview": False, "executed": True, **preview}

    def clear_favorites_cache(
        self, *, confirmed: bool, run_ids: list[str] | None = None
    ) -> dict[str, Any]:
        preserved = []
        removable: list[tuple[str, Any]] = []
        for job_id in self.core.favorites.store.parent_ids(limit=200, manual_only=True):
            job = self.core.database.get_job(job_id)
            run = self.core.favorites.store.load(job_id)
            if run["options"].get("source", "manual") != "manual":
                continue
            if job.status in RUNNING_STATUSES:
                continue
            if run["confirmed"]:
                continue
            with self.core.database.connect() as conn:
                choices = self.core.database.saved_favorite_choices(conn, job_id)
            if choices:
                preserved.append({"job_id": job_id, "selected": choices["selected"]})
                continue
            removable.append((job_id, job.updated_at))
        targets = [job_id for job_id, _ in removable]
        if confirmed and run_ids is not None and set(run_ids) != set(targets):
            raise JobStateError("缓存清单已改变，请重新预览后再清理")
        preview = {
            "will_delete": ["未确认且没有保存选择的本地收藏记录和清单缓存"],
            "will_keep": ["已入库知识资料", "抖音平台收藏", "已保存选择或已确认的批次"],
            "run_count": len(removable),
            "run_ids": targets,
            "preserved_selections": preserved,
        }
        if not confirmed:
            return {"preview": True, "executed": False, **preview}
        if removable:
            self.core.database.delete_idle_jobs(
                removable,
                blocked_statuses={status.value for status in RUNNING_STATUSES},
                require_unconfirmed_favorites=True,
            )
        return {"preview": False, "executed": True, **preview}


def _path_size(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for child in path.rglob("*"):
        if child.is_file():
            try:
                total += child.stat().st_size
            except OSError:
                continue
    return total
