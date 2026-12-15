"""Offline topic comparisons, saved baselines and enabled-source boundaries."""
import json
from datetime import timedelta

import pytest

from douyin_wiki import mcp_server
from tests.test_topics import _add_entry


def _video(service, name, text):
    entry = _add_entry(service, f"dy-{name}", name, text)
    data = service.database.get_entry_data(entry.id)
    data["metadata"] = {"source_kind": "video"}
    data["transcript_corrected"] = [{
        "id": 0, "start_ms": 5000, "end_ms": 15000, "timestamp_precision": "window",
        "text": text,
    }]
    service.database.upsert_entry(entry, data)
    return entry, data


def _sources(service, topic_id, *entries):
    return service.set_topic_sources(topic_id, [{"entry_id": x.id} for x in entries])


def test_saved_baseline_ignores_housekeeping_and_separates_reanalysis(service):
    first, data = _video(service, "first", "先看原始资料。")
    other, _ = _video(service, "other", "再看旁证。")
    result = service.create_topic("变化", [first.id, other.id])
    assert result["changes"]["status"] == "no_baseline"
    topic = result["topic"]
    tid, original = topic["id"], topic["source_revision"]
    request = dict(confirmed=True, request_id="same", expected_revision=original)
    note = service.save_topic_note(tid, "原有判断", **request)
    old_file = service.config.vault_path / "topics" / tid / "artifacts" / (note["id"] + ".md")
    old_content = old_file.read_bytes()
    updated = first.model_copy(update={
        "favorite": True, "tags": ["新标签"], "updated_at": first.updated_at + timedelta(hours=1),
    })
    data.update(inspirations=[{"text": "这是我的想法"}], model="another")
    data["analysis"].update(tags=["新标签"], relevance_to_inspiration="个人判断")
    service.database.upsert_entry(updated, data)
    assert service.get_topic(tid)["topic"]["updated_at"] == topic["updated_at"]
    assert _sources(service, tid, other, updated)["topic"]["source_revision"] == original
    data["analysis"]["knowledge_atoms"][0]["statement"] = "调整措辞"
    service.database.upsert_entry(updated, data)
    value = service.get_topic(tid)
    assert value["topic"]["source_revision"] != original
    assert [e["entry_id"] for e in value["changes"]["reanalyzed"]] == [first.id]
    assert not value["changes"]["new_evidence"] and not value["changes"]["modified"]
    assert service.save_topic_note(tid, "原有判断", **request) == note
    with pytest.raises(ValueError, match="来源已变化"):
        service.save_topic_note(tid, "过时判断", confirmed=True, expected_revision=original)
    data["transcript_corrected"][0]["text"] += "再看实测。"
    atom = data["analysis"]["knowledge_atoms"][0]
    data["analysis"]["knowledge_atoms"].append({
        **atom, "id": "next", "quote": "再看实测。", "statement": "补充实测",
    })
    service.database.upsert_entry(updated, data)
    changes = service.get_topic(tid)["changes"]
    assert [i["quote"] for i in changes["new_evidence"]] == ["再看实测。"]
    assert changes["modified"][0]["entry_id"] == first.id
    assert changes == service.get_topic(tid)["changes"]
    assert old_file.read_bytes() == old_content
    saved = service.save_topic_note(tid, "继续核实", confirmed=True)
    changes = service.get_topic(tid)["changes"]
    assert changes["baseline_id"] == saved["id"] and not changes["new_evidence"]
    assert old_file.read_bytes() == old_content


