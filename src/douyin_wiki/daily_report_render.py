"""Build the daily Markdown from published analysis or attributable local excerpts."""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .localization import label_status
from .models import JobStatus
from .timing import coarse_label
from .vault import VaultWriter, encode_markdown_path, format_timestamp

_BLOCKED = {
    JobStatus.FAILED, JobStatus.CANCELLED, JobStatus.NEEDS_AUTH, JobStatus.NEEDS_REVIEW,
    JobStatus.WAITING_CONFIRMATION,
}
_SCANNED = {JobStatus.MONITORING, JobStatus.COMPLETED, JobStatus.COMPLETED_WITH_WARNINGS}


def _text(value: str) -> str:
    line = " ".join(value.split())
    return re.sub(r"([\\\[\]*_`<>#!|~])", r"\\\1", line)


def _excerpts(materials: dict) -> list[str]:
    for field, source_label in (
        ("transcript_corrected", "校正稿摘录"), ("transcript_raw", "自动转写摘录"),
        ("ocr", "画面文字"),
    ):
        segments = [s for s in materials.get(field) or [] if str(s.get("text") or "").strip()]
        if segments:
            label = source_label
            break
    else:
        return []
    result = []
    for index in sorted({0, len(segments) // 2, len(segments) - 1}):
        segment = segments[index]
        text = " ".join(segment["text"].split())
        if len(text) > 140:
            text = text[:140] + "…"
        stamp = coarse_label(segment) or format_timestamp(
            segment.get("start_ms", segment.get("timestamp_ms"))
        )
        result.append(f"  - {label} {stamp}　{_text(text)}")
    return result


def _video_lines(
    work, zone: ZoneInfo, folder: Path, conflict: bool, deferred: bool = False,
) -> tuple[list[str], bool, bool]:
    published = datetime.fromisoformat(work["published_at"]).astimezone(zone).strftime("%H:%M")
    title = _text(work["entry_title"] or work["title"])
    url = f"https://www.douyin.com/video/{work['work_id']}"
    lines = [f"- [{title}]({url}) · {published}"]
    if work["entry_id"]:
        analysis = json.loads(work["analysis"] or "{}")
        summary = analysis.get("one_liner") or analysis.get("summary") or work["summary"]
        points = analysis.get("takeaways") or analysis.get("core_points") or []
        for point in dict.fromkeys([summary, *points[:3]]):
            if point:
                lines.append(f"  - {_text(point)}")
        relative = os.path.relpath(work["source_path"], folder)
        lines.append(f"  - [资料笔记]({encode_markdown_path(relative)})")
        return lines, False, False
    status = JobStatus(work["child_status"]) if work["child_status"] else None
    if deferred and status is None:
        lines.append("  - 已确认这条视频，等待本期主页任务恢复后继续处理。")
        return lines, False, True
    if conflict:
        lines.append("  - 这条视频已有采用不同处理选项的采集任务，入库后会补上资料笔记。")
        return lines, False, True
    if status is None or status in {JobStatus.COMPLETED, JobStatus.COMPLETED_WITH_WARNINGS}:
        lines.append("  - 对应的资料笔记已不可用。")
        return lines, False, True
    if status in _BLOCKED:
        detail = _text(work["child_error"] or label_status(status))
        lines.append(f"  - 采集未完成。{detail}")
        return lines, False, True
    materials = json.loads(work["materials"] or "{}")
    excerpts = _excerpts(materials)
    if excerpts:
        lines.extend(excerpts)
        if status == JobStatus.AWAITING_AGENT_ANALYSIS:
            return lines, False, False
    if status == JobStatus.AWAITING_AGENT_ANALYSIS:
        lines.append("  - 这条视频未识别到可摘录的语音或画面文字。")
        return lines, False, True
    lines.append("  - 正在采集视频内容。")
    return lines, True, False


def render_daily_report(conn, report) -> tuple[str, JobStatus]:
    day = report["day"]
    zone = ZoneInfo(report["timezone"])
    start = datetime.fromisoformat(report["window_start"]).astimezone(zone)
    end = datetime.fromisoformat(report["window_end"]).astimezone(zone)
    folder = VaultWriter.creator_daily_report_path(end.date()).parent
    scans = conn.execute(
        """SELECT s.*,r.retry_at FROM creator_daily_scans s
           LEFT JOIN creator_daily_pending_retries r ON r.job_id=s.job_id
           WHERE s.day=? ORDER BY s.position""", (day,),
    )
    groups: dict[str, dict] = {}
    seen = set()
    pending = warning = False
    for scan in scans:
        name = scan["nickname"] or scan["source"]
        group = groups.setdefault(scan["creator_id"] or scan["source"], {
            "name": name, "notes": [], "videos": [], "checked": False,
        })
        status = JobStatus(scan["status"])
        info = json.loads(scan["result_json"])
        if status in _BLOCKED:
            warning = True
            detail = _text(scan["error_message"] or label_status(status))
            group["notes"].append(f"主页检查未完成。{detail}")
        elif status not in _SCANNED:
            pending = True
            group["notes"].append("正在检查主页。")
        elif info.get("partial") or info.get("warnings"):
            warning = True
            detail = " ".join(_text(message) for message in info.get("warnings", []))
            group["notes"].append(f"本次仅能确认已取得的更新。{detail}".rstrip())
        else:
            group["checked"] = True
        if scan["retry_at"]:
            pending = True
            retry_at = datetime.fromisoformat(scan["retry_at"]).astimezone(zone)
            group["notes"].append(f"计划于 {retry_at:%Y-%m-%d %H:%M} 补抓本期作品。")
        works = conn.execute(
            """SELECT w.work_id,w.title,w.published_at,e.id AS entry_id,e.title AS entry_title,
                      e.source_path,e.summary,json_extract(e.data_json,'$.analysis') AS analysis,
                      j.status AS child_status,j.error_message AS child_error,
                      CASE WHEN e.id IS NULL THEN j.artifacts_json END AS materials
               FROM creator_daily_work_refs w
               LEFT JOIN entries e ON e.video_id=w.work_id
               LEFT JOIN jobs_v17 j ON j.id=w.child_job_id
               WHERE w.job_id=? ORDER BY julianday(w.published_at) DESC,w.work_id DESC""",
            (scan["job_id"],),
        )
        conflicts = set(info.get("capture_conflicts") or [])
        for work in works:
            if work["work_id"] in seen:
                continue
            seen.add(work["work_id"])
            lines, waiting, problem = _video_lines(
                work, zone, folder, work["work_id"] in conflicts,
                bool(info.get("dispatch_deferred")),
            )
            group["videos"].extend(lines)
            pending |= waiting
            warning |= problem

    lines = [
        f"# 博主日报 · {day}", "",
        f"统计时段 {start:%Y-%m-%d %H:%M} 至 {end:%Y-%m-%d %H:%M}（{zone.key}）。",
        f"跟踪 {len(groups)} 位博主，已发现 {len(seen)} 条新视频。", "",
    ]
    for group in groups.values():
        lines.extend([f"## {_text(group['name'])}", ""])
        lines.extend(dict.fromkeys(group["notes"]))
        if group["notes"]:
            lines.append("")
        if group["videos"]:
            lines.extend(group["videos"])
        elif group["checked"] and not group["notes"]:
            lines.append("本期没有发布新视频。")
        lines.append("")
    status = JobStatus.COMPLETED_WITH_WARNINGS if warning else JobStatus.COMPLETED
    return "\n".join(lines).rstrip() + "\n", JobStatus.MONITORING if pending else status
