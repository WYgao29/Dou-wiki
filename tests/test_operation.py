from __future__ import annotations

from datetime import UTC, datetime, timedelta

from douyin_wiki.gateway_protocol import compact_job_payload
from douyin_wiki.localization import add_display_labels
from douyin_wiki.models import (
    CaptureRequest,
    JobRecord,
    JobStatus,
)
from douyin_wiki.operation import (
    job_display_title,
    job_is_in_progress,
    looks_secret_key,
    message_for_user,
    next_action_for,
    present_job,
    requires_user_action,
    retryable,
    sanitize_public_payload,
    stage_for_status,
    worker_is_fresh,
)


def _job(status: JobStatus, **kwargs) -> JobRecord:
    now = datetime.now(UTC)
    payload = {
        "id": "a" * 32,
        "kind": "capture",
        "status": status,
        "progress": 0.4,
        "request": CaptureRequest(share_text="https://v.douyin.com/abc/"),
        "artifacts": {},
        "result": {},
        "created_at": now,
        "updated_at": now,
    }
    payload.update(kwargs)
    return JobRecord.model_validate(payload)


def test_status_maps_to_stable_user_stages() -> None:
    assert stage_for_status(JobStatus.QUEUED) == "prepare"
    assert stage_for_status(JobStatus.INVENTORYING) == "read_source"
    assert stage_for_status(JobStatus.DOWNLOADING) == "download"
    assert stage_for_status(JobStatus.TRANSCRIBING) == "extract"
    assert stage_for_status(JobStatus.ANALYZING) == "analyze"
    assert stage_for_status(JobStatus.COMPLETED) == "done"


def test_gateway_waiting_is_not_described_as_automatic_analysis() -> None:
    job = _job(JobStatus.AWAITING_AGENT_ANALYSIS)
    message = message_for_user(job, analysis_mode="gateway")
    presented = present_job(job, analysis_mode="gateway")
    assert "后台不会自动完成" in message
    assert "网页不会自动分析" in message
    assert "外部 Agent" in message
    assert presented["next_action"]["code"] == "wait_gateway"
    assert "正在自动" not in message


def test_job_presentation_exposes_model_progress_and_stats() -> None:
    progress = {
        "phase": "analysis",
        "completed_chunks": 3,
        "total_chunks": 11,
        "last_response_at": "2026-09-27T00:00:00+00:00",
    }
    stats = {"successful_calls": 3, "retry_count": 1}
    job = _job(
        JobStatus.ANALYZING,
        artifacts={
            "analysis_progress": progress,
            "llm_stats": stats,
        },
    )
    presented = present_job(job, analysis_mode="provider")
    assert presented["analysis_progress"] == progress
    assert presented["llm_stats"] == stats
    assert "analysis_evidence_audit" not in presented


def test_sanitize_public_payload_drops_secret_fields_but_keeps_token_hint() -> None:
    payload = sanitize_public_payload(
        {
            "token_hint": "可能消耗 Token",
            "cookie": "secret-cookie",
            "api_key": "sk-test",
            "nested": {"password": "x", "ok": True},
        }
    )
    assert payload["token_hint"] == "可能消耗 Token"
    assert "cookie" not in payload
    assert "api_key" not in payload
    assert "password" not in payload["nested"]
    assert payload["nested"]["ok"] is True
    assert looks_secret_key("cookie")
    assert not looks_secret_key("token_hint")


def test_display_title_names_the_creator_or_explains_a_failed_link() -> None:
    named = _job(
        JobStatus.NEEDS_SELECTION,
        kind="creator_import",
        result={"creator_name": "叫我舒老师"},
    )
    failed = _job(JobStatus.FAILED, kind="creator_import", result={})
    favorites = _job(
        JobStatus.NEEDS_SELECTION,
        kind="favorites_import",
        result={"nickname": "小明"},
    )
    assert job_display_title(named) == "博主批量 · 叫我舒老师"
    assert job_display_title(failed) == "博主批量 · 链接未能识别博主"
    assert job_display_title(favorites) == "抖音收藏 · 小明"
    assert present_job(named, analysis_mode="provider")["display_title"] == "博主批量 · 叫我舒老师"


