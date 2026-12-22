from __future__ import annotations

import asyncio
import shutil
from contextlib import nullcontext
from errno import EXDEV
from pathlib import Path

import pytest

from douyin_wiki.errors import JobLeaseLostError
from douyin_wiki.models import CaptureRequest, InspirationInput, JobStatus
from douyin_wiki.service import DouyinWikiService
from douyin_wiki.web_auth import WebAuthManager
from douyin_wiki.webapp.catalog import LibraryCatalog
from douyin_wiki.webapp.rendering import render_article
from douyin_wiki.worker import Worker
from tests.conftest import FakeDownloader
from tests.support.gateway import complete_gateway_job


@pytest.mark.asyncio
async def test_media_restore_preserves_new_analysis_and_inspiration(service) -> None:
    service.capture_douyin("https://www.douyin.com/video/7672717300746907078")
    captured = await Worker(service).run_once()
    if captured.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        captured = await complete_gateway_job(service, captured.id)
    entry_id = captured.result["entry_id"]
    service.database.mark_media_removed(entry_id)
    restore = service.set_entry_favorite(entry_id, True)["restore_job"]
    started, release = asyncio.Event(), asyncio.Event()

    class PausedDownloader(FakeDownloader):
        async def download(self, *args, **kwargs):
            started.set()
            await release.wait()
            return await super().download(*args, **kwargs)

    service.downloader = PausedDownloader()
    running = asyncio.create_task(Worker(service).run_once())
    await asyncio.wait_for(started.wait(), timeout=5)
    previous = service.database.get_entry_data(entry_id)["analysis"]
    service.submit_analysis(
        entry_id,
        {**previous, "one_liner": "R7_UNIQUE_ANALYSIS", "summary": "R7_UNIQUE_ANALYSIS"},
        producer="regression-test",
    )
    service.add_inspiration(entry_id, InspirationInput(text="R7_UNIQUE_INSPIRATION"))
    release.set()
    completed = await running

    assert completed.id == restore.id and completed.status == JobStatus.COMPLETED
    entry = service.database.get_entry(entry_id)
    data = service.database.get_entry_data(entry_id)
    assert entry.summary == data["analysis"]["one_liner"] == "R7_UNIQUE_ANALYSIS"
    assert [item.text for item in entry.inspirations] == ["R7_UNIQUE_INSPIRATION"]
    assert data["inspirations"][0]["text"] == "R7_UNIQUE_INSPIRATION"
    assert Path(data["metadata"]["media_path"]).is_file()
    source = (service.config.vault_path / entry.source_path).read_text(encoding="utf-8")
    assert "R7_UNIQUE_ANALYSIS" in source
    assert "R7_UNIQUE_INSPIRATION" in source
    chunks = service.database.fetch_chunks(entry_ids=[entry_id])
    assert any("R7_UNIQUE_ANALYSIS" in chunk["text"] for chunk in chunks)


@pytest.mark.asyncio
async def test_media_restore_lost_lease_does_not_publish(service, monkeypatch) -> None:
    service.capture_douyin("https://www.douyin.com/video/7672717300746907078")
    captured = await Worker(service).run_once()
    if captured.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        captured = await complete_gateway_job(service, captured.id)
    entry_id = captured.result["entry_id"]
    service.database.mark_media_removed(entry_id)
    restore = service.set_entry_favorite(entry_id, True)["restore_job"]
    before = service.database.get_entry(entry_id)
    source_path = service.config.vault_path / before.source_path
    source_before = source_path.read_bytes()
    data_before = service.database.get_entry_data(entry_id)
    chunks_before = service.database.fetch_chunks(entry_ids=[entry_id])
    publish = service.persist_entry_documents_and_bundle_locked

    def steal(*args, **kwargs):
        with service.database.connect() as conn:
            conn.execute("UPDATE jobs_v17 SET lock_owner='replacement' WHERE id=?", (restore.id,))
        return publish(*args, **kwargs)

    monkeypatch.setattr(service, "persist_entry_documents_and_bundle_locked", steal)
    with pytest.raises(JobLeaseLostError):
        await Worker(service).run_once()
    assert service.database.get_entry(entry_id) == before
    assert service.database.get_entry_data(entry_id) == data_before
    assert service.database.fetch_chunks(entry_ids=[entry_id]) == chunks_before
    assert source_path.read_bytes() == source_before


def _discard(value: str) -> None:
    path = Path(value)
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


