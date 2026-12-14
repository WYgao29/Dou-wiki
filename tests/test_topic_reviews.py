"""Topic reviews advance comparisons, ordinary memos never do."""

import pytest

from douyin_wiki import mcp_server
from douyin_wiki.webapp.app import create_app
from tests.support.web import _web_fixture, local_client
from tests.test_topic_changes import _sources, _video


def test_review_memo_and_historical_comparison_survive_rebuild(service):
    first, data = _video(service, "1234567890123456781", "原有发现。")
    service.vault.write_entry(first, data)
    quotes = ["核对原文。", "检查日期。", "列出例外。", "确认来源。"]
    second, data = _video(service, "1234567890123456782", "".join(quotes))
    atom = data["analysis"]["knowledge_atoms"][0]
    data["analysis"]["knowledge_atoms"] = [
        {**atom, "id": f"item-{i}", "quote": text, "statement": text}
        for i, text in enumerate(quotes)
    ]
    service.database.upsert_entry(second, data)
    service.vault.write_entry(second, data)
    tid = service.create_topic("核对", [first.id])["topic"]["id"]
    save = service.save_topic_note
    memo = save(tid, "阅读顺序", confirmed=True, note_type="memo")
    assert service.get_topic(tid)["changes"]["status"] == "no_baseline"
    questions = ["能主动发现错误吗？"]
    first_review = save(tid, "第一次复盘", confirmed=True, note_type="review",
                        open_questions=questions)
    changes = _sources(service, tid, first, second)["changes"]
    assert len(changes["added"]) == 1
    assert [p["quote"] for p in changes["new_evidence"]] == quotes
    assert changes["review_questions"] == questions
    save(tid, "明天再读第二篇", confirmed=True, note_type="memo")
    assert service.get_topic(tid)["changes"] == changes
    latest = save(tid, "第二次复盘", confirmed=True, note_type="review")
    assert latest["open_questions"] == questions
    assert latest["kind"] == memo["kind"] == "note"
    assert service.get_topic(tid)["changes"]["new_evidence"] == []
    service.rebuild_database_from_vault(apply=True)
    assert service.get_topic(tid, baseline_id=first_review["id"])["changes"] == changes
    default = service.get_topic(tid)
    assert default["changes"]["baseline_id"] == latest["id"]
    assert default["changes"]["review_questions"] == questions
    assert [n["note_type"] for n in default["artifacts"]] == ["review", "memo", "review", "memo"]
    save(tid, "已核实", confirmed=True, note_type="review", open_questions=[])
    assert service.get_topic(tid)["changes"]["review_questions"] == []
    assert service.get_topic(tid, baseline_id=latest["id"])["changes"]["review_questions"]


def test_baseline_scope_and_request_identity(service):
    entry, _ = _video(service, "source", "来源。")
    tid, other = [service.create_topic(t, [entry.id])["topic"]["id"] for t in ("甲", "乙")]
    save = service.save_topic_note
    other_note = save(other, "旧版保存方式", confirmed=True)
    assert service.get_topic(other)["changes"]["baseline_id"] == other_note["id"]
    request = dict(confirmed=True, request_id="memo", note_type="memo")
    memo = save(tid, "逐字记录", **request)
    assert save(tid, "逐字记录", **request) == memo
    for invalid in (memo["id"], other_note["id"], "missing", ""):
        with pytest.raises(ValueError, match="复盘"):
            service.get_topic(tid, baseline_id=invalid)
    with pytest.raises(ValueError, match="request_id"):
        save(tid, "逐字记录", **{**request, "note_type": "review"})
    with pytest.raises(ValueError):
        save(tid, "非法", confirmed=True, note_type="other")
    with pytest.raises(ValueError):
        save(tid, "备忘", confirmed=True, note_type="memo", open_questions=["问题"])
    args = dict(confirmed=True, request_id="review", note_type="review")
    review = save(tid, "复盘", open_questions=["待查"], **args)
    with pytest.raises(ValueError, match="request_id"):
        save(tid, "复盘", open_questions=[], **args)
    assert save(tid, "复盘", open_questions=["待查"], **args) == review
    assert len(service.get_topic(tid)["artifacts"]) == 2