def test_display_title_uses_work_title_summary_or_share_caption() -> None:
    titled = _job(
        JobStatus.COMPLETED,
        artifacts={"metadata": {"title": "春季穿搭分享"}},
        result={"summary": "一条摘要"},
    )
    generic = _job(
        JobStatus.COMPLETED,
        artifacts={"metadata": {"title": "抖音视频"}},
        result={"summary": "真正的作品摘要"},
    )
    long_summary = "一二三四五六七八九十" * 4
    summarized = _job(JobStatus.COMPLETED, result={"summary": long_summary})
    caption = _job(
        JobStatus.QUEUED,
        request=CaptureRequest(share_text="春季穿搭\nhttps://v.douyin.com/abc/"),
    )
    bare = _job(JobStatus.QUEUED)
    assert job_display_title(titled) == "单条采集 · 春季穿搭分享"
    assert job_display_title(generic) == "单条采集 · 真正的作品摘要"
    subject = job_display_title(summarized).split(" · ", 1)[1]
    assert len(subject) == 36
    assert subject.endswith("…")
    assert job_display_title(caption) == "单条采集 · 春季穿搭"
    assert job_display_title(bare) == "单条采集"
    assert job_display_title(bare, hints={"entry_title": "资料标题"}) == "单条采集 · 资料标题"
    analyzed = _job(
        JobStatus.COMPLETED,
        artifacts={"metadata": {"title": "🔥抖音原文案"}},
        request=CaptureRequest(share_text="🔥抖音原文案\nhttps://v.douyin.com/abc/"),
    )
    assert (
        job_display_title(analyzed, hints={"entry_title": "分析后的标题"})
        == "单条采集 · 分析后的标题"
    )


def test_display_title_strips_hashtags_before_truncation() -> None:
    tagged = _job(
        JobStatus.COMPLETED,
        artifacts={"metadata": {"title": "春季穿搭分享 #ai新星计划 #穿搭"}},
    )
    assert job_display_title(tagged) == "单条采集 · 春季穿搭分享"
    raw = ("一二三四五六七八九十" * 2) + " #ai新星计划 " + ("二三四五六七八九" * 4)
    summarized = _job(JobStatus.COMPLETED, result={"summary": raw})
    subject = job_display_title(summarized).split(" · ", 1)[1]
    assert "#" not in subject
    assert "ai新星计划" not in subject
    assert len(subject) == 36
    assert subject.endswith("…")
    assert subject.startswith("一二三四五六七八九十")
    only_tags = _job(
        JobStatus.COMPLETED,
        artifacts={"metadata": {"title": "#ai新星计划 #穿搭"}},
        result={"summary": "真正的作品摘要"},
    )
    assert job_display_title(only_tags) == "单条采集 · 真正的作品摘要"
    caption = _job(
        JobStatus.QUEUED,
        request=CaptureRequest(share_text="#ai新星计划\n春季穿搭 #ootd\nhttps://v.douyin.com/abc/"),
    )
    assert job_display_title(caption) == "单条采集 · 春季穿搭"


def test_live_photo_failure_stays_actionable_without_a_retry() -> None:
    job = _job(
        JobStatus.FAILED,
        progress=0.15,
        error_code="live_photo_unsupported",
        error_message="检测到 Live Photo，当前版本暂不支持动态内容",
    )
    assert requires_user_action(job) is True
    assert retryable(job) is False
    assert next_action_for(job, analysis_mode="gateway") is None
    presented = present_job(job, analysis_mode="gateway")
    assert presented["stage"] == "done"
    assert presented["stage_label"] == "完成"
    assert presented["retryable"] is False
    assert presented["progress"] == 0.15
    ordinary = _job(JobStatus.FAILED, error_message="模拟失败")
    assert retryable(ordinary) is True
    assert next_action_for(ordinary, analysis_mode="gateway")["label"] == "重试失败任务"


def test_dismissed_failure_is_not_waiting_on_the_user() -> None:
    dismissed = _job(JobStatus.FAILED, artifacts={"user_dismissed": True})
    failed = _job(JobStatus.FAILED)
    selecting = _job(JobStatus.NEEDS_SELECTION, kind="creator_import")
    assert requires_user_action(dismissed) is False
    assert present_job(dismissed, analysis_mode="provider")["dismissed"] is True
    assert requires_user_action(failed) is True
    assert requires_user_action(selecting) is True


def test_worker_heartbeat_freshness_window() -> None:
    now = datetime.now(UTC)
    assert worker_is_fresh(now, now=now)
    assert not worker_is_fresh(now - timedelta(seconds=120), now=now)
    assert not worker_is_fresh(None, now=now)