async def _removed_media_entry_with_queued_restore(service) -> tuple[str, Path]:
    service.capture_douyin("https://www.douyin.com/video/7672717300746907078")
    captured = await Worker(service).run_once()
    if captured.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        captured = await complete_gateway_job(service, captured.id)
    entry_id = captured.result["entry_id"]
    entry = service.database.get_entry(entry_id)
    assets = service.config.vault_path / "raw" / "assets" / entry.video_id
    service.trash_assets(entry)
    assert not any(path.is_file() for path in assets.rglob("*"))
    service.set_entry_favorite(entry_id, True)
    return entry_id, assets


@pytest.mark.parametrize("still_writing", [False, True], ids=["stopped", "open-file"])
async def test_retried_media_restore_cleans_only_its_legacy_download(
    service, monkeypatch, still_writing,
):
    monkeypatch.setattr("douyin_wiki.service_maintenance.send2trash", _discard)
    entry_id, assets = await _removed_media_entry_with_queued_restore(service)
    restore = service.database.claim_next_job(worker_id="before-upgrade")
    assert restore.kind == "media_restore"
    service.database.update_job(restore.id, status=JobStatus.DOWNLOADING)
    work_dir = service.config.work_dir
    legacy = work_dir / restore.id / "media-restore"
    other = work_dir / "other-job" / "media-restore"
    for directory in (legacy, other):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "original.mp4.part").write_bytes(b"partial")
    with service.database.connect() as conn:
        conn.execute(
            "UPDATE jobs_v17 SET lease_expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (restore.id,),
        )

    partial = legacy / "original.mp4.part"
    with partial.open("ab") if still_writing else nullcontext() as writer:
        done = await Worker(service).run_once()
        if writer is not None:
            writer.write(b" continued")

    assert done.id == restore.id and done.status == JobStatus.COMPLETED
    assert done.result == {"entry_id": entry_id, "media_restored": True}
    assert (assets / "original.mp4").read_bytes() == b"fake video"
    assert (other / "original.mp4.part").read_bytes() == b"partial"
    if still_writing:
        assert partial.read_bytes() == b"partial continued"
    else:
        assert not legacy.exists()


async def test_reclaimed_media_restore_keeps_the_new_workers_download(service, monkeypatch):
    monkeypatch.setattr("douyin_wiki.service_maintenance.send2trash", _discard)
    entry_id, _ = await _removed_media_entry_with_queued_restore(service)
    [restore] = service.database.list_jobs(kinds={"media_restore"})
    started, downloaded = asyncio.Event(), asyncio.Event()
    release_old, release_new = asyncio.Event(), asyncio.Event()
    attempts: list[Path] = []

    class ExpiringDownloader:
        async def download(self, url, video_id, target_dir):
            attempts.append(target_dir)
            (target_dir / "original.mp4.part").write_bytes(b"old partial")
            started.set()
            await release_old.wait()
            raise OSError("previous download interrupted")

    class PausedDownloader(FakeDownloader):
        async def download(self, url, video_id, target_dir):
            attempts.append(target_dir)
            metadata = await super().download(url, video_id, target_dir)
            downloaded.set()
            await release_new.wait()
            return metadata

    service.downloader = ExpiringDownloader()
    replacement = DouyinWikiService(service.config, downloader=PausedDownloader())
    old = asyncio.create_task(Worker(service).run_once())
    running = [old]
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        with service.database.connect() as conn:
            conn.execute(
                "UPDATE jobs_v17 SET lease_expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
                (restore.id,),
            )
        new = asyncio.create_task(Worker(replacement).run_once())
        running.append(new)
        await asyncio.wait_for(downloaded.wait(), timeout=5)
        assert (attempts[0] / "original.mp4.part").read_bytes() == b"old partial"
        release_old.set()
        with pytest.raises(JobLeaseLostError):
            await asyncio.wait_for(old, timeout=5)
        assert attempts[0] != attempts[1]
        assert not attempts[0].exists()
        assert (attempts[1] / "original.mp4").is_file()
        release_new.set()
        finished = await asyncio.wait_for(new, timeout=5)
    finally:
        release_old.set()
        release_new.set()
        await asyncio.gather(*running, return_exceptions=True)

    assert finished.id == restore.id and finished.status == JobStatus.COMPLETED
    path = Path(service.database.get_entry_data(entry_id)["metadata"]["media_path"])
    assert path.read_bytes() == b"fake video"
    assert not attempts[1].exists()


