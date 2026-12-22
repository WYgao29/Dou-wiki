from __future__ import annotations

import logging
import sqlite3
from contextlib import contextmanager

import httpx
import pytest

from douyin_wiki.errors import JobStateError
from douyin_wiki.models import (
    AuthCheckResult,
    CaptureOptions,
    CaptureRequest,
    GatewayContext,
    InspirationInput,
    JobStatus,
    ReviewIssue,
)
from douyin_wiki.webapp.app import WEB_VERSION, create_app
from tests.conftest import FakeDownloader
from tests.support.web import _web_fixture, local_client
from tests.test_creator import inventory_result

NEW_CAPTURE_ENDPOINTS = [
    ("/api/captures", {"share_text": "https://www.douyin.com/video/7672717300746907078"}),
    ("/api/creators/inventory", {"source_text": "https://www.douyin.com/user/MS4wLjABAAAA_test"}),
    ("/api/favorites/imports", {"folder_ids": ["folder-1"]}),
    (
        "/api/collections/inventory",
        {"source_text": "https://www.douyin.com/collection/7672717300746907078"},
    ),
    ("/api/creators/missing/sync", {}),
    ("/api/creators/missing/import-skipped", {}),
]


@pytest.mark.parametrize(("path", "old_payload"), NEW_CAPTURE_ENDPOINTS)
@pytest.mark.parametrize("payload_kind", ["old", "empty", "missing"])
def test_web_new_capture_endpoints_are_gone_without_creating_jobs(
    tmp_path, monkeypatch, path, old_payload, payload_kind
):
    config, service = _web_fixture(tmp_path)
    service.downloader = FakeDownloader()

    def forbidden(*args, **kwargs):
        pytest.fail("停用的新建入口不应查询实体、解析链接或启动任务")

    for name in (
        "capture_douyin",
        "capture_douyin_creator",
        "capture_douyin_collection",
        "sync_creator",
        "import_creator_skipped_works",
        "get_creator",
    ):
        if hasattr(service, name):
            monkeypatch.setattr(service, name, forbidden)
    monkeypatch.setattr(service.favorites, "start", forbidden)

    async def forbidden_http(*args, **kwargs):
        pytest.fail("停用的新建入口不应访问外部网络")

    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden_http)
    before = {job.id for job in service.database.list_jobs()}
    application = create_app(config, service=service, start_watcher=False)
    with local_client(application) as client:
        arguments = (
            {}
            if payload_kind == "missing"
            else {"json": old_payload if payload_kind == "old" else {}}
        )
        response = client.post(path, **arguments)
    assert response.status_code == 410
    assert "Agent" in response.json()["detail"]
    assert {job.id for job in service.database.list_jobs()} == before
    assert service.downloader.calls == 0


@pytest.mark.parametrize(("suffix", "read", "error_type"), [
    ("", "get_creator", sqlite3.OperationalError),
    ("/works", "get_creator", JobStateError),
    ("/works", "list_creator_works", sqlite3.OperationalError),
])
def test_creator_api_distinguishes_missing_from_read_failure(
    tmp_path, monkeypatch, caplog, suffix, read, error_type,
):
    config, service = _web_fixture(tmp_path)
    creator = service.database.upsert_creator(
        inventory_result().profile, creator_id="existing", folder_path="creators/existing",
    )
    path = f"/api/creators/{creator.id}{suffix}"
    error = error_type("internal read failed")

    def fail(_creator_id):
        raise error

    app = create_app(config, service=service, start_watcher=False)
    with local_client(app, raise_server_exceptions=False) as client:
        missing = client.get(f"/api/creators/missing{suffix}")
        assert missing.status_code == 404
        assert missing.json()["detail"] == "博主不存在"
        assert client.get(path).status_code == 200
        monkeypatch.setattr(service, read, fail)
        failed = client.get(path)

    assert failed.status_code == 500
    assert "博主不存在" not in failed.text
    assert any(
        record.levelno >= logging.ERROR
        and record.exc_info
        and record.exc_info[1] is error
        and creator.id in record.getMessage()
        for record in caplog.records
    )