def test_in_progress_is_machine_work_only() -> None:
    assert job_is_in_progress(_job(JobStatus.QUEUED))
    assert job_is_in_progress(_job(JobStatus.INVENTORYING))
    assert job_is_in_progress(_job(JobStatus.DOWNLOADING))
    assert job_is_in_progress(_job(JobStatus.ANALYZING))
    assert not job_is_in_progress(_job(JobStatus.NEEDS_SELECTION))
    assert not job_is_in_progress(_job(JobStatus.FAILED))
    assert not job_is_in_progress(_job(JobStatus.AWAITING_AGENT_ANALYSIS))
    assert not job_is_in_progress(_job(JobStatus.COMPLETED))
    assert not job_is_in_progress(_job(JobStatus.COMPLETED_WITH_WARNINGS))


def test_completed_parent_without_an_entry_points_at_children() -> None:
    parent = _job(
        JobStatus.COMPLETED_WITH_WARNINGS,
        result={"child_job_ids": ["b" * 32], "warnings": []},
    )
    action = next_action_for(parent, analysis_mode="provider")
    assert action["code"] == "view_children"
    assert action["label"] == "查看子任务"
    with_entry = _job(
        JobStatus.COMPLETED,
        result={"entry_id": "entry-1", "child_job_ids": ["b" * 32]},
    )
    assert next_action_for(with_entry, analysis_mode="provider")["code"] == "open_entry"


def test_failed_children_relabel_the_parent_without_changing_status() -> None:
    failed = _job(
        JobStatus.COMPLETED_WITH_WARNINGS,
        kind="creator_import",
        result={"child_status_counts": {"completed": 39, "failed": 1}, "warnings": []},
    )
    warnings_only = _job(
        JobStatus.COMPLETED_WITH_WARNINGS,
        result={
            "warnings": ["字幕有缺口"],
            "child_status_counts": {"completed_with_warnings": 1},
        },
    )
    shown = present_job(failed, analysis_mode="provider")
    assert failed.status == JobStatus.COMPLETED_WITH_WARNINGS
    assert shown["status"] == "completed_with_warnings"
    assert shown["state"] == "completed_with_warnings"
    assert shown["state_label"] == "完成 · 有失败"
    assert shown["message_for_user"] == "已结束，但有 1 个子任务失败。"
    quiet = present_job(warnings_only, analysis_mode="provider")
    assert quiet["status"] == "completed_with_warnings"
    assert quiet["state_label"] == "完成 · 有提示"
    assert quiet["message_for_user"] == "已结束，但有需要留意的提示。"
    compact = compact_job_payload(failed)
    assert compact["status"] == "completed_with_warnings"
    assert compact["status_label"] == "完成 · 有失败"
    assert "child_status_counts" not in compact["result"]
    assert add_display_labels(compact)["status"] == "completed_with_warnings"
    assert add_display_labels(compact)["status_label"] == "完成 · 有失败"
    assert "status_label" not in compact_job_payload(warnings_only)


def test_failed_creator_message_names_the_next_step() -> None:
    job = _job(
        JobStatus.FAILED,
        kind="creator_import",
        error_code="invalid_share_text",
        error_message="请粘贴抖音博主主页链接；这个链接不是博主主页",
    )
    message = message_for_user(job, analysis_mode="provider")
    assert message.startswith("请粘贴抖音博主主页链接")
    assert "导入博主" in message
    assert "重新粘贴" in message