async def test_media_restore_rejects_a_missing_downloaded_video(service, monkeypatch):
    monkeypatch.setattr("douyin_wiki.service_maintenance.send2trash", _discard)
    entry_id, assets = await _removed_media_entry_with_queued_restore(service)

    class IncompleteDownloader(FakeDownloader):
        async def download(self, url, video_id, target_dir):
            metadata = await super().download(url, video_id, target_dir)
            Path(metadata.media_path).unlink()
            return metadata

    service.downloader = IncompleteDownloader()
    finished = await Worker(service).run_once()
    assert finished.status == JobStatus.FAILED
    assert "original.mp4" in finished.error_message
    assert service.database.get_entry(entry_id).media_status == "removed"
    assert not any(path.is_file() for path in assets.rglob("*"))


@pytest.mark.asyncio
async def test_media_restore_leaves_no_media_when_entry_is_trashed_during_download(
    service, monkeypatch
) -> None:
    monkeypatch.setattr("douyin_wiki.service_maintenance.send2trash", _discard)
    entry_id, assets = await _removed_media_entry_with_queued_restore(service)
    trashed: dict = {}

    class TrashingDownloader(FakeDownloader):
        async def download(self, url, video_id, target_dir):
            trashed.update(service.trash_entry(entry_id, confirmed=True))
            return await super().download(url, video_id, target_dir)

    service.downloader = TrashingDownloader()
    done = await Worker(service).run_once()

    assert done.kind == "media_restore"
    assert done.status == JobStatus.COMPLETED
    assert done.result == {
        "entry_id": entry_id,
        "media_restored": False,
        "skipped": True,
        "reason": "entry_not_found",
    }
    assert not any(path.is_file() for path in assets.rglob("*"))
    assert not list((service.config.work_dir / done.id).glob("media-restore-*"))
    service.restore_trashed_entry(trashed["trash_id"], confirmed=True)
    assert service.database.get_entry(entry_id).media_status == "removed"
    assert not any(path.is_file() for path in assets.rglob("*"))


@pytest.mark.asyncio
async def test_media_restore_skips_entry_unfavorited_during_download(service, monkeypatch):
    monkeypatch.setattr("douyin_wiki.service_maintenance.send2trash", _discard)
    entry_id, assets = await _removed_media_entry_with_queued_restore(service)
    unfavorited = None

    class UnfavoritingDownloader(FakeDownloader):
        async def download(self, url, video_id, target_dir):
            nonlocal unfavorited
            metadata = await super().download(url, video_id, target_dir)
            unfavorited = service.set_entry_favorite(entry_id, False)["entry"]
            return metadata

    service.downloader = UnfavoritingDownloader()
    done = await Worker(service).run_once()

    assert done.status == JobStatus.COMPLETED
    assert done.result == {"entry_id": entry_id, "media_restored": False, "skipped": True}
    assert unfavorited.favorite is False and unfavorited.media_status == "removed"
    assert service.database.get_entry(entry_id) == unfavorited
    assert not any(path.is_file() for path in assets.rglob("*"))
    assert not list((service.config.work_dir / done.id).glob("media-restore*"))


@pytest.mark.parametrize("separate_work_volume", [False, True])
async def test_media_restore_places_staged_media_in_entry_assets(
    service, monkeypatch, separate_work_volume
) -> None:
    monkeypatch.setattr("douyin_wiki.service_maintenance.send2trash", _discard)
    entry_id, assets = await _removed_media_entry_with_queued_restore(service)
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "original.jpeg").write_bytes(b"previous cover")
    if separate_work_volume:
        rename = Path.rename

        def fail_cross_device(source, target):
            if source.name.startswith("media-restore-") and target.name == "downloads":
                raise OSError(EXDEV, "cross-device rename")
            return rename(source, target)

        monkeypatch.setattr(Path, "rename", fail_cross_device)
    done = await Worker(service).run_once()

    assert done.status == JobStatus.COMPLETED
    assert done.result == {"entry_id": entry_id, "media_restored": True}
    metadata = service.database.get_entry_data(entry_id)["metadata"]
    assert Path(metadata["media_path"]) == assets / "original.mp4"
    assert Path(metadata["thumbnail_path"]) == assets / "original.jpeg"
    assert (assets / "original.mp4").is_file()
    assert (assets / "original.jpeg").read_bytes() == b"fake thumbnail"
    assert {path.name for path in assets.iterdir()} == {"original.jpeg", "original.mp4"}
    assert service.database.get_entry(entry_id).media_status == "present"
    assert not list((service.config.work_dir / done.id).glob("media-restore-*"))


