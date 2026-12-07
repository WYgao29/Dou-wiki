"""A trash restore inside a capture's final publish window must not be overwritten."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from douyin_wiki.models import (
    CaptureOptions,
    CreatorProfile,
    InspirationInput,
    JobStatus,
    RetentionPolicy,
)
from douyin_wiki.operation import retryable
from douyin_wiki.service import DouyinWikiService
from douyin_wiki.worker import Worker
from tests.conftest import FakeDownloader
from tests.support.gateway import complete_gateway_job
from tests.test_image_note import make_service

VIDEO_URL = "https://v.douyin.com/uvHsRpXIn8s/"
NOTE_URL = "https://v.douyin.com/oH4K0gee_Ok/"
USER_NOTE = "用户手写的灵感：只在旧条目里"


async def _restore_during_final_publish(
    service: DouyinWikiService, url: str, **first_capture
) -> tuple[dict, str]:
    """Trash a captured entry, recapture it, and restore it right before publishing."""
    service.capture_douyin(url, **first_capture)
    first = await Worker(service).run_once()
    if first.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        first = await complete_gateway_job(service, first.id)
    entry_id = first.result["entry_id"]
    service.add_inspiration(entry_id, InspirationInput(text=USER_NOTE))
    trash = service.trash_entry(entry_id, confirmed=True)
    manifest_path = service._trash_item_dir(trash["trash_id"]) / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["entry"]["favorite"] = True
    manifest["entry"]["created_at"] = "2025-01-01T00:00:00Z"
    # Media files of the recapture would collide with the restore; keep only
    # the files that cannot exist yet so the restore succeeds in the window.
    manifest["files"] = [
        item
        for item in manifest["files"]
        if not any(part in {"assets", "images"} for part in Path(item["path"]).parts)
    ]
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    job = service.capture_douyin(url, [InspirationInput(text="这次采集的灵感")])
    paused = await Worker(service).run_once()
    assert paused.status == JobStatus.AWAITING_AGENT_ANALYSIS
    assert paused.artifacts.get("reacquire_entry_id") is None

    sharing = service.capture_sharing
    original = sharing.join_if_active
    restored: dict = {}

    def restore_after_early_read(job_id, work_id):
        # The first Worker round with a submitted analysis has already done its
        # early existence read here; restore before it reaches the final write.
        if not restored and service.database.get_job(job_id).artifacts.get("analysis"):
            restored.update(service.restore_trashed_entry(trash["trash_id"], confirmed=True))
        return original(job_id, work_id)

    sharing.join_if_active = restore_after_early_read
    done = await complete_gateway_job(service, job.id)
    assert restored["status"] == "已恢复"
    assert done.status in {JobStatus.COMPLETED, JobStatus.COMPLETED_WITH_WARNINGS}
    return done.result, entry_id


def _assert_restored_state_kept(service: DouyinWikiService, result: dict, entry_id: str):
    assert result["entry_id"] == entry_id
    assert result["reacquired"] is True
    entry = service.database.get_entry(entry_id)
    assert entry.favorite is True
    assert entry.created_at.year == 2025
    assert [item.text for item in entry.inspirations] == [USER_NOTE, "这次采集的灵感"]
    data = service.database.get_entry_data(entry_id)
    assert [item["text"] for item in data["inspirations"]] == [USER_NOTE, "这次采集的灵感"]
    for relative in (entry.raw_path, entry.source_path):
        assert (service.config.vault_path / relative).is_file()
    assert service.list_trashed_entries() == []
    return entry


@pytest.mark.asyncio
async def test_video_capture_keeps_entry_restored_during_final_publish(
    service, monkeypatch
) -> None:
    monkeypatch.setattr("douyin_wiki.service_maintenance.send2trash", lambda path: None)
    # The restored entry discards media while the recapture asks for the default.
    result, entry_id = await _restore_during_final_publish(
        service, VIDEO_URL, options=CaptureOptions(retention=RetentionPolicy.DISCARD)
    )
    entry = _assert_restored_state_kept(service, result, entry_id)
    assert entry.retention == RetentionPolicy.DISCARD
    assert entry.media_status == "removed"


@pytest.mark.asyncio
async def test_image_note_capture_keeps_entry_restored_during_final_publish(
    tmp_path: Path,
) -> None:
    service = make_service(tmp_path)
    result, entry_id = await _restore_during_final_publish(service, NOTE_URL)
    _assert_restored_state_kept(service, result, entry_id)
    data = service.database.get_entry_data(entry_id)
    assert all(
        (service.config.vault_path / path).is_file() for path in data["metadata"]["image_paths"]
    )


class CreatorAwareDownloader(FakeDownloader):
    sec_uid: str | None = None

    async def download(self, url, video_id, target_dir):
        metadata = await super().download(url, video_id, target_dir)
        return metadata.model_copy(update={"creator_sec_uid": self.sec_uid})


@pytest.mark.asyncio
async def test_restore_into_other_folder_layout_fails_retryably_without_touching_it(
    service, monkeypatch
) -> None:
    monkeypatch.setattr("douyin_wiki.service_maintenance.send2trash", lambda path: None)
    downloader = CreatorAwareDownloader()
    service.downloader = downloader
    # First capture lives in the root layout; the creator is registered later.
    service.capture_douyin(VIDEO_URL, options=CaptureOptions(retention=RetentionPolicy.DISCARD))
    first = await complete_gateway_job(service, (await Worker(service).run_once()).id)
    entry_id = first.result["entry_id"]
    service.add_inspiration(entry_id, InspirationInput(text=USER_NOTE))
    trash = service.trash_entry(entry_id, confirmed=True)
    manifest_path = service._trash_item_dir(trash["trash_id"]) / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["entry"]["favorite"] = True
    manifest["files"] = [
        item for item in manifest["files"] if "assets" not in Path(item["path"]).parts
    ]
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    sec_uid = "MS4wLjABAAAAFRvCbB_XVtImbxhAlIDbZXm9e297ylWjBNJb4jydJzaZG23JjbtKHz78jLjA0UC-"
    service.database.upsert_creator(
        CreatorProfile(
            sec_uid=sec_uid,
            canonical_url="https://www.douyin.com/user/x",
            original_url="https://x/",
        ),
        creator_id="cr1",
        folder_path="creators/test-cr1",
    )
    downloader.sec_uid = sec_uid

    job = service.capture_douyin(VIDEO_URL, [InspirationInput(text="这次采集的灵感")])
    paused = await Worker(service).run_once()
    assert paused.status == JobStatus.AWAITING_AGENT_ANALYSIS
    assert paused.artifacts["creator_context"]["folder_path"] == "creators/test-cr1"
    sharing = service.capture_sharing
    original = sharing.join_if_active
    restored: dict = {}

    def restore_after_early_read(job_id, work_id):
        if not restored and service.database.get_job(job_id).artifacts.get("analysis"):
            restored.update(service.restore_trashed_entry(trash["trash_id"], confirmed=True))
            restored["entry"] = service.database.get_entry(entry_id)
            restored["data"] = service.database.get_entry_data(entry_id)
        return original(job_id, work_id)

    sharing.join_if_active = restore_after_early_read
    # The shared helper asserts success, so its failure report is the signal here.
    with pytest.raises(AssertionError, match="另一个目录"):
        await complete_gateway_job(service, job.id)
    failed = service.database.get_job(job.id)

    assert restored["status"] == "已恢复"
    assert failed.status == JobStatus.FAILED
    assert failed.error_code == "capture_restore_conflict"
    assert retryable(failed) is True
    assert service.database.get_entry(entry_id) == restored["entry"]
    assert service.database.get_entry_data(entry_id) == restored["data"]
    entry = restored["entry"]
    assert entry.favorite is True
    assert [item.text for item in entry.inspirations] == [USER_NOTE]
    assert not entry.raw_path.startswith("creators/")
    creator_root = service.config.vault_path / "creators" / "test-cr1"
    leftovers = [
        path for path in creator_root.rglob("*") if path.is_file() and entry.video_id in str(path)
    ]
    assert leftovers == []