def test_creator_import_failure_copy_matches_the_retry_action() -> None:
    short_link = _job(
        JobStatus.FAILED,
        kind="creator_import",
        error_code="invalid_share_text",
        error_message="无法解析抖音短链",
    )
    message = message_for_user(short_link, analysis_mode="gateway")
    assert message == "无法解析抖音短链 可以重试。"
    assert "换一条博主主页链接" not in message
    assert retryable(short_link) is True
    assert next_action_for(short_link, analysis_mode="gateway")["code"] == "retry"

    already_says_retry = _job(
        JobStatus.FAILED,
        kind="creator_import",
        error_code="invalid_share_text",
        error_message="无法解析抖音短链，请重试",
    )
    assert (
        message_for_user(already_says_retry, analysis_mode="gateway")
        == "无法解析抖音短链，请重试"
    )
    assert next_action_for(already_says_retry, analysis_mode="gateway")["code"] == "retry"

    for text in (
        "短链已解析，但没有得到抖音作品 ID",
        "抖音短链重定向次数过多",
        "短链重定向中的作品 ID 不一致",
    ):
        stuck = _job(
            JobStatus.FAILED,
            kind="creator_import",
            error_code="invalid_share_text",
            error_message=text,
        )
        assert message_for_user(stuck, analysis_mode="gateway") == text
        assert "可以重试" not in message_for_user(stuck, analysis_mode="gateway")
        assert retryable(stuck) is False
        presented = present_job(stuck, analysis_mode="gateway")
        assert presented["retryable"] is False
        assert presented["next_action"] is None

    for kind in ("capture", "collection_import", "favorites_import"):
        other_kind = _job(
            JobStatus.FAILED,
            kind=kind,
            error_code="invalid_share_text",
            error_message="短链已解析，但没有得到抖音作品 ID",
        )
        assert retryable(other_kind) is False
        assert next_action_for(other_kind, analysis_mode="gateway") is None
        assert present_job(other_kind, analysis_mode="gateway")["retryable"] is False
    transient = _job(
        JobStatus.FAILED,
        kind="capture",
        error_code="invalid_share_text",
        error_message="无法解析抖音短链",
    )
    assert retryable(transient) is True
    assert next_action_for(transient, analysis_mode="gateway")["code"] == "retry"

    daily = _job(
        JobStatus.FAILED,
        kind="creator_import",
        error_code="invalid_share_text",
        error_message="无法解析抖音短链",
        artifacts={"creator_action": "daily_report"},
    )
    assert message_for_user(daily, analysis_mode="gateway") == "无法解析抖音短链"

    for text in (
        "请粘贴抖音博主主页链接；这个链接不是博主主页",
        "请粘贴抖音博主主页链接，或 v.douyin.com 短链",
        "分享文本中没有找到有效的抖音链接",
    ):
        wrong = _job(
            JobStatus.FAILED,
            kind="creator_import",
            error_code="invalid_share_text",
            error_message=text,
        )
        assert message_for_user(wrong, analysis_mode="gateway") == (
            f"{text} 下一步：换一条博主主页链接，或到「导入博主」重新粘贴。"
        )
        assert "可以重试" not in message_for_user(wrong, analysis_mode="gateway")
        assert retryable(wrong) is True
        assert next_action_for(wrong, analysis_mode="gateway")["code"] == "retry"

    daily_stuck = _job(
        JobStatus.FAILED,
        kind="creator_import",
        error_code="invalid_share_text",
        error_message="抖音短链重定向次数过多",
        artifacts={"creator_action": "daily_report"},
    )
    assert message_for_user(daily_stuck, analysis_mode="gateway") == "抖音短链重定向次数过多"
    assert next_action_for(daily_stuck, analysis_mode="gateway")["code"] == "retry"

    network = _job(
        JobStatus.FAILED,
        kind="creator_import",
        error_code="internal_error",
        error_message="ConnectTimeout: timed out",
    )
    assert (
        message_for_user(network, analysis_mode="gateway")
        == "ConnectTimeout: timed out 可以重试。"
    )

    scan = _job(
        JobStatus.FAILED,
        kind="creator_import",
        error_code="creator_scan_network",
        error_message="读取博主主页时网络连接中断",
    )
    assert (
        message_for_user(scan, analysis_mode="gateway")
        == "读取博主主页时网络连接中断 可以重试。"
    )

    unavailable = _job(
        JobStatus.FAILED,
        kind="creator_import",
        error_code="video_unavailable",
        error_message="无法从该作品识别稳定的博主主页",
    )
    assert (
        message_for_user(unavailable, analysis_mode="gateway")
        == "无法从该作品识别稳定的博主主页"
    )

    other = _job(
        JobStatus.FAILED,
        kind="creator_import",
        error_code="internal_error",
        error_message="数据库写入失败",
    )
    assert message_for_user(other, analysis_mode="gateway") == "数据库写入失败"
    assert next_action_for(other, analysis_mode="gateway")["code"] == "retry"

    database_down = _job(
        JobStatus.FAILED,
        kind="creator_import",
        error_code="internal_error",
        error_message="数据库连接失败",
    )
    assert message_for_user(database_down, analysis_mode="gateway") == "数据库连接失败"
    assert "可以重试" not in message_for_user(database_down, analysis_mode="gateway")
    english_database = _job(
        JobStatus.FAILED,
        kind="creator_import",
        error_code="internal_error",
        error_message="Database connection failed",
    )
    assert (
        message_for_user(english_database, analysis_mode="gateway")
        == "Database connection failed"
    )

    for text in ("连接超时", "连接被重置", "网络不可达", "Connection reset by peer"):
        transient = _job(
            JobStatus.FAILED,
            kind="creator_import",
            error_code="internal_error",
            error_message=text,
        )
        assert message_for_user(transient, analysis_mode="gateway") == f"{text} 可以重试。"
