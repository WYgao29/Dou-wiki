"""User annotations, legacy notes and saves racing a source publication."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from douyin_wiki import file_publication, mcp_server
from douyin_wiki.errors import SourceConflictError
from douyin_wiki.models import InspirationInput
from douyin_wiki.service import DouyinWikiService
from douyin_wiki.webapp.app import create_app
from douyin_wiki.webapp.catalog import LibraryCatalog
from tests.support.web import local_client
from tests.test_publication_transactions import _capture_entry, _interrupt_publication


def _legacy_page(service, entry) -> bytes:
    data = service.database.get_entry_data(entry.id)
    return service.vault._render_source(entry, data).encode()


@pytest.mark.parametrize("legacy", [True, False])
async def test_annotations_survive_favorites_analysis_maintenance_and_rebuild(service, legacy):
    entry = await _capture_entry(service)
    root = service.config.vault_path
    path = root / entry.source_path
    raw = root / entry.raw_path
    evidence = raw.read_bytes()
    original = _legacy_page(service, entry) if legacy else path.read_bytes()
    head = "# 我的批注\r\n\r\n  看完再决定。  \r\n\r\n".encode()
    tail = "\r\n## 后记\n\n    保留缩进和行尾。  \r\n".encode()
    prop = "personal: '09:30'  # 自定义属性\r\n".encode()
    original = original.replace(b"---\n", b"---\n" + prop, 1)
    original = original.replace(b"\n---\n", b"\n---\n" + head, 1) + tail
    path.write_bytes(original)
    for value in [True, False]:
        service.set_entry_favorite(entry.id, value)
        assert path.read_bytes().split(b"\n---\n", 1)[1] == original.split(b"\n---\n", 1)[1]
        assert prop in path.read_bytes()
    service.add_inspiration(entry.id, InspirationInput(text="比较两家媒体的消息来源"))
    assert b"douyin-wiki:generated:start" in path.read_bytes()
    data = service.database.get_entry_data(entry.id)
    updated = {**data["analysis"], "title": "换个标题", "one_liner": "核对消息来源"}
    service.submit_analysis(entry.id, updated, producer="test")
    data = service.database.get_entry_data(entry.id)
    data["analysis"]["claims"][0]["valid_until"] = "2020-01-01T00:00:00+00:00"
    service.database.upsert_entry(service.database.get_entry(entry.id), data)
    assert service.run_maintenance(apply=True)["stale_chunks"] == 1
    service.initialize_runtime()
    for snippet in (head, tail, prop, "核对消息来源".encode()):
        assert path.read_bytes().count(snippet) == 1
    assert raw.read_bytes() == evidence
    assert service.rebuild_database_from_vault(apply=True)["status"] == "rebuilt"
    assert service.database.get_entry(entry.id).title == "换个标题"
    catalog = LibraryCatalog(root, service.database)
    catalog.refresh()
    assert catalog.get(entry.id).title == "换个标题"
    assert "我的批注" in catalog.get(entry.id).body_markdown
    assert "douyin-wiki:generated" not in catalog.get(entry.id).body_markdown


@pytest.mark.parametrize("legacy", [True, False])
async def test_modified_generated_text_preserves_both_versions_and_reports_paths(service, legacy):
    entry = await _capture_entry(service)
    root = service.config.vault_path
    path = root / entry.source_path
    original = _legacy_page(service, entry) if legacy else path.read_bytes()
    edited = original.replace(b"## ", "亲手改写\n## ".encode(), 1)
    path.write_bytes(edited)
    service.set_entry_favorite(entry.id, True)
    before = path.read_bytes()
    assert "亲手改写".encode() in before
    text = "尚未发布的新灵感"
    app = create_app(service.config, service=service, start_watcher=False)
    with local_client(app) as client:
        response = client.post("/api/inspirations/confirm", json={
            "entry_id": entry.id, "text": text, "confirmed": True,
        })
    assert response.status_code == 409
    details = response.json()
    assert details["source_path"] == entry.source_path
    assert details["pending_path"] in details["detail"]
    assert text in (root / details["pending_path"]).read_text()
    assert path.read_bytes() == before
    assert service.database.get_entry(entry.id).inspirations == []
    assert service.database.fts_search('"新灵"', raw_query=text) == []
    assert not (service.config.state_dir / "file-publication").exists()
    with (
        patch.object(mcp_server, "_SERVICE", service),
        pytest.raises(mcp_server.ToolError) as error,
    ):
        await mcp_server.mcp.call_tool("add_inspiration", {
            "entry_id": entry.id, "text": text,
        })
    conflict = json.loads(str(error.value))["error"]
    assert conflict["code"] == "source_conflict"
    assert conflict["details"]["source_path"] == entry.source_path
    assert (root / conflict["details"]["pending_path"]).is_file()
    assert path.read_bytes() == before


@pytest.mark.parametrize("phase", ["before_move", "at_install", "after_install"])
async def test_editor_saving_while_inspiration_is_published(service, monkeypatch, phase):
    entry = await _capture_entry(service)
    root = service.config.vault_path
    path = root / entry.source_path
    edited = path.read_bytes() + "\n编辑器延迟保存的批注。  \r\n".encode()
    rename = Path.rename
    install = file_publication.install_exclusive

    def move(source, target):
        if source == path and phase == "before_move":
            path.write_bytes(edited)
        return rename(source, target)

    def put(source, target):
        if target == path and phase == "at_install":
            path.write_bytes(edited)
        install(source, target)
        if target == path and phase == "after_install":
            path.write_bytes(edited)

    monkeypatch.setattr(Path, "rename", move)
    monkeypatch.setattr(file_publication, "install_exclusive", put)
    inspiration = InspirationInput(text="本次补充")
    if phase == "after_install":
        service.add_inspiration(entry.id, inspiration)
    else:
        with pytest.raises(SourceConflictError) as error:
            service.add_inspiration(entry.id, inspiration)
        assert path.read_bytes() == edited
        assert inspiration.text in (root / error.value.details["pending_path"]).read_text()
        assert service.database.get_entry(entry.id).inspirations == []
        monkeypatch.undo()
        service.add_inspiration(entry.id, inspiration)
    assert service.database.get_entry(entry.id).inspirations == [inspiration]
    assert inspiration.text in path.read_text()
    assert path.read_bytes().endswith("编辑器延迟保存的批注。  \r\n".encode())


@pytest.mark.parametrize("committed", [True, False])
async def test_editor_addition_during_outage_is_preserved_on_correct_revision(service, committed):
    entry = await _capture_entry(service)
    source = service.config.vault_path / entry.source_path
    before = source.read_bytes()
    _interrupt_publication(service, """
        from douyin_wiki.models import InspirationInput
        persist = service.database.persist_entry_bundle
        def stop(*args, publish_documents, **kwargs):
            def write():
                publish_documents()
                if sys.argv[3] == "False":
                    os._exit(73)
            persist(*args, publish_documents=write, **kwargs)
            os._exit(73)
        with patch.object(service.database, "persist_entry_bundle", stop):
            service.add_inspiration(sys.argv[2], InspirationInput(text="中断保存"))
    """, entry.id, str(committed))
    proposed = source.read_bytes()
    assert proposed != before
    addition = "\r\n中断期间手写的批注。  \r\n".encode()
    # An editor may save an older buffer after SQLite committed, or vice versa.
    source.write_bytes((before if committed else proposed) + addition)
    restarted = DouyinWikiService(service.config)
    restarted.initialize_runtime()
    assert source.read_bytes() == (proposed if committed else before) + addition
    restarted.set_entry_favorite(entry.id, True)
    assert source.read_bytes().endswith(addition)
    assert ("中断保存" in source.read_text()) == committed
    assert bool(restarted.database.get_entry(entry.id).inspirations) == committed


def test_unversioned_import_keeps_entire_user_body_once_on_reanalysis(tmp_path):
    from tests.support.web import _web_fixture

    config, service = _web_fixture(tmp_path)
    path = config.vault_path / service.database.get_entry("dy-123").source_path
    original = path.read_bytes().split(b"\n---\n", 1)[1]
    for title in ("第一次分析", "第二次分析"):
        service.submit_analysis("dy-123", {"title": title, "tags": ["手冲"]}, producer="test")
        assert path.read_bytes().endswith(original)
        assert path.read_bytes().count(original) == 1
        assert path.read_text().count("## 原有正文") == 1
        assert service.vault.load_entries()[0][0].title == title


async def test_startup_does_not_translate_handwritten_dates_or_inline_properties(service):
    entry = await _capture_entry(service)
    source = service.config.vault_path / entry.source_path
    timestamp = "2026-08-23T08:40:41+00:00"
    note = f"\r\n## {timestamp} · 个人日记  \r\n- 最近同步：{timestamp}\r\n".encode()
    extra = f"review_at: '{timestamp}'  # 我的计划\r\n".encode()
    original = source.read_bytes().replace(b"\n", b"\r\n")
    original = original.replace("status: 正常".encode(), b"status: active")
    original = original.replace(b"favorite: false", b"favorite: false  # keep me")
    source.write_bytes(original.replace(b"---\r\n", b"---\r\n" + extra, 1) + note)
    service.initialize_runtime()
    service.set_entry_favorite(entry.id, True)
    service.add_inspiration(entry.id, InspirationInput(text="过一周看"))
    saved = source.read_bytes()
    assert b"favorite: true  # keep me\r\n" in saved
    assert "status: 正常\r\n".encode() in saved
    assert saved.endswith(note) and extra in saved


async def test_writes_through_old_file_descriptor_are_merged_during_commit(service, monkeypatch):
    entry = await _capture_entry(service)
    source = service.config.vault_path / entry.source_path
    note = "\r\n原窗口补写。\r\n".encode()
    append_log = service.vault.append_log
    with source.open("ab") as editor:
        def write(*args, **kwargs):
            editor.write(note)
            editor.flush()
            return append_log(*args, **kwargs)
        monkeypatch.setattr(service.vault, "append_log", write)
        service.add_inspiration(entry.id, InspirationInput(text="新灵感"))
    assert source.read_bytes().endswith(note)
    assert "新灵感" in source.read_text()


async def test_tag_rename_then_reanalysis_preserves_page_and_rebuild(service):
    entry = await _capture_entry(service)
    path = service.config.vault_path / entry.source_path
    service.tags.rename(entry.tags[0], "调整后的标签")
    assert "调整后的标签" in path.read_text()
    custom = "custom: '保留'  # 个人字段\n"
    note = "\n\n手写补充。\n"
    path.write_text(path.read_text().replace("---\n", "---\n" + custom, 1) + note)
    analysis = service.database.get_entry_data(entry.id)["analysis"]
    service.submit_analysis(
        entry.id, {**analysis, "tags": ["新分析标签"], "one_liner": "重新整理"}, producer="test",
    )
    assert custom in path.read_text() and path.read_text().endswith(note)
    assert "新分析标签" in path.read_text()
    assert service.rebuild_database_from_vault(apply=True)["status"] == "rebuilt"
    assert service.database.get_entry(entry.id).tags == ["新分析标签"]


def test_inline_tag_list_keeps_comments_and_windows_line_endings():
    from douyin_wiki.source_document import update_properties

    text = '---\r\ntags: ["旧标签"] # 分类\r\nowner: 我\r\n---\r\n正文\r\n'
    assert update_properties(text, {"tags": ["新标签"]}) == text.replace("旧标签", "新标签")


@pytest.mark.parametrize("conflict_index", [0, 1])
def test_maintenance_isolates_handwritten_conflict(service, conflict_index):
    from tests.test_topic_changes import _video

    entries = []
    for i in range(2):
        entry, data = _video(service, str(1234567890123456781 + i), f"旧观点{i}。")
        data["analysis"]["knowledge_atoms"][0]["valid_until"] = "2020-01-01T00:00:00Z"
        service.database.upsert_entry(entry, data)
        service.vault.write_entry(entry, data)
        entries.append(entry)
    blocked = entries[conflict_index]
    remaining = entries[1 - conflict_index]
    root = service.config.vault_path
    page = root / blocked.source_path
    original = page.read_text()
    edited = original.replace("## ", "手工修订\n## ", 1)
    page.write_text(edited)
    report = service.run_maintenance(apply=True)
    assert report["stale_chunks"] == 1
    [conflict] = report["source_conflicts"]
    assert conflict["entry_id"] == blocked.id
    assert conflict["source_path"] == blocked.source_path
    assert (root / conflict["pending_path"]).is_file()
    [summary] = (root / "wiki/syntheses").glob("维护报告 *.md")
    assert conflict["pending_path"] in summary.read_text()
    assert page.read_text() == edited
    assert not service.database.get_entry_data(blocked.id)["analysis"]["knowledge_atoms"][0].get(
        "stale"
    )
    assert service.database.get_entry_data(remaining.id)["analysis"]["knowledge_atoms"][0]["stale"]
    assert not any(
        hit.match_kind == "knowledge_atom" and hit.entry_id == remaining.id
        for hit in service.search_knowledge("旧观点")
    )
    assert not (service.config.state_dir / "file-publication").exists()
    page.write_text(original)
    retry = service.run_maintenance(apply=True)
    assert retry["stale_chunks"] == 1 and not retry["source_conflicts"]