def test_comparison_uses_two_verified_enabled_sides_and_collapses_repeats(service):
    first, _ = _video(service, "first", "必须联网。")
    second, data = _video(service, "second", "可以离线。")
    repeat, _ = _video(service, "repeat", "必须联网。")
    analysis = data["analysis"]
    analysis["open_questions"] = ["离线能用多久？"]
    conflict = {
        "id": "a", "claim_id": "atom-second", "conflicts_with_entry_id": first.id,
        "conflicts_with_claim_id": "atom-first", "reason": "联网要求不同", "confidence": 0.9,
    }
    analysis["contradictions"] = [
        conflict, {**conflict, "conflicts_with_claim_id": None, "reason": "没有对方原话"},
        {**conflict, "status": "resolved", "reason": "已解决"},
    ]
    service.database.upsert_entry(second, data)
    tid = service.create_topic("联网要求", [first.id])["topic"]["id"]
    service.save_topic_note(tid, "判断先保留", confirmed=True)
    changes = _sources(service, tid, repeat, second, first)["changes"]
    assert [e["quote"] for e in changes["new_evidence"]] == ["可以离线。"]
    assert changes["repeated"][0]["matches"]["entry_id"] == first.id
    assert changes["repeated"][0]["evidence"]["entry_id"] == repeat.id
    pair, = changes["conflicts"]
    assert pair["left"]["quote"] == "可以离线。" and pair["right"]["quote"] == "必须联网。"
    assert pair["left"]["timestamp_precision"] == "window"
    assert pair["left"]["timestamp_end_ms"] == 15000
    assert changes["questions"][0]["entry_id"] == second.id
    service.save_topic_note(tid, "记录有待核实的分歧", confirmed=True)
    result = service.set_topic_sources(tid, [
        {"entry_id": first.id, "enabled": False}, {"entry_id": second.id},
        {"entry_id": repeat.id, "enabled": False},
    ])
    assert result["changes"]["excluded_count"] == 2
    assert not result["changes"]["reanalyzed"]
    assert not result["changes"]["conflicts"]
    assert first.id not in json.dumps(result["changes"])
    assert "必须联网" not in json.dumps(result["changes"], ensure_ascii=False)
    hidden = service.set_topic_sources(tid, [
        {"entry_id": second.id, "enabled": False},
    ])
    assert not any(hidden["changes"][k] for k in ("new_evidence", "questions", "needs_review"))
    data["transcript_corrected"][0]["text"] = "已经改变"
    service.database.upsert_entry(second, data)
    assert service.get_topic(tid)["topic"]["source_revision"] == hidden["topic"]["source_revision"]
    missing = _sources(service, tid, first, second)["changes"]
    assert not missing["conflicts"] and not missing["new_evidence"]
    assert missing["needs_review"][0]["entry_id"] == second.id


def test_comparison_skips_inference_bad_locators_and_expired_evidence(service):
    base, _ = _video(service, "base", "版本一。")
    entry, data = _video(service, "image", "视频里的话。")
    data["metadata"]["post_text"] = "仅供测试的图文"
    data["ocr"] = [{"image_index": 2, "text": "图中有数字 42"}]
    data["analysis"]["knowledge_atoms"] = [
        {"id": "ok", "provenance": "image_ocr", "image_index": 2, "quote": "数字42"},
        {"id": "wrong", "provenance": "image_ocr", "image_index": 3, "quote": "图中有"},
        {"id": "ai", "provenance": "ai_inference", "quote": "数字 42"},
        {"id": "old", "provenance": "post_text", "quote": "仅供测试", "stale": True},
        {"id": "post", "provenance": "post_text", "quote": "测试的图文"},
        {"id": "review", "timestamp_ms": 5000, "quote": "视频里的话。",
         "review_after": "2020-01-01T00:00:00Z"},
        {"id": "expired", "timestamp_ms": 5000, "quote": "视频里的话。",
         "valid_until": "2020-01-01T00:00:00Z"},
        {"id": "far", "timestamp_ms": 120000, "quote": "视频里的话。"},
    ]
    service.database.upsert_entry(entry, data)
    tid = service.create_topic("核对", [base.id])["topic"]["id"]
    service.save_topic_note(tid, "初始", confirmed=True)
    value = _sources(service, tid, base, entry)["changes"]
    assert [e["quote"] for e in value["new_evidence"]] == ["数字 42", "测试的图文"]
    assert value["new_evidence"][0]["image_index"] == 2
    assert {e["reason"] for e in value["needs_review"]} == {
        "已标记过时", "已过有效期", "已到复核时间",
    }
    assert not value["repeated"] and not value["conflicts"]


