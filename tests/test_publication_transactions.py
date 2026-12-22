import asyncio
import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch
from uuid import uuid4

import pytest

from douyin_wiki import mcp_server
from douyin_wiki.errors import CookieRequiredError, JobLeaseLostError
from douyin_wiki.models import InspirationInput, JobStatus
from douyin_wiki.service import DouyinWikiService
from douyin_wiki.webapp.catalog import LibraryCatalog
from douyin_wiki.worker import Worker
from tests.support.gateway import complete_gateway_job


def _interrupt_publication(service, script: str, *arguments: str) -> None:
    bootstrap = dedent("""
        import asyncio
        import os
        import sys
        from pathlib import Path
        from unittest.mock import patch
        from douyin_wiki.worker import Worker
        from tests.support.gateway import make_video_gateway_service

        service = make_video_gateway_service(Path(sys.argv[1]))
    """)
    result = subprocess.run(
        [
            sys.executable, "-c", bootstrap + dedent(script),
            str(service.config.vault_path.parent), *arguments,
        ],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 73, result.stderr


async def _capture_entry(service):
    job = service.capture_douyin("https://www.douyin.com/video/7672717300746907078")
    await Worker(service).run_once()
    completed = await complete_gateway_job(service, job.id)
    return service.database.get_entry(completed.result["entry_id"])


@pytest.mark.parametrize("phase", ["first_file", "before_commit", "after_commit"])
@pytest.mark.parametrize("operation", ["inspiration", "favorite"])
async def test_interrupted_entry_update_uses_this_publications_receipt(service, phase, operation):
    entry = await _capture_entry(service)
    root = service.config.vault_path
    source = root / entry.source_path
    annotation = "\r\n我的批注，保留空格。  \r\n".encode()
    source.write_bytes(source.read_bytes() + annotation)
    before = {p: p.read_bytes() for p in root.rglob("*.md")}
    previous = service.database.get_index_metadata("entry_publication_id")
    text = "古琴曲谱整理"
    _interrupt_publication(service, """
        from douyin_wiki.file_publication import FilePublication
        from douyin_wiki.models import InspirationInput

        phase, operation, entry_id, text = sys.argv[2:]
        method = "persist_entry_bundle" if operation == "inspiration" else "upsert_entry"
        persist = getattr(service.database, method)
        replace = FilePublication.replace

        def first_file(*args, **kwargs):
            replace(*args, **kwargs)
            os._exit(73)

        def interrupt(*args, publish_documents, **kwargs):
            def publish():
                publish_documents()
                if phase == "before_commit":
                    os._exit(73)
            persist(*args, publish_documents=publish, **kwargs)
            os._exit(73)

        if phase == "first_file":
            FilePublication.replace = first_file
        setattr(service.database, method, interrupt)
        if operation == "inspiration":
            service.add_inspiration(entry_id, InspirationInput(text=text))
        else:
            service.set_entry_favorite(entry_id, True)
    """, phase, operation, entry.id, text)

    restarted = DouyinWikiService(service.config)
    restarted.initialize_runtime()
    committed = phase == "after_commit"
    db = restarted.database
    assert (db.get_index_metadata("entry_publication_id") != previous) == committed
    if not committed:
        assert {p: p.read_bytes() for p in root.rglob("*.md")} == before
    assert not (service.config.state_dir / "file-publication").exists()
    assert not list(root.rglob(".dw-publish-*"))
    assert source.read_bytes().endswith(annotation)
    catalog = LibraryCatalog(root, db)
    catalog.refresh()
    current = db.get_entry(entry.id)
    [(reloaded, _)] = restarted.vault.load_entries()
    assert current.favorite == reloaded.favorite == (committed and operation == "favorite")
    inspiration = InspirationInput(text=text)
    saved = committed and operation == "inspiration"
    assert current.inspirations == reloaded.inspirations == ([inspiration] if saved else [])
    assert catalog.get(entry.id).inspirations == current.inspirations
    assert bool(catalog.filter(query=text)) == saved
    assert bool(db.fts_search('"古琴"', raw_query=text)) == saved
    if operation == "inspiration":
        for _ in range(2):
            assert restarted.add_inspiration(entry.id, inspiration).inspirations == [inspiration]
        assert sum(row["text"] == text for row in db.fetch_chunks()) == 1
        assert (root / "log.md").read_text().count(text) == 1
        assert source.read_bytes().endswith(annotation)


@pytest.mark.parametrize("phase", ["first_move", "before_commit", "after_commit"])
async def test_interrupted_media_restore_recovers_files_at_the_commit_boundary(service, phase):
    entry = await _capture_entry(service)
    media = Path(service.database.get_entry_data(entry.id)["metadata"]["media_path"])
    assets = media.parent
    media.unlink()
    cover = assets / "original.jpeg"
    cover.write_bytes(b"previous cover")
    service.database.mark_media_removed(entry.id)
    restore = service.set_entry_favorite(entry.id, True)["restore_job"]
    source = service.config.vault_path / entry.source_path
    old_source = source.read_bytes()
    old_assets = {path: path.read_bytes() for path in assets.rglob("*") if path.is_file()}

    _interrupt_publication(service, """
        phase = sys.argv[2]
        persist = service.database.persist_entry_bundle

        def interrupt(*args, **kwargs):
            os._exit(73)

        def publish_then_interrupt(*args, publish_documents, **kwargs):
            if phase == "after_commit":
                persist(*args, publish_documents=publish_documents, **kwargs)
                os._exit(73)

            def write_documents():
                publish_documents()
                os._exit(73)

            return persist(*args, publish_documents=write_documents, **kwargs)

        if phase == "first_move":
            with patch("douyin_wiki.service_capture.shutil.move", interrupt):
                asyncio.run(Worker(service).run_once())
        else:
            with patch.object(service.database, "persist_entry_bundle", publish_then_interrupt):
                asyncio.run(Worker(service).run_once())
    """, phase)

    if phase == "after_commit":
        restarted = DouyinWikiService(service.config)
        restarted.initialize_runtime()
        assert restarted.get_job(restore.id).status == JobStatus.COMPLETED
        assert restarted.database.get_entry(entry.id).media_status == "present"
        assert media.read_bytes() == b"fake video"
        assert cover.read_bytes() == b"fake thumbnail"
    else:
        if phase == "first_move":
            assert cover.read_bytes() == b"previous cover"
        assert service.database.recover_expired_jobs(datetime.now(UTC) + timedelta(minutes=10)) == 1

        class NeedsLogin:
            async def download(self, *_):
                raise CookieRequiredError("模拟重试时登录已失效")

        # This Worker already existed when the other process exited.
        service.downloader = NeedsLogin()
        result = await Worker(service).run_once()
        assert result.id == restore.id and result.status == JobStatus.NEEDS_AUTH
        assert service.database.get_entry(entry.id).media_status == "removed"
        assert source.read_bytes() == old_source
        current_assets = {path: path.read_bytes() for path in assets.rglob("*") if path.is_file()}
        assert current_assets == old_assets
    assert not list(assets.glob(".dw-publish-*"))
    assert not list((service.config.work_dir / restore.id).glob("media-restore-*"))
    assert not (service.config.state_dir / "file-publication").exists()


@pytest.mark.parametrize("phase", ["before_commit", "after_commit"])
async def test_interrupted_topic_selection_recovers_matching_files_and_database(service, phase):
    entry = await _capture_entry(service)
    topic_id = service.create_topic("来源恢复", [entry.id])["topic"]["id"]
    service.save_topic_note(topic_id, "保留之前的判断", confirmed=True)
    _interrupt_publication(service, """
        from douyin_wiki.file_publication import FilePublication

        phase, topic_id, entry_id = sys.argv[2:]
        write_index = service.vault.write_topics_index

        def stop_before_commit(topics):
            write_index(topics)
            os._exit(73)

        def stop_before_cleanup(self, committed):
            os._exit(73)

        if phase == "before_commit":
            service.vault.write_topics_index = stop_before_commit
        else:
            FilePublication.recover = stop_before_cleanup
        service.set_topic_sources(topic_id, [{"entry_id": entry_id, "enabled": False}])
    """, phase, topic_id, entry.id)

    restarted = DouyinWikiService(service.config)
    restarted.initialize_runtime()
    expected_enabled = phase == "before_commit"
    current = restarted.database.get_topic(topic_id)
    [(stored, notes)] = restarted.vault.load_topics()
    assert current.sources[0].enabled == stored.sources[0].enabled == expected_enabled
    assert current.source_revision == stored.source_revision
    assert notes[0].content_markdown == "保留之前的判断"
    assert not (service.config.state_dir / "file-publication").exists()
    assert restarted.rebuild_database_from_vault(apply=True)["status"] == "rebuilt"
    assert restarted.database.get_topic(topic_id).sources[0].enabled == expected_enabled


@pytest.mark.parametrize("phase", ["before_commit", "after_commit"])
async def test_interrupted_topic_note_can_be_rebuilt_after_restart(service, phase):
    entry = await _capture_entry(service)
    topic_id = service.create_topic("恢复笔记", [entry.id])["topic"]["id"]
    first = service.save_topic_note(topic_id, "已有笔记", confirmed=True)
    artifacts_dir = service.config.vault_path / "topics" / topic_id / "artifacts"
    first_path = artifacts_dir / f"{first['id']}.md"
    first_content = first_path.read_bytes()

    _interrupt_publication(service, """
        from douyin_wiki import mcp_server

        phase, topic_id = sys.argv[2:4]
        if phase == "before_commit":
            owner, method = service.vault, "write_topics_index"
        else:
            owner, method = service.database, "save_topic_artifact"
        write = getattr(owner, method)

        def write_then_interrupt(*args, **kwargs):
            write(*args, **kwargs)
            os._exit(73)

        with (
            patch.object(owner, method, write_then_interrupt),
            patch.object(mcp_server, "_SERVICE", service),
        ):
            asyncio.run(mcp_server.mcp.call_tool("save_topic_note", {
                "topic_id": topic_id,
                "content": "中断后重试",
                "confirmed": True,
                "request_id": "interrupted-note",
            }))
    """, phase, topic_id)

    restarted = DouyinWikiService(service.config)
    restarted.initialize_runtime()
    if phase == "before_commit":
        assert list(artifacts_dir.glob("*.md")) == [first_path]
        assert restarted.get_topic(topic_id)["artifacts"] == [first]
    request = {
        "topic_id": topic_id, "content": "中断后重试",
        "confirmed": True, "request_id": "interrupted-note",
    }
    with patch.object(mcp_server, "_SERVICE", restarted):
        response = await mcp_server.mcp.call_tool("save_topic_note", request)
    assert not response.is_error
    saved_id = response.structured_content["id"]
    assert first_path.read_bytes() == first_content
    assert len(list(artifacts_dir.glob("*.md"))) == 2
    assert not (service.config.state_dir / "file-publication").exists()
    assert restarted.rebuild_database_from_vault(apply=True)["status"] == "rebuilt"
    assert [note["content_markdown"] for note in restarted.get_topic(topic_id)["artifacts"]] == [
        "中断后重试", "已有笔记",
    ]
    assert restarted.save_topic_note(**request)["id"] == saved_id


@pytest.mark.parametrize("legacy_record", [False, True])
async def test_conflicting_note_directory_does_not_block_runtime(service, legacy_record):
    entry = await _capture_entry(service)
    topic_id = service.create_topic("目录冲突", [entry.id])["topic"]["id"]
    topic_dir = service.config.vault_path / "topics" / topic_id
    blocked = topic_dir / "artifacts"
    blocked.write_bytes(b"existing unrelated file")
    before = {path: path.read_bytes() for path in topic_dir.rglob("*.md")}
    journal = service.config.state_dir / "file-publication"
    if legacy_record:
        relative = (blocked / "note-unwritten.md").relative_to(service.config.vault_path)
        journal.mkdir()
        (journal / "intent.json").write_text(json.dumps({
            "kind": "topic_note", "record_id": "note-unwritten", "id": uuid4().hex,
            "files": {relative.as_posix(): False},
        }), encoding="utf-8")
    else:
        with pytest.raises(OSError):
            service.save_topic_note(topic_id, "保存时路径冲突", confirmed=True)

    restarted = DouyinWikiService(service.config)
    restarted.initialize_runtime()
    inspiration = InspirationInput(text="不受目录冲突影响的灵感")
    assert inspiration in restarted.add_inspiration(entry.id, inspiration).inspirations
    assert not journal.exists()
    assert blocked.read_bytes() == b"existing unrelated file"
    assert {path: path.read_bytes() for path in topic_dir.rglob("*.md")} == before
    assert restarted.database.list_topic_artifacts(topic_id) == []


async def test_saving_another_note_never_replaces_a_concurrent_editor_save(service):
    entry = await _capture_entry(service)
    topic_id = service.create_topic("编辑中", [entry.id])["topic"]["id"]
    first = service.save_topic_note(topic_id, "旧笔记", confirmed=True)
    note = service.config.vault_path / "topics" / topic_id / "artifacts" / f"{first['id']}.md"
    original = note.read_bytes()
    addition = "\r\n编辑器刚补的手记。  \r\n"
    edited = original + addition.encode()
    write = service.vault._atomic_write_bytes
    replaced = []

    def editor_save(path, data):
        # Interleave after the old writer's read, or on the final index write if
        # publication correctly skips existing notes.
        if path == note:
            replaced.append(path)
        if path in (note, service.config.vault_path / "topics/index.md") and not edited_once:
            note.write_bytes(edited)
            edited_once.append(note.stat().st_ino)
        return write(path, data)

    edited_once = []
    with patch.object(service.vault, "_atomic_write_bytes", editor_save):
        service.save_topic_note(topic_id, "新笔记", confirmed=True)
    assert note.read_bytes() == edited
    assert edited_once == [note.stat().st_ino]
    assert not replaced
    assert service.database.get_topic_artifact(first["id"]).content_markdown == "旧笔记" + addition
    assert service.rebuild_database_from_vault(apply=True)["status"] == "rebuilt"
    assert service.database.get_topic_artifact(first["id"]).content_markdown == "旧笔记" + addition


@pytest.mark.parametrize("legacy_writer", [False, True])
async def test_rollback_preserves_manual_edits_to_an_existing_note(service, legacy_writer):
    entry = await _capture_entry(service)
    topic_id = service.create_topic("保留手工补写", [entry.id])["topic"]["id"]
    first = service.save_topic_note(topic_id, "已有笔记", confirmed=True)
    note = service.config.vault_path / "topics" / topic_id / "artifacts" / f"{first['id']}.md"
    original = note.read_bytes()

    _interrupt_publication(service, """
        write_index = service.vault.write_topics_index

        def stop_before_commit(topics):
            if sys.argv[3] == "True":
                # Pre-fix journals also recorded a replacement of the previous note.
                note = Path(sys.argv[4])
                service.vault._atomic_write_bytes(note, note.read_bytes())
            write_index(topics)
            os._exit(73)

        with patch.object(service.vault, "write_topics_index", stop_before_commit):
            service.save_topic_note(sys.argv[2], "未提交的笔记", confirmed=True)
    """, topic_id, str(legacy_writer), str(note))
    edited = note.read_bytes() + "\n\n进程退出后手工补写。\n".encode()
    note.write_bytes(edited)

    restarted = DouyinWikiService(service.config)
    restarted.initialize_runtime()
    if legacy_writer:
        assert note.read_bytes() == original
        conflicts = service.config.state_dir / "file-publication-conflicts"
        [copy] = conflicts.rglob(note.name)
        assert copy.read_bytes() == edited
    else:
        assert note.read_bytes() == edited
    assert restarted.get_topic(topic_id)["artifacts"] == [first]
    assert restarted.rebuild_database_from_vault(apply=True)["status"] == "rebuilt"
    [saved] = restarted.get_topic(topic_id)["artifacts"]
    assert saved["id"] == first["id"]
    expected = first["content_markdown"]
    if not legacy_writer:
        expected += "\n\n进程退出后手工补写。\n"
    assert saved["content_markdown"] == expected


@pytest.mark.parametrize("cancel", [False, True])
async def test_worker_removes_orphaned_media_downloads_when_it_recovers_the_job(service, cancel):
    entry = await _capture_entry(service)
    service.database.mark_media_removed(entry.id)
    restore = service.set_entry_favorite(entry.id, True)["restore_job"]
    work_dir = service.config.work_dir / restore.id

    _interrupt_publication(service, """
        class StopDuringDownload:
            async def download(self, url, work_id, target):
                (target / "original.mp4.part").write_bytes(b"incomplete video")
                os._exit(73)

        service.downloader = StopDuringDownload()
        asyncio.run(Worker(service).run_once())
    """)
    assert len(list(work_dir.glob("media-restore-attempt-*/original.mp4.part"))) == 1
    if cancel:
        service.cancel_job(restore.id)
    with service.database.connect() as conn:
        conn.execute(
            "UPDATE jobs_v17 SET lease_expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
            (restore.id,),
        )
    await Worker(service).run_once()
    status = JobStatus.CANCELLED if cancel else JobStatus.COMPLETED
    assert service.get_job(restore.id).status == status
    assert not list(work_dir.glob("media-restore-attempt-*"))


async def test_recovery_keeps_a_detached_downloading_process_directory(service, tmp_path):
    entry = await _capture_entry(service)
    service.database.mark_media_removed(entry.id)
    restore = service.set_entry_favorite(entry.id, True)["restore_job"]
    ready, resume, ended = (tmp_path / name for name in ("ready", "resume", "ended"))
    child_script = dedent("""
        import sys
        import time
        from pathlib import Path

        root, attempt = map(Path, sys.argv[1:3])
        (root / "ready").write_text(str(attempt))
        deadline = time.monotonic() + 10
        while not (root / "resume").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        (attempt / "late.mp4.part").write_bytes(b"partial video from a detached downloader")
        (root / "ended").touch()
    """)
    try:
        _interrupt_publication(service, """
            from douyin_wiki.adapters.media import _run

            root, child_script = Path(sys.argv[2]), sys.argv[3]

            class WaitForChild:
                async def download(self, url, work_id, target):
                    command = [sys.executable, "-c", child_script, str(root), str(target)]
                    asyncio.create_task(asyncio.to_thread(_run, command, timeout=12))
                    while not (root / "ready").exists():
                        await asyncio.sleep(0.02)
                    os._exit(73)

            service.downloader = WaitForChild()
            asyncio.run(Worker(service).run_once())
        """, str(tmp_path), child_script)
        abandoned = Path(ready.read_text())
        with service.database.connect() as conn:
            conn.execute(
                "UPDATE jobs_v17 SET lease_expires_at='2000-01-01T00:00:00+00:00' WHERE id=?",
                (restore.id,),
            )
        finished = await Worker(service).run_once()
        assert finished.id == restore.id and finished.status == JobStatus.COMPLETED
        assert abandoned.is_dir()
        resume.touch()
        async with asyncio.timeout(5):
            while abandoned.exists():
                service.cleanup_stopped_media_restore_attempts()
                await asyncio.sleep(0.02)
        assert ended.is_file()
    finally:
        resume.touch()
        if ready.exists() and not ended.exists():
            async with asyncio.timeout(5):
                while not ended.exists():
                    await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_lost_lease_cannot_publish_entry(service, monkeypatch):
    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    original = service.persist_entry_documents_and_bundle

    def steal(*args, **kwargs):
        with service.database.connect() as conn:
            conn.execute("UPDATE jobs_v17 SET lock_owner='replacement' WHERE id=?", (job.id,))
        return original(*args, **kwargs)

    monkeypatch.setattr(service, "persist_entry_documents_and_bundle", steal)
    await Worker(service).run_once()
    with pytest.raises(JobLeaseLostError):
        await complete_gateway_job(service, job.id)
    assert service.database.list_entries() == []
    assert service.vault.load_entries() == []


@pytest.mark.asyncio
async def test_publication_holds_database_writer_lock(service, monkeypatch):
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    original = service.write_entry_documents
    checked = False

    def publish(*args, **kwargs):
        nonlocal checked
        # Another connection cannot recover or claim the task after validation.
        conn = sqlite3.connect(service.database.path, timeout=0)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                conn.execute("BEGIN IMMEDIATE")
        finally:
            conn.close()
        checked = True
        return original(*args, **kwargs)

    monkeypatch.setattr(service, "write_entry_documents", publish)
    done = await Worker(service).run_once()
    if done.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        done = await complete_gateway_job(service, done.id)
    assert checked
    assert done.status == JobStatus.COMPLETED
    assert len(service.database.list_entries()) == 1


@pytest.mark.parametrize("committed", [False, True])
async def test_interrupted_maintenance_defers_media_disposal_until_commit(
    service, committed, monkeypatch, tmp_path,
):
    entry = await _capture_entry(service)
    expired = entry.model_copy(update={"media_expires_at": datetime.now(UTC) - timedelta(days=1)})
    data = service.database.get_entry_data(entry.id)
    service.database.upsert_entry(expired, data)
    media = Path(data["metadata"]["media_path"])
    source = service.config.vault_path / entry.source_path
    annotated = source.read_bytes() + "\n手写保留\r\n".encode()
    source.write_bytes(annotated)

    _interrupt_publication(service, """
        upsert = service.database.upsert_entry
        def stop(*args, publish_documents, **kwargs):
            def write():
                publish_documents()
                if sys.argv[2] == "False":
                    os._exit(73)
            upsert(*args, publish_documents=write, **kwargs)
            os._exit(73)
        with patch.object(service.database, "upsert_entry", stop):
            service.run_maintenance(apply=True)
    """, str(committed))
    assert not media.exists()
    trash = tmp_path / "simulated-trash"
    monkeypatch.setattr("douyin_wiki.file_publication.send2trash", lambda p: Path(p).rename(trash))
    restarted = DouyinWikiService(service.config)
    restarted.initialize_runtime()
    status = "removed" if committed else "present"
    assert restarted.database.get_entry(entry.id).media_status == status
    assert restarted.vault.load_entries()[0][0].media_status == status
    assert source.read_bytes().endswith("手写保留\r\n".encode())
    if committed:
        assert (trash / media.name).read_bytes() == b"fake video"
    else:
        assert not trash.exists() and media.read_bytes() == b"fake video"
        assert source.read_bytes() == annotated
