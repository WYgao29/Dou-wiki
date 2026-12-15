"""Evidence, index upgrade, read isolation, and weekly maintenance regression tests."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest

from douyin_wiki import mcp_server
from douyin_wiki.adapters.embeddings import EmbeddingService
from douyin_wiki.config import EmbeddingSettings
from douyin_wiki.errors import JobStateError
from douyin_wiki.models import InspirationInput
from douyin_wiki.service import DouyinWikiService
from tests.support.retrieval import QUESTIONS, evaluate, seed
from tests.test_quality_baseline_fixes import capture
from tests.test_topic_changes import _video


@pytest.mark.parametrize("quote,expected", [
    ("工期是12小时。", None),
    ("工期是1.2小时。", "工期是1.2 小时。"),
])
def test_analysis_quote_is_read_from_material_even_for_existing_indexes(service, quote, expected):
    entry, data = _video(service, "1234567890123456781", "工期是1.2 小时。")
    atom = data["analysis"]["knowledge_atoms"][0]
    atom.update(statement="耗时评估", quote=quote)
    if expected is None:
        with pytest.raises(JobStateError, match="引文无法"):
            service.submit_analysis(entry.id, data["analysis"], producer="test")

    # Simulate an existing analysis and chunk created before quote validation changed.
    service.database.upsert_entry(entry, data)
    chunks = service.indexer.index_entry(entry, data)
    topic = service.create_topic("工期", [entry.id])["topic"]
    for hits in (
        service.search_knowledge("耗时评估"), service.search_topic(topic["id"], "耗时评估"),
    ):
        hit = next(item for item in hits if item.match_kind == "knowledge_atom")
        assert hit.source_type == "analysis" and hit.source_quote == expected
        assert "耗时评估" in hit.snippet
        if expected is None:
            assert "原文：" not in hit.snippet and quote not in hit.snippet
        else:
            assert f"原文：{expected}" in hit.snippet
    text = next(chunk["text"] for chunk in chunks if chunk["kind"] == "knowledge_atom")
    [related] = service.indexer.find_related_claims(text)
    assert related["source_quote"] == expected


def test_fixed_retrieval_questions(tmp_path):
    from douyin_wiki.config import AppConfig

    service = DouyinWikiService(
        AppConfig(
            vault_path=tmp_path / "vault",
            embeddings=EmbeddingSettings(provider="hash"),
        )
    )
    service.initialize(initialize_git=False)
    assert len(QUESTIONS) == 30
    assert evaluate(service) == []


def test_relaxed_search_rejects_incidental_pairs_in_library_and_topic(service):
    text = "这是软件的成本。初始化设置。调整学习顺序。转账支付手续费。"
    entry, data = _video(service, "noise", text)
    service.indexer.index_entry(entry, data)
    topic = service.create_topic("核对", [entry.id])["topic"]["id"]
    for case in QUESTIONS:
        if case.group == "无答案":
            assert not service.search_knowledge(case.query), case.query
            assert not service.search_topic(topic, case.query), case.query
    assert service.search_knowledge("手续费")[0].entry_id == entry.id


def test_generic_suffix_or_question_opener_cannot_answer_a_different_question(service):
    text = "如何准备咖啡，牛奶的成分是什么？支付手续费怎么算？"
    entry, data = _video(service, "glue", text)
    service.indexer.index_entry(entry, data)
    for query in (
        "土星环 成分", "土星环的成分是什么", "土星环是什么成分", "请问如何清洁滤网",
        "高铁退票 手续费", "高铁 退票 手续费", "高铁退票手续费怎么算",
    ):
        assert not service.search_knowledge(query), query
    assert service.search_knowledge("牛奶的成分")[0].entry_id == entry.id
    assert service.search_knowledge("手续费怎么算")[0].entry_id == entry.id


def test_semantic_ocr_noise_stays_browsable_but_cannot_answer_by_itself(service, monkeypatch):
    entry, _ = _video(service, "screen", "画面演示")
    service.embeddings.provider_name = "sentence-transformers:BAAI/bge-small-zh-v1.5"
    monkeypatch.setattr(service.embeddings, "embed", lambda texts: [[1.0, 0.0]])
    service.database.replace_chunks(entry.id, [
        {"kind": "ocr", "text": "支付手续费", "embedding": [0.57, 0.82]},
    ])
    service.indexer.record_embedding_signature()
    query = "高铁退票手续费是多少"
    assert service.search_knowledge(query) == []
    [weak] = service.search_knowledge(query, entry_ids=[entry.id], scope_cosine_floor=False)
    assert weak.match_method == "semantic_weak"
    [literal] = service.search_knowledge("手续费")
    assert literal.match_method == "fts_strict"
    service.database.replace_chunks(entry.id, [
        {"kind": "ocr", "text": "火车票退订扣费标准", "embedding": [0.84, 0.54]},
    ])
    [paraphrase] = service.search_knowledge(query)
    assert paraphrase.match_method == "semantic"


def test_mixed_queries_retain_product_names_despite_generic_chinese_matches(service):
    product, data = _video(service, "target", "运行MaxKB时使用 Docker，再启动容器。")
    service.indexer.index_entry(product, data)
    noise, data = _video(service, "noise", "前端部署到静态网站，绑定域名。ABCMaxKB 如何部署？")
    data["ocr"] = [{"text": f"MaxKBPro 部署设置 {i}", "timestamp_ms": i} for i in range(65)]
    service.database.upsert_entry(noise, data)
    service.indexer.index_entry(noise, data)
    tid = service.create_topic("部署工具", [product.id, noise.id])["topic"]["id"]
    for query in (
        "MaxKB", "ＭａｘＫＢ", "MaxKB 如何部署", "maxkb怎么部署", "如何部署 MaxKB",
        "ＭａｘＫＢ 如何启动容器", "什么是MaxKB",
    ):
        for hits in (service.search_knowledge(query), service.search_topic(tid, query)):
            assert {hit.entry_id for hit in hits} == {product.id}, query
    assert not service.search_knowledge("FictitiousZX 如何部署")
    service.set_topic_sources(tid, [{"entry_id": noise.id}])
    assert not service.search_topic(tid, "MaxKB 如何部署")
    assert not service.search_topic(tid, "MaxKB")


def test_identifier_after_another_name_in_continuous_chinese_text(service):
    entry, data = _video(service, "joined", "用Docker运行MaxKB时请预留内存。")
    service.indexer.index_entry(entry, data)
    for query in ("MaxKB", "MaxKB 怎么部署"):
        assert {hit.entry_id for hit in service.search_knowledge(query)} == {entry.id}


def test_mixed_text_upgrade_only_rebuilds_lexical_index_once(service):
    entry, data = _video(service, "legacy", "用Docker运行MaxKB时请预留内存。")
    service.indexer.index_entry(entry, data)
    service.indexer.record_embedding_signature()
    db = service.database

    def stored_values(conn):
        return [tuple(row) for row in conn.execute(
            "SELECT c.id, c.text, v.embedding FROM chunks c "
            "JOIN chunk_vectors v ON c.id=v.chunk_id ORDER BY c.id"
        )]

    with db.connect() as conn:
        conn.execute("DELETE FROM index_metadata WHERE key='lexical_version'")
        conn.execute("UPDATE chunks_fts SET text='用 docker运行maxkb时请预留内存'")
        original = stored_values(conn)
    assert original and not db.fts_search('"maxkb"', raw_query="")
    with patch.object(db, "_rebuild_fts_conn", wraps=db._rebuild_fts_conn) as rebuild:
        db.initialize()
        db.initialize()
        rebuild.assert_called_once()
    assert db.fts_search('"maxkb"', raw_query="")
    assert service.search_knowledge("MaxKB 如何部署")[0].entry_id == entry.id
    with db.connect() as conn:
        assert stored_values(conn) == original


def test_semantic_match_without_named_product_is_only_browsable(service, monkeypatch):
    entry, _ = _video(service, "other", "其他产品")
    service.embeddings.provider_name = "sentence-transformers:BAAI/bge-small-zh-v1.5"
    monkeypatch.setattr(service.embeddings, "embed", lambda texts: [[1.0, 0.0]])
    service.database.replace_chunks(entry.id, [
        {"kind": "ocr", "text": "MaxKBPro 部署设置", "embedding": [1.0, 0.0]},
    ])
    service.indexer.record_embedding_signature()
    query = "MaxKB 如何部署"
    assert not service.search_knowledge(query)
    [hit] = service.search_knowledge(query, entry_ids=[entry.id], scope_cosine_floor=False)
    assert hit.match_method == "semantic_weak"
    assert not service.search_knowledge("MaxKB", entry_ids=[entry.id])
    assert not service.search_knowledge("ＭａｘＫＢ")
    # A lone English word may be a translation with no literal match.
    [translated] = service.search_knowledge("deploy")
    assert translated.entry_id == entry.id and translated.match_method == "semantic"


def test_short_general_term_does_not_fill_search_window(service):
    entry, data = _video(service, "reference", "建设知识库前先核对脏数据。")
    service.indexer.index_entry(entry, data)
    noise, data = _video(service, "irrelevant", "今天看 AI 工具。")
    data["ocr"] = [{"text": f"AI 工具 {i}", "timestamp_ms": i * 1000} for i in range(65)]
    service.database.upsert_entry(noise, data)
    service.indexer.index_entry(noise, data)
    tid = service.create_topic("查证", [entry.id, noise.id])["topic"]["id"]
    for query in ("知识库怎么避免脏数据", "AI 知识库怎么避免脏数据",
                  "AI 知识库怎么返回原文出处", "AI 数据质量检查 知识库"):
        assert service.search_knowledge(query, limit=1)[0].entry_id == entry.id
        assert service.search_topic(tid, query, limit=1)[0].entry_id == entry.id
    assert not service.search_knowledge("AI 海水淡化设备报价")
    assert service.search_knowledge("AI")[0].entry_id == noise.id


@pytest.mark.parametrize("precision", ["aligned", "window"])
def test_verified_quote_uses_literal_occurrence_for_context_and_timing(service, precision):
    from douyin_wiki.models import AnalysisResult

    entry, data = _video(service, "literal", "可以直接发布。")
    data["transcript_corrected"] = [
        {"id": 0, "start_ms": 0, "end_ms": 5000, "text": "不可以，直接发布。",
         "timestamp_precision": "window", "alignment_reason": "first"},
        {"id": 1, "start_ms": 5000, "end_ms": 10000, "text": "复核后可以直接发布。",
         "timestamp_precision": precision, "alignment_reason": "second"},
    ]
    data["analysis"]["knowledge_atoms"][0].update(timestamp_ms=4900, statement="审核发布条件")
    analysis = AnalysisResult.model_validate(data["analysis"])
    service.validate_analysis_evidence(analysis, data)
    atom = analysis.knowledge_atoms[0]
    assert atom.timestamp_precision == precision
    if precision == "window":
        assert (atom.timestamp_start_ms, atom.timestamp_end_ms) == (5000, 10000)
    service.database.upsert_entry(entry, data)
    service.indexer.index_entry(entry, data)
    tid = service.create_topic("审核", [entry.id])["topic"]["id"]
    for hits in (
        service.search_knowledge("审核发布条件"), service.search_topic(tid, "审核发布条件"),
    ):
        hit = next(h for h in hits if h.match_kind == "knowledge_atom")
        assert hit.source_context["before"]["text"] == "复核后"
        assert hit.timestamp_ms == 5000
        assert hit.timestamp_precision == precision
        assert hit.transcript_range_ms == (5000, 10000)
        assert (hit.timestamp_start_ms, hit.timestamp_end_ms) == hit.transcript_range_ms
        if precision == "window":
            assert hit.alignment_reason == "second"


async def test_cut_sentence_keeps_quote_and_separate_context_across_readers(
    service, monkeypatch,
):
    monkeypatch.setattr(mcp_server, "_SERVICE", service)
    first, _ = _video(service, "first", "旧资料。")
    tid = service.create_topic("查证", [first.id])["topic"]["id"]
    service.save_topic_note(tid, "旧判断", confirmed=True)
    quote = "检查数据，就可能漏掉错误。"
    entry, data = _video(service, "check", quote)
    data["transcript_corrected"].insert(0, {
        "id": 2, "start_ms": 0, "end_ms": 5000, "timestamp_precision": "window",
        "text": "演示结束。没有提醒它先",
    })
    data["analysis"]["knowledge_atoms"][0]["statement"] = "检查导致漏检"
    service.database.upsert_entry(entry, data)
    service.indexer.index_entry(entry, data)
    service.set_topic_sources(tid, [{"entry_id": first.id}, {"entry_id": entry.id}])
    [point] = service.get_topic(tid)["changes"]["new_evidence"]
    assert point["quote"] == quote and point["timestamp_start_ms"] == 5000
    assert point["source_context"]["before"] == {
        "text": "没有提醒它先", "start_ms": 0, "end_ms": 5000, "timestamp_precision": "window",
    }
    for name, args in (("search_knowledge", {}), ("search_topic", {"topic_id": tid})):
        result = await mcp_server.mcp.call_tool(name, {"query": "检查数据", **args})
        hits = [h for h in result.structured_content["result"] if h["source_quote"] == quote]
        assert {h["source_type"] for h in hits} == {"analysis", "original"}
        for h in hits:
            assert h["source_context"] == point["source_context"]
            assert (h["timestamp_start_ms"], h["timestamp_end_ms"]) == (5000, 15000)
            assert "没有提醒它先" in h["snippet"]


async def test_inspiration_updates_only_its_own_vectors_and_mcp_cites_original(
    service,
    monkeypatch,
    isolated_home,
):
    entry = await capture(service)
    query = "冰岛极光路线"
    with patch.object(service.embeddings, "embed", wraps=service.embeddings.embed) as embed:
        service.add_inspiration(entry.id, InspirationInput(text=query))
    # One new passage, plus the two work-level inputs used only for relations.
    inputs = [text for call in embed.call_args_list for text in call.args[0]]
    assert len(inputs) == 3 and inputs[0] == query
    rows = service.database.fetch_chunks()
    assert all(not row["purposes_text"] for row in rows)
    for row in rows:
        assert (query in row["text"]) == (row["kind"] == "inspiration")
        assert json.loads(row["embedding_json"]) == service.embeddings.embed([row["text"]])[0]
    monkeypatch.setattr(mcp_server, "_service", lambda: service)
    result = await mcp_server.mcp.call_tool("search_knowledge", {"query": query})
    assert not result.is_error
    [hit] = result.structured_content["result"]
    assert hit["source_type"] == "inspiration" and hit["match_field"] == "inspirations"
    assert hit["source_quote"] is None and hit["source_locator"] is None
    result = await mcp_server.mcp.call_tool("search_knowledge", {"query": "一手证据"})
    hits = result.structured_content["result"]
    original = next(hit for hit in hits if hit["source_type"] == "original")
    assert original["original_url"] == entry.original_url
    assert original["source_quote"] == "筛选信息源要看它能否提供一手证据。"
    assert original["source_locator"] == {
        "field": "transcript_corrected",
        "start_ms": 5000,
        "end_ms": 9000,
        "segment_id": 1,
    }
    assert original["timestamp_ms"] == 5000
    assert any(hit["source_type"] == "analysis" for hit in hits)


async def test_legacy_index_replaced_before_lexical_search_and_only_once(service, monkeypatch):
    entry = await capture(service)
    note = "冰岛极光路线"
    entry = entry.model_copy(
        update={
            "inspirations": [InspirationInput(text=note)],
            "tags": ["极地拍摄"],
        }
    )
    data = service.database.get_entry_data(entry.id)
    data["analysis"]["relevance_to_inspiration"] = note
    db = service.database
    db.upsert_entry(entry, data)
    db.set_index_metadata(
        "embedding_signature", service.embeddings.signature().replace("v3:", "v2:")
    )
    with db.connect() as conn:
        conn.execute("UPDATE chunks SET purposes_text=?", (note,))
        conn.execute("DROP TABLE chunk_vectors")
    db.initialize()
    embed = service.embeddings.embed

    def lexical_only(texts, *, persistent=False):
        if persistent:
            return embed(texts, persistent=True)
        return [[0.0] * 128 for _ in texts]

    monkeypatch.setattr(service.embeddings, "embed", lexical_only)
    with patch.object(service.indexer, "index_entry", wraps=service.indexer.index_entry) as index:
        [hit] = service.search_knowledge(note)
        assert hit.source_type == "inspiration" and hit.match_method == "fts_strict"
        [tag] = service.search_knowledge("极地拍摄")
        assert (tag.source_type, tag.match_field, tag.snippet) == ("metadata", "tags", "极地拍摄")
        assert tag.source_quote is None
        assert index.call_count == 1
    assert db.get_index_metadata("embedding_signature") == service.embeddings.signature()
    assert all(not row["purposes_text"] for row in db.fetch_chunks())
    with db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM chunk_vectors").fetchone()[0] == len(
            db.fetch_chunks()
        )


@pytest.mark.parametrize("change", ["note", "model"])
def test_read_snapshot_allows_writes_and_never_mixes_revisions(service, monkeypatch, change):
    seed(service)
    before = service.search_knowledge("一手证据")
    paused, release = threading.Event(), threading.Event()
    original = service.database.vector_batches

    def pause(*args, **kwargs):
        paused.set()
        assert release.wait(10)
        yield from original(*args, **kwargs)

    other = DouyinWikiService(
        service.config,
        embeddings=EmbeddingService(
            EmbeddingSettings(
                provider="hash",
                fallback_dimensions=256 if change == "model" else 128,
            )
        ),
    )
    monkeypatch.setattr(service.database, "vector_batches", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(service.search_knowledge, "一手证据")
        try:
            assert paused.wait(5)
            with other.vault.entry_operations_locked(blocking=False) as acquired:
                assert acquired
            if change == "model":
                assert other.search_knowledge("一手证据")
            else:
                other.add_inspiration("news", InspirationInput(text="回访公告"))
        finally:
            release.set()
        assert pending.result(timeout=5) == before
    if change == "note":
        assert service.search_knowledge("回访公告")[0].snippet == "回访公告"
    else:
        assert service.search_knowledge("一手证据") == before


async def test_unchanged_maintenance_reads_twenty_summaries_once_per_run(service):
    for n in range(20):
        await capture(service, str(7672717300746907000 + n))
    db = service.database
    before = db.fetch_chunks()
    assert len(before) == 160
    saved = [db.get_relations(entry.id) for entry in db.list_entries()]
    with (
        patch.object(db, "fetch_chunks", side_effect=AssertionError("full scan")),
        patch.object(db, "relation_vectors", wraps=db.relation_vectors) as summaries,
        patch.object(service.embeddings, "embed", side_effect=AssertionError("re-embedding")),
    ):
        for n in (1, 2):
            assert service.run_maintenance(apply=True)["relation_updates"] == []
            assert summaries.call_count == n
    assert saved == [db.get_relations(entry.id) for entry in db.list_entries()]
    assert before == db.fetch_chunks()


async def test_changed_relation_updates_without_reindexing_or_losing_reminders(service):
    first = await capture(service)
    second = await capture(service, "7672717300746907079")
    db = service.database
    # Force a semantic match using identical cached source/target vectors.
    with db.connect() as conn:
        conn.execute(
            """UPDATE chunk_vectors SET relation_target=(
               SELECT v.relation_source FROM chunk_vectors v JOIN chunks c ON c.id=v.chunk_id
               WHERE c.entry_id=? AND c.kind='summary')
               WHERE chunk_id=(SELECT id FROM chunks WHERE entry_id=? AND kind='summary')""",
            (first.id, second.id),
        )
        reminders = [tuple(row) for row in conn.execute("SELECT * FROM reminders ORDER BY id")]
    chunks = db.fetch_chunks()
    with patch.object(service.embeddings, "embed", side_effect=AssertionError("re-embedding")):
        assert first.id in service.run_maintenance(apply=True)["relation_updates"]
        assert service.run_maintenance(apply=True)["relation_updates"] == []
    [related] = db.get_relations(first.id)
    assert related["target_entry_id"] == second.id and related["relation_type"] == "semantic"
    assert db.get_entry_data(first.id)["relations"][0]["target_entry_id"] == second.id
    assert db.fetch_chunks() == chunks
    with db.connect() as conn:
        assert reminders == [
            tuple(row) for row in conn.execute("SELECT * FROM reminders ORDER BY id")
        ]


def test_semantic_only_paraphrase_and_weak_web_matches(service, monkeypatch):
    seed(service)
    db = service.database
    service.embeddings.provider_name = "sentence-transformers:BAAI/bge-small-zh-v1.5"
    monkeypatch.setattr(service.embeddings, "embed", lambda texts: [[1.0, 0.0]])
    db.replace_chunks(
        "news",
        [
            {"kind": "inspiration", "text": "冰岛极光路线", "embedding": [0.4, 0.92]},
            {"kind": "transcript", "text": "先看原始资料", "embedding": [0.45, 0.89]},
        ],
    )
    service.indexer.record_embedding_signature()
    opts = {"entry_ids": ["news"], "scope_cosine_floor": False}
    [note] = service.search_knowledge("冰岛极光路线", **opts)
    assert note.source_type == "inspiration"
    assert service.search_knowledge("查证消息真伪", entry_ids=["news"]) == []
    db.replace_chunks(
        "news",
        [
            {"kind": "transcript", "text": "先看原始资料", "embedding": [0.9, 0.44]},
        ],
    )
    [hit] = service.search_knowledge("查证消息真伪", entry_ids=["news"])
    assert hit.match_method == "semantic" and hit.source_type == "original"


def test_disabled_topic_and_image_locator_are_consistent_in_snapshot(service, monkeypatch):
    topic = seed(service)
    service.set_topic_sources(topic, [{"entry_id": "gpu"}, {"entry_id": "news", "enabled": False}])
    get_ids = service.database.enabled_topic_entry_ids

    def change_after_read(topic_id, *, conn):
        enabled = get_ids(topic_id, conn=conn)
        service.set_topic_sources(topic, [{"entry_id": "news"}])
        return enabled

    with monkeypatch.context() as m:
        m.setattr(service.database, "enabled_topic_entry_ids", change_after_read)
        hits = service.search_topic(topic, "Q4量化")
    assert all(hit.entry_id == "gpu" for hit in hits)
    hit = next(hit for hit in hits if hit.image_index == 2)
    assert hit.provenance == "image_ocr" and hit.timestamp_ms is None
    assert hit.source_locator == {"field": "ocr", "index": 1}
    assert service.search_topic(topic, "Q4量化") == []


@pytest.mark.parametrize("query,method,field", [
    ("冰岛极光", "fts_strict", "title"),
    ("冰岛 极光", "fts_strict", "title"),
    ("冰岛极光拍摄方法", "fts_relaxed", "title"),
    ("公司 会计", "fts_strict", "analysis.one_liner"),
    ("会计人员岗位", "fts_relaxed", "analysis.one_liner"),
])
def test_lexical_summary_reports_the_matching_field(service, query, method, field):
    entry, data = _video(service, "1234567890123456781", "其他材料")
    data["analysis"]["one_liner"] = "公司会计流程介绍"
    entry = entry.model_copy(update={"title": "冰岛极光路线"})
    data["analysis"]["title"] = entry.title
    service.database.upsert_entry(entry, data)
    service.indexer.index_entry(entry, data)
    hit = next(r for r in service.search_knowledge(query) if r.match_kind == "summary")
    assert (hit.match_method, hit.match_field) == (method, field)
    assert hit.source_type == ("metadata" if field == "title" else "analysis")
    if field == "title":
        assert hit.snippet == entry.title