@pytest.mark.parametrize("has_previous_cover", [False, True])
async def test_media_restore_rolls_back_partial_assets_when_move_fails(
    service, monkeypatch, has_previous_cover
) -> None:
    monkeypatch.setattr("douyin_wiki.service_maintenance.send2trash", _discard)
    entry_id, assets = await _removed_media_entry_with_queued_restore(service)
    previous_cover = assets / "original.jpeg"
    if has_previous_cover:
        assets.mkdir(parents=True, exist_ok=True)
        previous_cover.write_bytes(b"previous cover")
    real = shutil.move
    calls = {"count": 0}

    def fail_on_second(src, dst, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("disk full")
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr("douyin_wiki.service_capture.shutil.move", fail_on_second)
    done = await Worker(service).run_once()

    assert done.kind == "media_restore"
    assert done.status == JobStatus.FAILED
    assert done.error_code == "internal_error"
    files = {path.name: path.read_bytes() for path in assets.rglob("*") if path.is_file()}
    assert files == ({previous_cover.name: b"previous cover"} if has_previous_cover else {})
    assert service.database.get_entry(entry_id).media_status == "removed"
    assert not list((service.config.work_dir / done.id).glob("media-restore-*"))


async def test_media_restore_rolls_back_when_completion_cannot_be_saved(
    service, monkeypatch
) -> None:
    monkeypatch.setattr("douyin_wiki.service_maintenance.send2trash", _discard)
    entry_id, assets = await _removed_media_entry_with_queued_restore(service)
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "original.jpeg").write_bytes(b"previous cover")
    previous = service.database.get_entry(entry_id)
    source_path = service.config.vault_path / previous.source_path
    previous_source = source_path.read_bytes()
    with service.database.connect() as conn:
        conn.execute(
            """CREATE TRIGGER fail_media_completion BEFORE UPDATE ON jobs_v17
               WHEN NEW.kind='media_restore' AND NEW.status='completed' BEGIN
                   SELECT RAISE(ABORT, 'media completion failed');
               END"""
        )

    done = await Worker(service).run_once()

    assert done.status == JobStatus.FAILED
    assert done.error_message == "media completion failed"
    assert service.database.get_entry(entry_id) == previous
    assert source_path.read_bytes() == previous_source
    assert {path.name: path.read_bytes() for path in assets.iterdir()} == {
        "original.jpeg": b"previous cover",
    }


async def test_media_restore_for_entry_trashed_before_start_is_skipped(
    service, monkeypatch
) -> None:
    monkeypatch.setattr("douyin_wiki.service_maintenance.send2trash", _discard)
    entry_id, assets = await _removed_media_entry_with_queued_restore(service)
    service.trash_entry(entry_id, confirmed=True)
    service.downloader = None
    done = await Worker(service).run_once()

    assert done.status == JobStatus.COMPLETED
    assert done.result["skipped"] is True
    assert done.result["reason"] == "entry_not_found"


@pytest.mark.asyncio
async def test_web_auth_replaces_orphan_but_reuses_live_executor(service, monkeypatch) -> None:
    orphan = service.database.create_auth_session(
        channel="douyin", scope="image_note", stage="waiting_login"
    )
    wait = asyncio.Event()

    async def hold(self, session_id, *, timeout_seconds):
        self._database().update_auth_session(session_id, stage="waiting_login")
        await wait.wait()
        return self._database().get_auth_session(session_id)

    monkeypatch.setattr(WebAuthManager, "_run", hold)
    first = WebAuthManager(service)
    second = WebAuthManager(service)
    created = await first.start("douyin")
    assert created["id"] != orphan["id"]
    assert service.database.get_auth_session(orphan["id"])["stage"] == "cancelled"
    assert (await first.start("douyin"))["id"] == created["id"]
    assert len(first._tasks) == 1
    assert (await second.start("douyin"))["id"] == created["id"]
    assert not second._tasks
    await first.close()
    assert service.database.get_auth_session(created["id"])["stage"] == "cancelled"
    assert not first._tasks
    replacement = await second.start("douyin")
    assert replacement["id"] != created["id"]
    await second.close()


def test_creator_parent_reopens_on_child_retry_and_reaggregates(service) -> None:
    request = CaptureRequest(share_text="https://www.douyin.com/video/7000000000000000001")
    parent = service.database.create_job(request, kind="creator_import")
    child = service.database.create_job(
        request, artifacts={"creator_context": {"parent_job_id": parent.id}}
    )
    service.database.update_job(child.id, status=JobStatus.FAILED, unlock=True)
    service.database.update_job(
        parent.id, status=JobStatus.MONITORING, result={"child_job_ids": [child.id]}, unlock=True
    )
    service.refresh_creator_parent(parent.id)
    assert service.database.get_job(parent.id).status == JobStatus.COMPLETED_WITH_WARNINGS

    service.retry_job(child.id)
    reopened = service.database.get_job(parent.id)
    assert reopened.status == JobStatus.MONITORING
    assert reopened.result["child_status_counts"] == {"queued": 1}
    assert reopened.result["finished_count"] == 0
    assert reopened.result["warning_count"] == 0

    service.database.update_job(child.id, status=JobStatus.COMPLETED, unlock=True)
    service.refresh_creator_parent(parent.id)
    finished = service.database.get_job(parent.id)
    assert finished.status == JobStatus.COMPLETED
    assert finished.result["child_status_counts"] == {"completed": 1}
    assert finished.result["warning_count"] == 0