def test_model_health_is_disabled_without_provider_requests(tmp_path, monkeypatch):
    config, service = _web_fixture(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("停用的模型健康检查不应请求网络")

    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        response = client.get("/api/system/model-health")
    assert response.status_code == 410
    assert "已停用" in response.json()["detail"]


def test_evidence_audit_is_available_in_job_detail_only(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    audit = [{"kind": "knowledge_atom", "id": "a1", "reason": "引文无法定位"}]
    service.database.update_job(job.id, artifacts={"analysis_evidence_audit": audit})
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        detail = client.get(f"/api/jobs/{job.id}").json()
        listing = client.get("/api/jobs").json()
    assert detail["analysis_evidence_audit"] == audit
    assert all("analysis_evidence_audit" not in item for item in listing["items"])


def test_media_provenance_is_available_in_job_detail(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    provenance = {"asr": {"provider": "sensevoice", "model": "iic/SenseVoiceSmall"}}
    service.database.update_job(job.id, artifacts={"media_provenance": provenance})
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        detail = client.get(f"/api/jobs/{job.id}").json()
    assert detail["media_provenance"] == provenance


def test_qwen_health_label_and_full_provenance(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    config.media.asr_provider = "qwen3"
    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    provenance = {
        "asr": {
            "provider": "qwen3",
            "revision": "a" * 40,
            "alignment_revision": "b" * 40,
            "timestamp_kind": "forced-alignment",
        }
    }
    service.database.update_job(job.id, artifacts={"media_provenance": provenance})
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        assert client.get("/api/system/health").json()["media"]["asr_label"] == "Qwen3-ASR"
        assert client.get(f"/api/jobs/{job.id}").json()["media_provenance"] == provenance


class FakeAuthDownloader:
    def __init__(
        self, state: str = "needs_login", *, ok: bool = False, verified: bool = False
    ) -> None:
        self.state = state
        self.ok = ok
        self.verified = verified
        self.authenticate_calls = 0

    async def check_auth(self, *, video_url: str | None = None) -> AuthCheckResult:
        return AuthCheckResult(
            scope="video",
            state=self.state,  # type: ignore[arg-type]
            ok=self.ok,
            server_verified=self.verified,
            cookie_source="browser cookie store",
            message="fake video auth",
        )

    async def authenticate(self) -> AuthCheckResult:
        self.authenticate_calls += 1
        self.state = "ready"
        self.ok = True
        self.verified = True
        return await self.check_auth()


class FakeDouyinAuth:
    def __init__(self, *, ok: bool = False) -> None:
        self.ok = ok
        self.authenticate_calls = 0

    async def check_auth(self) -> AuthCheckResult:
        return AuthCheckResult(
            scope="image_note",
            state="ready" if self.ok else "needs_login",
            ok=self.ok,
            server_verified=self.ok,
            cookie_source="dedicated-profile",
            message="fake douyin auth",
        )

    async def authenticate(self, *, timeout_seconds: int = 600) -> None:
        self.authenticate_calls += 1
        self.ok = True


def test_capture_options_persist_and_open_job_detail(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        job = service.capture_douyin(
            "https://v.douyin.com/uvHsRpXIn8s/",
            inspirations=[
                InspirationInput(
                    text="用来筛选信息源", quote="一手证据", start_ms=1000, end_ms=2000
                )
            ],
            options=CaptureOptions(retention="keep", allow_long=True, approve_cloud_analysis=True),
        )
        job_id = job.id
        detail = client.get(f"/api/jobs/{job_id}").json()
        assert detail["options"]["allow_long"] is True
        assert detail["options"]["approve_cloud_analysis"] is True
        assert detail["options"]["retention"] == "keep"
        assert detail["inspirations"][0]["text"] == "用来筛选信息源"
        assert detail["stage"] == "prepare"
        dumped = str(detail).lower()
        assert "sk-" not in dumped and "password" not in dumped
        page = client.get(f"/jobs/{job_id}")
        assert page.status_code == 200
        assert "任务中心" in page.text or "任务详情" in page.text


def test_job_list_filters_user_action_and_keeps_compat_fields(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    queued = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    failed = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    service.database.update_job(
        failed.id,
        status=JobStatus.FAILED,
        error_message="模拟失败",
        unlock=True,
    )
    waiting = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    service.database.update_job(
        waiting.id,
        status=JobStatus.WAITING_CONFIRMATION,
        unlock=True,
    )
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        listing = client.get("/api/jobs").json()
        assert listing["total"] >= 3
        assert listing["items"][0]["state_label"]
        waiting_list = client.get("/api/jobs", params={"requires_user_action": True}).json()
        ids = {item["id"] for item in waiting_list["items"]}
        assert waiting.id in ids
        assert failed.id in ids
        assert queued.id not in ids
        detail = client.get(f"/api/jobs/{waiting.id}").json()
        assert detail["next_action"]["code"] == "approve_long_video"
        approved = client.post(f"/api/jobs/{waiting.id}/approve")
        assert approved.status_code == 202
        assert approved.json()["status"] == "queued"


def test_job_center_lists_parents_with_names_and_can_dismiss_failures(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    parent = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/user/abc"),
        kind="creator_import",
        status=JobStatus.NEEDS_SELECTION,
        progress=0.5,
    )
    service.database.update_job(parent.id, result={"creator_name": "叫我舒老师"}, unlock=True)
    child = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/video/1"),
        artifacts={"creator_context": {"parent_job_id": parent.id, "id": "c1", "work_id": "w1"}},
    )
    warned = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    service.database.update_job(
        warned.id,
        status=JobStatus.COMPLETED_WITH_WARNINGS,
        progress=1,
        result={"warnings": ["有一条提示"], "summary": "完成摘要"},
        unlock=True,
    )
    failed = service.database.create_job(
        CaptureRequest(share_text="not-a-creator"),
        kind="creator_import",
        status=JobStatus.FAILED,
    )
    service.database.update_job(failed.id, error_message="无法解析", unlock=True)
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        listing = client.get("/api/jobs").json()
        ids = {item["id"] for item in listing["items"]}
        assert parent.id in ids
        assert child.id not in ids
        titled = next(item for item in listing["items"] if item["id"] == parent.id)
        assert titled["display_title"] == "博主批量 · 叫我舒老师"
        unnamed = next(item for item in listing["items"] if item["id"] == failed.id)
        assert unnamed["display_title"] == "博主批量 · 链接未能识别博主"
        completed = client.get("/api/jobs", params={"status": "completed"}).json()
        assert warned.id in {item["id"] for item in completed["items"]}
        exact = client.get("/api/jobs", params={"status": "completed_with_warnings"}).json()
        assert {item["id"] for item in exact["items"]} == {warned.id}
        visible_children = client.get("/api/jobs", params={"parents_only": False}).json()
        assert child.id in {item["id"] for item in visible_children["items"]}
        dismissed = client.post(f"/api/jobs/{failed.id}/dismiss")
        assert dismissed.status_code == 200
        assert dismissed.json()["dismissed"] is True
        assert dismissed.json()["requires_user_action"] is False
        waiting = client.get("/api/jobs", params={"requires_user_action": True}).json()
        waiting_ids = {item["id"] for item in waiting["items"]}
        assert parent.id in waiting_ids
        assert failed.id not in waiting_ids
        assert client.post(f"/api/jobs/{parent.id}/dismiss").status_code == 409
        retried = client.post(f"/api/jobs/{failed.id}/retry")
        assert retried.status_code == 202
        assert retried.json()["status"] == "queued"
        assert retried.json()["dismissed"] is False
        scripts = {
            name: client.get(f"/static/{name}?v={WEB_VERSION}").text
            for name in ("jobs.js", "imports-creators.js", "imports-favorites.js", "shared.js")
        }
    assert 'split("?")' in scripts["imports-creators.js"]
    assert 'split("?")' in scripts["imports-favorites.js"]
    assert 'split("?")' in scripts["shared.js"]
    assert "等待你" in scripts["jobs.js"]
    assert "不再提醒" in scripts["jobs.js"]
    assert "display_title" in scripts["jobs.js"]
    assert 'rest: "其他任务"' in scripts["jobs.js"]
    assert "已忽略" in scripts["jobs.js"]


def test_failed_child_is_actionable_and_live_photo_cannot_be_retried(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    parent = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/user/batch"),
        kind="creator_import",
        status=JobStatus.COMPLETED_WITH_WARNINGS,
        progress=1,
    )
    child = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/video/1"),
        status=JobStatus.FAILED,
        progress=0.15,
        artifacts={"creator_context": {"parent_job_id": parent.id, "id": "c1", "work_id": "w1"}},
    )
    service.database.update_job(
        child.id,
        error_code="live_photo_unsupported",
        error_message="检测到 Live Photo，当前版本暂不支持动态内容",
        unlock=True,
    )
    service.database.update_job(
        parent.id,
        result={
            "warnings": [],
            "child_job_ids": [child.id],
            "child_status_counts": {"completed": 39, "failed": 1},
            "creator_name": "咕咕",
        },
        unlock=True,
    )
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        listing = client.get("/api/jobs").json()
        ids = {item["id"] for item in listing["items"]}
        assert parent.id in ids
        assert child.id not in ids
        waiting = client.get("/api/jobs", params={"requires_user_action": True}).json()
        assert {item["id"] for item in waiting["items"]} == {child.id}
        failed = client.get("/api/jobs", params={"status": "failed"}).json()
        assert child.id in {item["id"] for item in failed["items"]}
        overview = client.get("/api/overview").json()
        assert overview["jobs"]["requires_user_action"] == 1
        assert overview["jobs"]["requires_user_action_visible"] == 0
        assert overview["jobs"]["failed"] >= 1
        own = service.database.create_job(
            CaptureRequest(share_text="https://www.douyin.com/video/2"),
            status=JobStatus.FAILED,
        )
        overview = client.get("/api/overview").json()
        assert overview["jobs"]["requires_user_action"] == 2
        assert overview["jobs"]["requires_user_action_visible"] == 1
        default_ids = {item["id"] for item in client.get("/api/jobs").json()["items"]}
        assert own.id in default_ids
        assert child.id not in default_ids
        waiting_ids = {
            item["id"]
            for item in client.get("/api/jobs", params={"requires_user_action": True}).json()[
                "items"
            ]
        }
        assert {own.id, child.id} <= waiting_ids
        app_js = client.get(f"/static/app.js?v={WEB_VERSION}").text
        assert "requires_user_action_visible" in app_js
        detail = client.get(f"/api/jobs/{child.id}").json()
        assert detail["retryable"] is False
        assert detail["next_action"] is None
        assert detail["stage"] == "done"
        assert detail["stage_label"] == "完成"
        assert detail["progress"] == 0.15
        assert detail["requires_user_action"] is True
        rejected = client.post(f"/api/jobs/{child.id}/retry")
        assert rejected.status_code == 409
        assert "Live Photo" in rejected.json()["detail"]
        parent_row = next(item for item in listing["items"] if item["id"] == parent.id)
        assert parent_row["status"] == "completed_with_warnings"
        assert parent_row["state_label"] == "完成 · 有失败"
        parent_detail = client.get(f"/api/jobs/{parent.id}").json()
        assert parent_detail["status"] == "completed_with_warnings"
        assert parent_detail["state_label"] == "完成 · 有失败"
        assert parent_detail["message_for_user"] == "已结束，但有 1 个子任务失败。"
        assert detail["status"] == "failed"
        assert detail["state_label"] == "失败"
        jobs_js = client.get(f"/static/jobs.js?v={WEB_VERSION}").text
        assert "有 ${failedChildren} 个子任务失败" in jobs_js
        assert 'job.status === "failed" && job.stage === "done"' in jobs_js
        assert "已失败" in jobs_js
        assert "失败需处理" in jobs_js


def test_web_job_list_pages_in_sql_without_loading_every_row(tmp_path, monkeypatch) -> None:
    config, service = _web_fixture(tmp_path)
    original = service.list_jobs

    def list_jobs(*args, **kwargs):
        limit = kwargs["limit"] if "limit" in kwargs else (args[1] if len(args) > 1 else 50)
        if limit is None:
            raise AssertionError("网页任务列表不应再一次装入全部任务")
        return original(*args, **kwargs)

    monkeypatch.setattr(service, "list_jobs", list_jobs)

    def make(stamp: str, **kwargs):
        share_text = kwargs.pop("share_text")
        job = service.database.create_job(CaptureRequest(share_text=share_text), **kwargs)
        with service.database.connect() as conn:
            conn.execute(
                "UPDATE jobs_v17 SET created_at=?, updated_at=? WHERE id=?",
                (stamp, stamp, job.id),
            )
        return job.id

    deleted = make(
        "2026-03-01T00:00:10+00:00",
        share_text="https://www.douyin.com/video/deleted",
        status=JobStatus.FAILED,
        artifacts={"user_deleted": True},
    )
    blank_parent = make(
        "2026-03-01T00:00:09+00:00",
        share_text="https://www.douyin.com/video/blank-parent",
        status=JobStatus.COMPLETED,
        progress=1,
        artifacts={"creator_context": {"parent_job_id": "", "id": "c0", "work_id": "w0"}},
    )
    owner = make(
        "2026-03-01T00:00:08+00:00",
        share_text="https://www.douyin.com/video/owner",
        status=JobStatus.DOWNLOADING,
        progress=0.4,
    )
    follower = make(
        "2026-03-01T00:00:07+00:00",
        share_text="https://www.douyin.com/video/follower",
        status=JobStatus.MONITORING,
        artifacts={"shared_capture_job_id": owner},
    )
    service.database.update_job(
        follower,
        result={"shared_capture_job_id": owner, "shared_job_status": "queued"},
        unlock=True,
    )
    with service.database.connect() as conn:
        conn.execute(
            "UPDATE jobs_v17 SET created_at=?, updated_at=? WHERE id=?",
            ("2026-03-01T00:00:07+00:00", "2026-03-01T00:00:07+00:00", follower),
        )
    active = make(
        "2026-03-01T00:00:06+00:00",
        share_text="https://www.douyin.com/user/active",
        kind="creator_import",
        status=JobStatus.ANALYZING,
    )
    completed = make(
        "2026-03-01T00:00:05+00:00",
        share_text="https://www.douyin.com/user/done",
        kind="creator_import",
        status=JobStatus.COMPLETED,
        progress=1,
    )
    warned = make(
        "2026-03-01T00:00:04+00:00",
        share_text="https://www.douyin.com/user/warned",
        kind="creator_import",
        status=JobStatus.COMPLETED_WITH_WARNINGS,
        progress=1,
    )
    dismissed = make(
        "2026-03-01T00:00:03+00:00",
        share_text="https://www.douyin.com/user/dismissed",
        kind="creator_import",
        status=JobStatus.FAILED,
        artifacts={"user_dismissed": True},
    )
    extra = make(
        "2026-03-01T00:00:02+00:00",
        share_text="https://www.douyin.com/video/extra",
        status=JobStatus.COMPLETED,
        progress=1,
    )
    failed_child = make(
        "2026-03-01T00:00:01+00:00",
        share_text="https://www.douyin.com/video/failed-child",
        status=JobStatus.FAILED,
        artifacts={"creator_context": {"parent_job_id": completed, "id": "c1", "work_id": "w1"}},
    )
    queued_child = make(
        "2026-03-01T00:00:00+00:00",
        share_text="https://www.douyin.com/video/queued-child",
        status=JobStatus.QUEUED,
        artifacts={"creator_context": {"parent_job_id": completed, "id": "c2", "work_id": "w2"}},
    )
    visible = [blank_parent, owner, follower, active, completed, warned, dismissed, extra]
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        listing = client.get("/api/jobs", params={"page": 1, "limit": 2}).json()
        assert listing["total"] == len(visible)
        assert listing["has_more"] is True
        assert listing["page"] == 1
        assert [item["id"] for item in listing["items"]] == visible[:2]
        second = client.get("/api/jobs", params={"page": 2, "limit": 2}).json()
        assert [item["id"] for item in second["items"]] == visible[2:4]
        assert second["has_more"] is True
        assert deleted not in {item["id"] for item in client.get("/api/jobs").json()["items"]}
        waiting = client.get("/api/jobs", params={"requires_user_action": True}).json()
        assert [item["id"] for item in waiting["items"]] == [failed_child]
        assert waiting["total"] == 1
        active_rows = client.get("/api/jobs", params={"status": "in_progress"}).json()
        assert [item["id"] for item in active_rows["items"]] == [owner, follower, active]
        followed = next(item for item in active_rows["items"] if item["id"] == follower)
        assert followed["status"] == "monitoring"
        assert followed["stage"] == "download"
        assert followed["progress"] == 0.4
        queued_rows = client.get(
            "/api/jobs", params={"status": "queued", "parents_only": False}
        ).json()
        assert [item["id"] for item in queued_rows["items"]] == [queued_child]
        assert client.get("/api/jobs", params={"status": "queued"}).json()["total"] == 0
        downloading = client.get("/api/jobs", params={"status": "downloading"}).json()
        assert [item["id"] for item in downloading["items"]] == [owner]
        done = client.get("/api/jobs", params={"status": "completed"}).json()
        assert [item["id"] for item in done["items"]] == [blank_parent, completed, warned, extra]
        exact = client.get("/api/jobs", params={"status": "completed_with_warnings"}).json()
        assert [item["id"] for item in exact["items"]] == [warned]
        failed_rows = client.get("/api/jobs", params={"status": "failed"}).json()
        assert [item["id"] for item in failed_rows["items"]] == [dismissed, failed_child]
        creators = client.get("/api/jobs", params={"kind": "creator_import"}).json()
        assert [item["id"] for item in creators["items"]] == [active, completed, warned, dismissed]
        everyone = client.get("/api/jobs", params={"parents_only": False, "limit": 20}).json()
        assert failed_child in {item["id"] for item in everyone["items"]}
        assert queued_child in {item["id"] for item in everyone["items"]}
        assert deleted not in {item["id"] for item in everyone["items"]}
        overview = client.get("/api/overview").json()
        assert overview["jobs"]["requires_user_action"] == 1
        assert overview["jobs"]["requires_user_action_visible"] == 0
        assert client.get("/api/jobs", params={"status": "nope"}).status_code == 422


def test_monitoring_follower_of_a_queued_executor_is_queued_not_in_progress(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    owner = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/video/queue-owner"),
        status=JobStatus.QUEUED,
    )
    follower = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/video/queue-follower"),
        status=JobStatus.MONITORING,
        artifacts={"shared_capture_job_id": owner.id},
    )
    service.database.update_job(
        follower.id,
        result={"shared_capture_job_id": owner.id, "shared_job_status": "downloading"},
        unlock=True,
    )
    busy = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/video/queue-busy"),
        status=JobStatus.ANALYZING,
    )
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        queued = client.get("/api/jobs", params={"status": "queued"}).json()
        active = client.get("/api/jobs", params={"status": "in_progress"}).json()
        everyone = client.get("/api/jobs").json()
        downloading = client.get("/api/jobs", params={"status": "downloading"}).json()
    queued_ids = {item["id"] for item in queued["items"]}
    active_ids = {item["id"] for item in active["items"]}
    everyone_ids = {item["id"] for item in everyone["items"]}
    assert queued_ids == {owner.id, follower.id}
    assert follower.id not in active_ids
    assert owner.id not in active_ids
    assert active_ids == {busy.id}
    assert {owner.id, follower.id, busy.id} <= everyone_ids
    assert downloading["items"] == []
    shown = next(item for item in queued["items"] if item["id"] == follower.id)
    assert shown["status"] == "monitoring"


def test_timeline_event_label_uses_that_events_result(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    job = service.database.create_job(
        CaptureRequest(
            share_text="https://www.douyin.com/video/timeline",
            gateway_context=GatewayContext(gateway="test", conversation_id="timeline"),
        ),
        status=JobStatus.MONITORING,
    )
    service.database.update_job(
        job.id,
        status=JobStatus.COMPLETED_WITH_WARNINGS,
        result={"warnings": ["字幕有缺口"], "child_status_counts": {"completed": 1}},
        unlock=True,
    )
    service.database.update_job(
        job.id,
        result={
            "warnings": ["字幕有缺口"],
            "child_job_ids": ["child-missing"],
            "child_status_counts": {"completed": 1, "failed": 1},
        },
        unlock=True,
    )
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        detail = client.get(f"/api/jobs/{job.id}").json()
    assert detail["state_label"] == "完成 · 有失败"
    assert [event["state_label"] for event in detail["timeline"]] == ["完成 · 有提示"]
    assert detail["timeline"][0]["result"]["child_status_counts"] == {"completed": 1}


def test_job_source_filter_includes_daily_report_and_collection(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        page = client.get("/jobs").text
    assert 'value="creator_daily_report"' in page
    assert ">博主日报</option>" in page
    assert 'value="collection_import"' in page
    assert ">合集</option>" in page


def test_library_empty_and_semantic_cap_copy(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        app_js = client.get(f"/static/app.js?v={WEB_VERSION}").text
    assert 'recentOnly ? "近 7 天没有新加入的资料" : "没有匹配的资料"' in app_js
    assert 'copy.classList.toggle("hidden", recentOnly)' in app_js
    assert 'clear.classList.toggle("hidden", recentOnly || bareFavorite)' in app_js
    assert "还没有库内收藏。打开一篇资料，点「库内收藏」，视频会永久留在本机。" in app_js
    assert '没有包含“${state.query}”的文章。请调整关键词或清除筛选。' in app_js
    assert "当前筛选条件没有匹配文章。请调整或清除筛选。" in app_js
    assert "显示前 ${items.length} 条" in app_js


def test_video_probe_url_uses_library_work_not_creator_profile(tmp_path) -> None:
    from douyin_wiki.web_operation import WebOperationService, _probe_work_url

    assert _probe_work_url("https://www.iesdouyin.com/share/user/MS4wLjABAAAAexample") is None
    assert (
        _probe_work_url("打开 https://www.douyin.com/video/7672717300746907078 。")
        == "https://www.douyin.com/video/7672717300746907078"
    )
    config, service = _web_fixture(tmp_path)
    service.database.create_job(
        CaptureRequest(share_text="https://www.iesdouyin.com/share/user/MS4wLjABAAAAexample"),
        kind="creator_import",
    )
    assert WebOperationService(service)._video_probe_url() == "https://www.douyin.com/video/123"


def test_video_and_douyin_auth_channels_are_isolated(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    video = FakeAuthDownloader(state="needs_login")
    douyin = FakeDouyinAuth(ok=True)
    service.downloader = video
    service.image_note_downloader = douyin
    service.creator_adapter = douyin
    service.favorites.adapter = douyin
    paused = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    service.database.update_job(
        paused.id,
        status=JobStatus.NEEDS_AUTH,
        result={"auth_scope": "video"},
        unlock=True,
    )
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        status = client.get("/api/auth/status", params={"refresh": "true"}).json()
        assert status["cookie_values_exposed"] is False
        assert status["channels"]["video"]["user_state"] != "authorized"
        assert status["channels"]["douyin"]["user_state"] == "authorized"
        assert "cookie" not in status["channels"]["video"]
        started = client.post(
            "/api/auth/sessions",
            json={"channel": "video", "trigger_job_id": paused.id},
        )
        assert started.status_code == 202
        session_id = started.json()["id"]
        session = {"stage": started.json()["stage"]}
        for _ in range(30):
            session = client.get(f"/api/auth/sessions/{session_id}").json()
            if session["stage"] in {"succeeded", "failed", "timeout"}:
                break
        assert session["channel"] == "video"
        assert session["stage"] == "succeeded"
        assert video.authenticate_calls >= 1
        retried = client.get(f"/api/jobs/{paused.id}").json()
        assert retried["status"] == "queued"


def test_maintenance_and_rebuild_do_nothing_until_confirmed(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        preview = client.post("/api/system/maintenance", json={"confirmed": False}).json()
        assert preview["preview"] is True
        assert preview["executed"] is False
        rebuild = client.post("/api/system/rebuild", json={"confirmed": False}).json()
        assert rebuild["preview"] is True
        assert rebuild["executed"] is False
        assert config.database_path.exists()
        health = client.get("/api/system/health").json()
        assert health["web"]["running"] is True
        assert "127.0.0.1" in health["web"]["bind"]


def test_delete_import_history_keeps_entries(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    parent = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/user/self?showTab=favorite_collection"),
        kind="favorites_import",
        artifacts={"favorites_options": {"directory_only": False}},
        status=JobStatus.COMPLETED,
        progress=1,
    )
    with service.database.connect() as conn:
        conn.execute(
            "INSERT INTO favorites_runs_v17(parent_id, options_json, confirmed) VALUES (?,?,1)",
            (parent.id, '{"folder_ids": null, "include_images": false}'),
        )
    entry_id = service.database.list_entries()[0].id
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        preview = client.request(
            "DELETE", f"/api/imports/{parent.id}", json={"confirmed": False}
        ).json()
        assert preview["preview"] is True
        assert "已入库知识资料" in preview["will_keep"]
        deleted = client.request(
            "DELETE", f"/api/imports/{parent.id}", json={"confirmed": True}
        ).json()
        assert deleted["executed"] is True
        assert client.get(f"/api/jobs/{parent.id}").status_code == 404
        assert client.get(f"/api/articles/{entry_id}").status_code == 200


def test_delete_import_history_rejects_a_status_change(tmp_path, monkeypatch) -> None:
    config, service = _web_fixture(tmp_path)
    parent = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/user/abc"),
        kind="creator_import",
        status=JobStatus.FAILED,
        progress=1,
    )
    original = service.get_job

    def get_job(job_id):
        job = original(job_id)
        if job_id == parent.id and job.status == JobStatus.FAILED:
            service.database.update_job(job_id, status=JobStatus.QUEUED, progress=0)
        return job

    monkeypatch.setattr(service, "get_job", get_job)
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        response = client.request(
            "DELETE", f"/api/imports/{parent.id}", json={"confirmed": True}
        )
    assert response.status_code == 409
    assert service.database.get_job(parent.id).status == JobStatus.QUEUED


def test_idle_import_batch_rolls_back_when_a_later_row_conflicts(tmp_path, monkeypatch) -> None:
    """A mid-batch conflict restores rows already deleted in the same transaction."""
    config, service = _web_fixture(tmp_path)
    stamps = {
        "head": "2026-04-03T00:00:00+00:00",
        "conflict": "2026-04-02T00:00:00+00:00",
        "tail": "2026-04-01T00:00:00+00:00",
    }

    def make(name: str):
        job = service.database.create_job(
            CaptureRequest(
                share_text=(
                    "https://www.douyin.com/user/self?showTab=favorite_collection"
                    f"&batch={name}"
                )
            ),
            kind="favorites_import",
            status=JobStatus.FAILED,
            progress=1,
        )
        with service.database.connect() as conn:
            conn.execute(
                "UPDATE jobs_v17 SET created_at=?, updated_at=? WHERE id=?",
                (stamps[name], stamps[name], job.id),
            )
            conn.execute(
                "INSERT INTO favorites_runs_v17(parent_id, options_json, confirmed) VALUES (?,?,0)",
                (job.id, "{}"),
            )
            conn.execute(
                """INSERT INTO favorites_items_v17
                   (parent_id, work_id, position, data_json, selected)
                   VALUES (?,?,?,?,1)""",
                (job.id, f"work-{name}", 0, "{}"),
            )
        return job.id

    head, conflict, tail = make("head"), make("conflict"), make("tail")
    assert service.favorites.store.parent_ids() == [head, conflict, tail]
    statements: list[str] = []
    original_connect = service.database.connect

    @contextmanager
    def tracing_connect():
        with original_connect() as conn:
            conn.set_trace_callback(statements.append)
            yield conn

    original_get = service.database.get_job

    def get_job(job_id):
        job = original_get(job_id)
        if job_id == conflict:
            with original_connect() as conn:
                conn.execute(
                    "UPDATE jobs_v17 SET updated_at=? WHERE id=?",
                    ("1999-01-01T00:00:00+00:00", job_id),
                )
        return job

    monkeypatch.setattr(service.database, "connect", tracing_connect)
    monkeypatch.setattr(service.database, "get_job", get_job)
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        response = client.post("/api/favorites/cache/clear", json={"confirmed": True})
    assert response.status_code == 409
    assert "任务状态已改变" in response.json()["detail"]
    begin_at = max(
        index for index, item in enumerate(statements) if item.strip().upper() == "BEGIN IMMEDIATE"
    )
    transaction = statements[begin_at:]
    job_deletes = [
        item
        for item in transaction
        if item.lstrip().upper().startswith("DELETE FROM JOBS")
    ]
    assert transaction[-1] == "ROLLBACK"
    assert job_deletes and {head} == {
        item.split("id='", 1)[1].split("'", 1)[0] for item in job_deletes
    }
    assert all(conflict not in item and tail not in item for item in job_deletes)
    with original_connect() as conn:
        rows = conn.execute(
            "SELECT id, status, updated_at FROM"
            " jobs_v17 WHERE id IN (?,?,?) ORDER BY created_at DESC",
            (head, conflict, tail),
        ).fetchall()
        items = conn.execute(
            "SELECT parent_id, work_id FROM favorites_items_v17 ORDER BY parent_id"
        ).fetchall()
    assert [(row["id"], row["status"], row["updated_at"]) for row in rows] == [
        (head, "failed", stamps["head"]),
        (conflict, "failed", "1999-01-01T00:00:00+00:00"),
        (tail, "failed", stamps["tail"]),
    ]
    assert {(row["parent_id"], row["work_id"]) for row in items} == {
        (head, "work-head"),
        (conflict, "work-conflict"),
        (tail, "work-tail"),
    }


def test_clear_favorites_cache_rejects_confirmation_without_a_new_timestamp(
    tmp_path, monkeypatch
) -> None:
    config, service = _web_fixture(tmp_path)
    parent = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/user/self?showTab=favorite_collection"),
        kind="favorites_import",
        status=JobStatus.FAILED,
        progress=1,
    )
    with service.database.connect() as conn:
        conn.execute(
            "INSERT INTO favorites_runs_v17(parent_id, options_json, confirmed) VALUES (?,?,0)",
            (parent.id, "{}"),
        )
    original = service.favorites.store.load

    def load(job_id):
        run = original(job_id)
        if job_id == parent.id and not run["confirmed"]:
            with service.database.connect() as conn:
                conn.execute(
                    "UPDATE favorites_runs_v17 SET confirmed=1 WHERE parent_id=?", (job_id,)
                )
        return run

    monkeypatch.setattr(service.favorites.store, "load", load)
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        response = client.post("/api/favorites/cache/clear", json={"confirmed": True})
    assert response.status_code == 409
    assert service.database.get_job(parent.id).id == parent.id
    with service.database.connect() as conn:
        confirmed = conn.execute(
            "SELECT confirmed FROM favorites_runs_v17 WHERE parent_id=?", (parent.id,)
        ).fetchone()["confirmed"]
    assert confirmed == 1


def test_review_and_gateway_payloads(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    job = service.capture_douyin(
        "https://v.douyin.com/uvHsRpXIn8s/",
        inspirations=[InspirationInput(text="核对疑点")],
    )
    service.database.replace_review_issues(
        job.id,
        [
            ReviewIssue(
                id="iss-1",
                start_ms=1000,
                end_ms=2000,
                raw_text="10号会打5折。",
                reason="低置信",
            )
        ],
    )
    service.database.update_job(job.id, status=JobStatus.NEEDS_REVIEW, unlock=True)
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        review = client.get(f"/api/jobs/{job.id}/review").json()
        assert review["issues"][0]["id"] == "iss-1"
        rejected = client.post(f"/api/jobs/{job.id}/review", json={"resolutions": {"other": "x"}})
        assert rejected.status_code == 409
        accepted = client.post(f"/api/jobs/{job.id}/review", json={"accept_uncertain": True})
        assert accepted.status_code == 202


def test_spa_routes_and_same_origin_still_enforced(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        for path in (
            "/imports",
            "/imports/single",
            "/imports/creators",
            "/imports/favorites",
            "/jobs",
            "/settings/auth",
            "/settings/system",
        ):
            page = client.get(path)
            assert page.status_code == 200
            assert "shared.js" in page.text
            assert "cdn." not in page.text
        system = client.get("/settings/system")
        assert "清理过期媒体" in system.text
        assert "system-overview" in system.text
        assert "运行检查" in system.text
        blocked = client.post(
            "/api/auth/sessions",
            json={"channel": "video"},
            headers={"origin": "http://evil.example"},
        )
        assert blocked.status_code == 403


def test_worker_heartbeat_and_reload_request(service) -> None:
    from douyin_wiki.worker import Worker

    worker = Worker(service)
    worker._heartbeat()
    heartbeat = service.database.get_worker_heartbeat()
    assert heartbeat["worker_id"] == worker.worker_id
    service.database.request_worker_reload()
    assert worker.reload_requested()


def test_in_progress_filter_child_warnings_and_settings_aliases(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    running = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    service.database.update_job(running.id, status=JobStatus.ANALYZING, unlock=True)
    queued = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    selecting = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/user/abc"),
        kind="creator_import",
        status=JobStatus.NEEDS_SELECTION,
    )
    gateway = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    service.database.update_job(gateway.id, status=JobStatus.AWAITING_AGENT_ANALYSIS, unlock=True)
    failed = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    service.database.update_job(
        failed.id, status=JobStatus.FAILED, error_message="模拟失败", unlock=True
    )
    child = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/video/1"),
        status=JobStatus.COMPLETED_WITH_WARNINGS,
        progress=1,
    )
    service.database.update_job(
        child.id,
        result={"warnings": ["字幕有缺口"], "entry_id": "entry-child-1"},
        unlock=True,
    )
    parent = service.database.create_job(
        CaptureRequest(share_text="https://www.douyin.com/user/batch"),
        kind="creator_import",
        status=JobStatus.COMPLETED_WITH_WARNINGS,
        progress=1,
    )
    service.database.update_job(
        parent.id,
        result={"warnings": [], "child_job_ids": [child.id], "creator_name": "批次博主"},
        unlock=True,
    )
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        active = client.get("/api/jobs", params={"status": "in_progress"}).json()
        active_ids = {item["id"] for item in active["items"]}
        assert running.id in active_ids
        assert queued.id not in active_ids
        queued_only = client.get("/api/jobs", params={"status": "queued"}).json()
        assert queued.id in {item["id"] for item in queued_only["items"]}
        assert running.id not in {item["id"] for item in queued_only["items"]}
        assert selecting.id not in active_ids
        assert gateway.id not in active_ids
        assert failed.id not in active_ids
        assert parent.id not in active_ids
        chinese = client.get("/api/jobs", params={"status": "进行中"}).json()
        assert {item["id"] for item in chinese["items"]} == active_ids
        listed = next(
            item for item in client.get("/api/jobs").json()["items"] if item["id"] == parent.id
        )
        assert listed["next_action"]["code"] == "view_children"
        assert listed["requires_user_action"] is False
        detail = client.get(f"/api/jobs/{parent.id}").json()
        assert "字幕有缺口" in detail["result"]["warnings"]
        assert detail["result"]["warnings_from_children"] is True
        assert detail["imported_entry_ids"] == ["entry-child-1"]
        overview = client.get("/api/overview").json()
        assert overview["jobs"]["requires_user_action"] >= 2
        health = client.get("/api/system/health").json()
        assert health["web"]["version"] == WEB_VERSION
        assert health["web"]["version"] != "0.2.0"
        assert health["media"]["asr_label"] == "Qwen3-ASR"
        assert "RapidOCR" in health["media"]["ocr_label"]
        auth = client.get("/auth", follow_redirects=False)
        assert auth.status_code == 307
        assert auth.headers["location"].endswith("/settings/auth")
        settings = client.get("/settings")
        assert settings.status_code == 200
        assert 'id="settings-view"' in settings.text
        assert "共用模型" not in settings.text
        assert "导入分析" in settings.text
        creators = client.get("/static/imports-creators.js?v=" + WEB_VERSION).text
        assert "2500" in creators
        assert "source_kind_label" in creators
        assert "北京时间" in creators
        app_js = client.get("/static/app.js?v=" + WEB_VERSION).text
        assert "重新分析" in app_js
        assert "待办" in app_js
        assert "库内收藏" in app_js


def test_web_028_settings_health_and_favorite_copy(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        page = client.get("/")
        health = client.get("/health", follow_redirects=False)
        jobs_js = client.get(f"/static/jobs.js?v={WEB_VERSION}").text
        creators = client.get(f"/static/imports-creators.js?v={WEB_VERSION}").text
        favorites = client.get(f"/static/imports-favorites.js?v={WEB_VERSION}").text
        app_js = client.get(f"/static/app.js?v={WEB_VERSION}").text
    assert 'id="settings-nav"' in page.text
    assert 'data-route="/settings"' in page.text
    assert ">设置</span>" in page.text
    assert 'id="favorites-scan"' not in page.text
    assert 'id="favorites-history"' in page.text
    assert 'aria-label="更新收藏"' not in page.text
    assert health.status_code == 307
    assert health.headers["location"].endswith("/api/system/health")
    assert 'children.id = "job-children"' in jobs_js
    assert "viewingChildren" in jobs_js
    assert "timestamp_ms}ms" not in jobs_js
    assert "clockFromMs" in jobs_js
    assert 'if (work.entry_id) return "已入库"' in creators
    assert "抖音收藏操作失败" in favorites
    assert 'favoriteFailure("库内收藏", error)' in app_js
    assert "`${kind}操作失败`" in app_js
    assert 'setNav("settings-nav")' in app_js


def test_web_029_sidebar_keeps_settings_hub_and_paths(tmp_path) -> None:
    config, service = _web_fixture(tmp_path)
    service.downloader = FakeAuthDownloader(state="available", ok=True, verified=False)
    service.image_note_downloader = FakeDouyinAuth(ok=True)
    service.creator_adapter = service.image_note_downloader
    service.favorites.adapter = service.image_note_downloader
    app = create_app(
        config,
        config_path=tmp_path / "config.toml",
        service=service,
        start_watcher=False,
    )
    with local_client(app) as client:
        page = client.get("/")
        footer_start = page.text.index('class="sidebar-footer"')
        footer = page.text[footer_start : page.text.index("</aside>", footer_start)]
        assert footer.count("settings-nav-link") == 1
        assert 'id="settings-nav"' in footer
        assert ">设置</span>" in footer
        for removed in (
            "auth-nav",
            "analysis-nav",
            "model-nav",
            "system-nav",
            "授权状态",
            "导入分析",
            "共用模型",
            "系统设置",
        ):
            assert removed not in footer
        assert "侧栏「授权状态」" not in page.text
        assert "设置 › 授权状态" in page.text
        assert 'data-route="/settings/analysis"' in page.text
        assert "共用模型" not in page.text
        assert "去 Agent 里导入" in page.text
        for path in (
            "/settings",
            "/settings/auth",
            "/settings/analysis",
            "/settings/model",
            "/settings/system",
        ):
            expected = 404 if path == "/settings/model" else 200
            assert client.get(path).status_code == expected
        scripts = {
            name: client.get(f"/static/{name}?v={WEB_VERSION}").text
            for name in (
                "auth.js",
                "analysis-settings.js",
                "model-settings.js",
                "system-settings.js",
                "app.js",
            )
        }
        for name in ("auth.js", "analysis-settings.js", "system-settings.js"):
            assert 'setNav("settings-nav")' in scripts[name]
            for stale in ("auth-nav", "analysis-nav", "model-nav", "system-nav"):
                assert f'setNav("{stale}")' not in scripts[name]
        assert "showMissing" in scripts["model-settings.js"]
        assert 'setNav("settings-nav")' not in scripts["model-settings.js"]
        assert "设置 › 授权状态" in scripts["app.js"]
        assert "/api/settings/model" not in scripts["app.js"]
        assert "授权状态页" not in scripts["app.js"]
        assert "请到「共用模型」" not in scripts["app.js"]
        assert "/api/settings/model" not in scripts["analysis-settings.js"]
        assert "/api/system/analysis" in scripts["analysis-settings.js"]
        client.get("/api/auth/status", params={"refresh": "true"})
        overview = client.get("/api/overview").json()
        unverified = next(
            item for item in overview["alerts"] if item["code"] == "video_auth_unverified"
        )
        assert "设置 › 授权状态" in unverified["message"]
        assert unverified["actions"][0]["href"] == "/settings/auth"
        switched = client.post("/api/settings/analysis-mode", json={"mode": "gateway"})
        assert switched.status_code == 200
        assert switched.json()["mode"] == "gateway"
        assert "warning" not in switched.json()
        assert service.database.worker_reload_requested_at() is None