def test_context_changes_survive_deduplication_and_review(service):
    quote = "可以直接发布。"
    first, _ = _video(service, "first", quote)
    other, data = _video(service, "other", quote)
    data["transcript_corrected"][0]["text"] = "不" + quote
    data["analysis"]["contradictions"] = [{
        "claim_id": "atom-other", "conflicts_with_entry_id": first.id,
        "conflicts_with_claim_id": "atom-first", "reason": "发布条件不同",
    }]
    service.database.upsert_entry(other, data)
    tid = service.create_topic("核对发布条件", [first.id])["topic"]["id"]
    service.save_topic_note(tid, "首轮", confirmed=True)
    changes = _sources(service, tid, first, other)["changes"]
    [point] = changes["new_evidence"]
    assert point["source_context"]["before"]["text"] == "不"
    assert not changes["repeated"]
    [conflict] = changes["conflicts"]
    assert conflict["left"] == point
    assert "source_context" not in conflict["right"]
    service.save_topic_note(tid, "核实后", confirmed=True)
    assert not service.get_topic(tid)["changes"]["needs_review"]
    data["analysis"]["contradictions"] = []
    data["transcript_corrected"][0]["text"] = "现在" + quote
    service.database.upsert_entry(other, data)
    changes = service.get_topic(tid)["changes"]
    [check] = changes["needs_review"]
    assert check["source_context"]["before"]["text"] == "现在"
    assert "前后文" in check["reason"]
    assert not changes["conflicts"] and not changes["new_evidence"]
    service.save_topic_note(tid, "完成复核", confirmed=True)
    assert not service.get_topic(tid)["changes"]["needs_review"]


def test_legacy_note_is_not_a_known_baseline(service):
    first, _ = _video(service, "first", "第一条")
    second, _ = _video(service, "second", "第二条")
    tid = service.create_topic("旧笔记", [first.id])["topic"]["id"]
    saved = service.save_topic_note(tid, "以前写过", confirmed=True)
    old = service.database.get_topic_artifact(saved["id"])
    for version in old.source_revisions:
        version.material_hash = version.analysis_hash = version.quote_hashes = None
    service.database.save_topic_artifact(old)
    service.vault.write_topic(service.database.get_topic(tid), [old], {first.id: first})
    path = service.config.vault_path / "topics" / tid / "artifacts" / f"{old.id}.md"
    original = path.read_bytes().replace(b"---\n", b"---\ncustom: preserve\n", 1)
    path.write_bytes(original)
    changes = _sources(service, tid, first, second)["changes"]
    assert changes["status"] == "legacy" and not changes["new_evidence"]
    assert path.read_bytes() == original
    assert service.vault.load_topics()[0][1][0].content_markdown == "以前写过"
    service.save_topic_note(tid, "新的比较起点", confirmed=True)
    assert path.read_bytes() == original
    assert service.get_topic(tid)["changes"]["status"] == "compared"


def test_rebuild_filling_legacy_analysis_defaults_is_not_a_change(service):
    entry, data = _video(service, "1234567890123456789", "老版本引句")
    data["analysis"] = {
        "title": "旧资料", "one_liner": "老版本引句",
        "knowledge_atoms": [{"id": "a", "statement": "老版本引句", "quote": "老版本引句",
                             "timestamp_ms": 5000}],
    }
    service.database.upsert_entry(entry, data)
    service.vault.write_entry(entry, data)
    topic = service.create_topic("旧版分析", [entry.id])["topic"]
    service.save_topic_note(topic["id"], "原有笔记", confirmed=True)
    service.rebuild_database_from_vault(apply=True)
    after = service.get_topic(topic["id"])
    assert after["topic"]["source_revision"] == topic["source_revision"]
    assert not after["changes"]["reanalyzed"] and not after["changes"]["modified"]