def test_creator_parent_rejects_stale_child_snapshot(service, monkeypatch) -> None:
    request = CaptureRequest(share_text="https://www.douyin.com/video/7000000000000000001")
    parent = service.database.create_job(request, kind="creator_import")
    child = service.database.create_job(request)
    service.database.update_job(
        parent.id, status=JobStatus.MONITORING, result={"child_job_ids": [child.id]}, unlock=True
    )
    update = service.database.update_job
    changed = False

    def race(job_id, **kwargs):
        nonlocal changed
        if job_id == parent.id and not changed:
            changed = True
            update(child.id, status=JobStatus.COMPLETED, unlock=True)
        return update(job_id, **kwargs)

    monkeypatch.setattr(service.database, "update_job", race)
    service.refresh_creator_parent(parent.id)
    assert service.database.get_job(parent.id).result == {"child_job_ids": [child.id]}
    service.refresh_creator_parent(parent.id)
    assert service.database.get_job(parent.id).status == JobStatus.COMPLETED


@pytest.mark.asyncio
async def test_wikilink_navigation_keeps_unsafe_paths_blocked(service) -> None:
    service.capture_douyin("https://www.douyin.com/video/7672717300746907078")
    captured = await Worker(service).run_once()
    if captured.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        captured = await complete_gateway_job(service, captured.id)
    entry = service.database.get_entry(captured.result["entry_id"])
    catalog = LibraryCatalog(service.config.vault_path, service.database)
    catalog.refresh()
    target = Path(entry.source_path).with_suffix("").as_posix()
    rendered = render_article(
        f"[[{target}|关联资料]]\n\n"
        "[绝对路径](/etc/passwd) [无效文章](/articles/unknown) "
        "[越界](../../outside.md) [脚本](javascript:alert)",
        source_path=entry.source_path,
        catalog=catalog,
    )
    assert f'href="/articles/{entry.id}"' in rendered
    assert rendered.count('href="#"') == 4
    assert "javascript:" not in rendered


@pytest.mark.parametrize(
    ("markdown", "expected", "labels"),
    [
        (
            "> [!note] AI 推断：与灵感的关系\n> 把问题放回阅读上下文。",
            "<p><strong>AI 推断</strong> · 与灵感的关系</p>\n<p>把问题放回阅读上下文。</p>",
            1,
        ),
        (
            "> [!note] **AI 推断** · 有待验证\n> **保留原文**。",
            "<p><strong>AI 推断</strong> · 有待验证</p>\n<p><strong>保留原文</strong>。</p>",
            1,
        ),
        (
            "> [!note]\n> 下一行是推断正文。",
            "<p><strong>AI 推断</strong></p>\n<p>下一行是推断正文。</p>",
            1,
        ),
        (
            "前文。\n\n> [!note] AI 推断：与灵感的关系\n> 无\n\n后文。",
            "<p>前文。</p>\n<p>后文。</p>",
            0,
        ),
        (
            "> [!note] AI 推断：与灵感的关系\n>\n> 无",
            "",
            0,
        ),
        (
            "> [!note] AI 推断：与灵感的关系\n>\n> 无\n>\n> 仍需保留的说明。",
            "<p>仍需保留的说明。</p>",
            1,
        ),
        (
            "> 普通引用：无\n\n> **AI 推断** · 原有引用标题",
            "<p>普通引用：无</p>",
            1,
        ),
        (
            "```markdown\n> [!note] AI 推断：与灵感的关系\n> 无\n```",
            "&gt; [!note] AI 推断：与灵感的关系\n&gt; 无",
            0,
        ),
    ],
)
def test_article_callouts_keep_content_without_duplicate_or_empty_labels(
    service, markdown, expected, labels
) -> None:
    catalog = LibraryCatalog(service.config.vault_path, service.database)
    rendered = render_article(markdown, source_path="wiki/sources/example.md", catalog=catalog)
    assert expected in rendered
    assert rendered.count("<strong>AI 推断</strong>") == labels
    if not rendered.strip():
        assert markdown.startswith("> [!note] AI 推断：与灵感的关系")
    if "后文。" in markdown or expected == "":
        assert "<blockquote>" not in rendered