def test_existing_notes_keep_original_files_and_comparison_after_upgrade(service):
    entry, data = _video(service, "1234567890123456789", "已经核对。")
    service.vault.write_entry(entry, data)
    tid = service.create_topic("历史复盘", [entry.id])["topic"]["id"]
    legacy = service.save_topic_note(tid, "旧笔记", confirmed=True, request_id="old")
    root = service.config.vault_path / "topics" / tid
    path = root / "artifacts" / f"{legacy['id']}.md"
    # Reproduce the two pre-upgrade documents and schema 16 without the new columns.
    for doc in (path, root / ".data" / "topic.md"):
        doc.write_bytes(b"".join(
            line for line in doc.read_bytes().splitlines(keepends=True)
            if not line.lstrip().startswith((b"note_type:", b"open_questions:"))
        ))
    original = path.read_bytes()
    with service.database.connect() as conn:
        conn.execute("ALTER TABLE topic_artifacts DROP COLUMN note_type")
        conn.execute("ALTER TABLE topic_artifacts DROP COLUMN open_questions_json")
    service.database.initialize()
    assert service.get_topic(tid)["changes"]["baseline_id"] == legacy["id"]
    service.rebuild_database_from_vault(apply=True)
    assert service.save_topic_note(tid, "旧笔记", confirmed=True, request_id="old")["id"] == (
        legacy["id"]
    )
    service.save_topic_note(tid, "后来补充", confirmed=True, note_type="memo")
    service.rebuild_database_from_vault(apply=True)
    assert path.read_bytes() == original
    assert service.get_topic(tid)["changes"]["baseline_id"] == legacy["id"]


def test_memo_can_be_saved_without_enabling_a_source_or_changing_the_review(service):
    entry, _ = _video(service, "paused", "此前的证据。")
    tid = service.create_topic("暂停阅读", [entry.id])["topic"]["id"]
    prior = service.save_topic_note(tid, "首轮", confirmed=True, note_type="review")
    disabled = service.set_topic_sources(tid, [{"entry_id": entry.id, "enabled": False}])
    with pytest.raises(ValueError, match="没有启用的来源"):
        service.save_topic_note(tid, "缺少材料", confirmed=True, note_type="review")
    service.save_topic_note(tid, "下周继续", confirmed=True, note_type="memo")
    current = service.get_topic(tid)
    assert current["topic"]["source_revision"] == disabled["topic"]["source_revision"]
    assert current["changes"] == disabled["changes"]
    assert current["changes"]["baseline_id"] == prior["id"]


async def test_mcp_and_web_select_the_same_review(tmp_path, monkeypatch):
    config, service = _web_fixture(tmp_path)
    monkeypatch.setattr(mcp_server, "_SERVICE", service)
    tid = service.create_topic("季度回顾", ["dy-123"])["topic"]["id"]
    root = f"/api/topics/{tid}"
    params = {"content": "核对来源", "confirmed": True, "note_type": "review"}
    review = await mcp_server.mcp.call_tool("save_topic_note", {
        **params, "topic_id": tid, "open_questions": ["还缺哪些材料？"],
    })
    original = review.structured_content["id"]
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        memo = client.post(f"{root}/notes", json={**params, "note_type": "memo"})
        assert memo.status_code == 201 and memo.json()["note_type"] == "memo"
        assert client.get(root).json()["changes"]["baseline_id"] == original
        assert client.get(root, params={"baseline_id": memo.json()["id"]}).status_code == 400
        assert client.post(f"{root}/notes", json={**params, "note_type": "bad"}).status_code == 422
        latest = client.post(f"{root}/notes", json={**params, "open_questions": []}).json()
        historical = client.get(root, params={"baseline_id": original}).json()["changes"]
        assert historical["review_questions"] == ["还缺哪些材料？"]
        assert client.get(root).json()["changes"]["baseline_id"] == latest["id"]
    result = await mcp_server.mcp.call_tool("get_topic", {"topic_id": tid, "baseline_id": original})
    assert result.structured_content["changes"] == historical