async def test_mcp_version_survives_rebuild_and_cross_segment_quote(service, monkeypatch):
    monkeypatch.setattr(mcp_server, "_SERVICE", service)
    entry, data = _video(service, "1234567890123456789", "先做准备")
    service.vault.write_entry(entry, data)
    tid = service.create_topic("跨段核对", [entry.id])["topic"]["id"]
    initial = mcp_server.get_topic(tid)
    saved = await mcp_server.mcp.call_tool("save_topic_note", {
        "topic_id": tid, "confirmed": True, "content": "第一次",
        "expected_revision": initial["topic"]["source_revision"],
    })
    assert not saved.is_error
    data["transcript_corrected"].append({
        "id": 1, "text": "再开始测试", "start_ms": 15000, "end_ms": 30000,
    })
    data["analysis"]["knowledge_atoms"][0]["quote"] = "准备再开始"
    service.database.upsert_entry(entry, data)
    service.vault.write_entry(entry, data)
    expected = service.get_topic(tid)["changes"]
    assert expected["new_evidence"][0]["timestamp_end_ms"] == 30000
    service.rebuild_database_from_vault(apply=True)
    assert mcp_server.get_topic(tid)["changes"] == expected


def test_action_change_invalidates_draft_and_survives_rebuild(service):
    entry, data = _video(service, "1234567890123456781", "固定时间整理。")
    data["analysis"]["actions"] = ["每个工作日整理一份筛选结果"]
    service.vault.write_entry(entry, data)
    service.submit_analysis(entry.id, data["analysis"], producer="test")
    topic = service.create_topic("整理", [entry.id])["topic"]
    tid = topic["id"]
    service.save_topic_note(tid, "按工作日整理", confirmed=True)
    before = topic["source_revision"]
    updated = {**data["analysis"], "actions": ["每周末整理一份筛选结果"]}
    service.submit_analysis(entry.id, updated, producer="test")
    result = service.get_topic(tid)
    assert result["topic"]["source_revision"] != before
    assert [s["entry_id"] for s in result["changes"]["reanalyzed"]] == [entry.id]
    assert not result["changes"]["modified"]
    with pytest.raises(ValueError, match="专题来源已变化"):
        service.save_topic_note(tid, "旧草稿", confirmed=True, expected_revision=before)
    assert service.rebuild_database_from_vault(apply=True)["status"] == "rebuilt"
    assert service.get_topic(tid)["topic"]["source_revision"] == result["topic"]["source_revision"]


def test_only_known_action_history_is_compared(service):
    entry, data = _video(service, "first", "整理资料。")
    data["analysis"]["actions"] = ["每周检查"]
    service.database.upsert_entry(entry, data)
    tid = service.create_topic("旧专题", [entry.id])["topic"]["id"]
    saved = service.save_topic_note(tid, "以前的笔记", confirmed=True)
    assert "actions_hash" not in saved["source_revisions"][0]
    note = service.database.get_topic_artifact(saved["id"])
    note.source_revisions[0].actions_hash = None
    service.database.save_topic_artifact(note)
    assert not service.get_topic(tid)["changes"]["reanalyzed"]
    service.save_topic_note(tid, "新的比较起点", confirmed=True)
    data["analysis"]["actions"] = []
    service.database.upsert_entry(entry, data)
    assert service.get_topic(tid)["changes"]["reanalyzed"][0]["entry_id"] == entry.id


def test_same_statement_different_quotes_remain_new_evidence(service):
    items = []
    for name, quote in (("first", "保修期是1年。"), ("next", "保修期延长到3年。"),
                        ("same", "保修期延长到3年。")):
        entry, data = _video(service, name, quote)
        data["analysis"]["knowledge_atoms"][0]["statement"] = "产品提供保修。"
        service.database.upsert_entry(entry, data)
        items.append(entry)
    tid = service.create_topic("保修", [items[0].id])["topic"]["id"]
    service.save_topic_note(tid, "一年", confirmed=True)
    changes = _sources(service, tid, *items)["changes"]
    assert [e["quote"] for e in changes["new_evidence"]] == ["保修期延长到3年。"]
    assert [r["basis"] for r in changes["repeated"]] == ["statement", "quote"]
    assert not changes["conflicts"]
