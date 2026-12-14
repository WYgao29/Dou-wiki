"""Materials, retention snapshots and search boundaries from deployment feedback."""

import math
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from douyin_wiki.errors import ExternalToolError
from douyin_wiki.models import CaptureOptions, EntryRecord, RetentionPolicy
from douyin_wiki.search import KnowledgeSearch
from douyin_wiki.time_utils import utc_now
from douyin_wiki.webapp.app import create_app
from douyin_wiki.worker import Worker
from tests.support.web import local_client
from tests.test_service import complete_gateway_job
from tests.test_video_detail import video_fixture


def test_keyframe_policy_changes_capture_sharing_but_legacy_flags_do_not():
    regular = CaptureOptions(retention="temporary", keep_keyframes=False)
    preserve = CaptureOptions(retention="temporary", keep_keyframes=True)
    assert regular.processing_key() != preserve.processing_key()
    assert CaptureOptions(keep_keyframes=None).processing_key() == regular.processing_key()
    assert CaptureOptions(retention="keep", keep_keyframes=False).processing_key() == (
        CaptureOptions(retention="keep", keep_keyframes=True).processing_key()
    )


def test_new_capture_snapshots_configured_frame_policy(service):
    service.config.media.keep_keyframes = True
    saved = service.capture_douyin("https://www.douyin.com/video/1234567890123456789")
    assert saved.request.options.keep_keyframes is True
    service.config.media.keep_keyframes = False
    assert service.get_job(saved.id).request.options.keep_keyframes is True


def test_article_lists_only_existing_keyframes_owned_by_this_work(tmp_path):
    config, service, video = video_fixture(tmp_path)
    frames = video.parent / "frames"
    frames.mkdir()
    frame = frames / "frame-0000001200.jpg"
    frame.write_bytes(b"frame")
    other = config.vault_path / "raw/assets/456/frames/frame-0000001200.jpg"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"other work")
    linked = frames / "frame-0000002400.jpg"
    linked.symlink_to(other)
    data = service.database.get_entry_data("dy-123")
    data["frames"] = [
        {"path": str(path.relative_to(config.vault_path)), "timestamp_ms": 1200}
        for path in [frame, other, linked, frames / "missing.jpg"]
    ]
    service.database.upsert_entry(service.database.get_entry("dy-123"), data)
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        result = client.get("/api/articles/dy-123").json()
    assert len(result["keyframes"]) == 1
    assert result["keyframes"][0]["timestamp_ms"] == 1200
    assert result["keyframes"][0]["url"].startswith("/media/raw/assets/123/frames/")
    assert str(config.vault_path) not in str(result["keyframes"])


@pytest.mark.parametrize("keep", [False, True])
def test_expired_video_retains_only_snapshotted_frames(tmp_path, monkeypatch, keep):
    config, service, video = video_fixture(tmp_path)
    frame = video.parent / "frames/frame-0000001200.jpg"
    frame.parent.mkdir()
    frame.write_bytes(b"frame")
    entry = service.database.get_entry("dy-123").model_copy(
        update={
            "retention": RetentionPolicy.TEMPORARY,
            "media_expires_at": utc_now() - timedelta(days=1),
        }
    )
    data = service.database.get_entry_data(entry.id)
    data["media_policy"] = {"keep_keyframes": keep}
    service.database.upsert_entry(entry, data)
    trash = tmp_path / "trash"
    trash.mkdir()
    monkeypatch.setattr(
        "douyin_wiki.service_maintenance.send2trash",
        lambda value: shutil.move(value, trash / Path(value).name),
    )
    preview = service.run_maintenance(apply=False)
    assert preview["media_candidates"] == [entry.id]
    assert preview["keyframes_retained"] == ([entry.id] if keep else [])
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        displayed = client.post("/api/system/maintenance", json={"confirmed": False}).json()
    assert ("关键帧" in " ".join(displayed["will_keep"])) == keep
    assert video.exists() and frame.exists()
    service.config.media.keep_keyframes = not keep
    service.run_maintenance(apply=True)
    assert not video.exists()
    assert frame.exists() == keep
    assert service.database.get_entry(entry.id).media_status == "removed"


def test_recent_search_skips_notes_without_captured_time(tmp_path):
    config, service, _ = video_fixture(tmp_path)
    undated = config.vault_path / "wiki" / "sources" / "无日期_7123456789012345.md"
    undated.write_text(
        "---\ntype: source\ntitle: 无采集时间\n---\n# 无采集时间\n\n自然采光让房间更亮。\n",
        encoding="utf-8",
    )
    captured = utc_now().astimezone().isoformat()
    recent = config.vault_path / "wiki" / "sources" / "近日_7123456789012346.md"
    recent.write_text(
        "---\n"
        "type: source\n"
        "title: 近日资料\n"
        f"captured: '{captured}'\n"
        "---\n# 近日资料\n\n自然采光让房间更亮。\n",
        encoding="utf-8",
    )
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        recent_page = client.get(
            "/api/library/search", params={"q": "自然采光", "section": "recent"}
        )
        assert recent_page.status_code == 200
        recent_ids = [item["entry_id"] for item in recent_page.json()["items"]]
        assert "dy-7123456789012345" not in recent_ids
        assert recent_ids == ["dy-7123456789012346"]
        everything = client.get("/api/library/search", params={"q": "自然采光", "section": "all"})
    assert everything.status_code == 200
    assert "dy-7123456789012345" in [item["entry_id"] for item in everything.json()["items"]]


def test_semantic_search_unavailable_returns_keyword_results_with_notice(tmp_path):
    config, service, _ = video_fixture(tmp_path)
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        response = client.get("/api/library/search", params={"q": "本地资料"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["mode"] == "keyword"
    assert payload["notice"]
    assert [item["entry_id"] for item in payload["items"]] == ["dy-123"]


@pytest.mark.parametrize(
    "failure",
    [
        ExternalToolError("模型不可用"),
        sqlite3.OperationalError("索引不可读"),
        ValueError("无效向量"),
    ],
)
def test_semantic_search_read_failure_returns_keyword_results(tmp_path, monkeypatch, failure):
    config, service, _ = video_fixture(tmp_path)
    service.embeddings.provider_name = "sentence-transformers:test"
    monkeypatch.setattr(service.embeddings, "signature", lambda: "test")

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(service, "search_knowledge", fail)
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        result = client.get("/api/library/search", params={"q": "本地资料"}).json()
    assert result["mode"] == "keyword"
    assert [item["entry_id"] for item in result["items"]] == ["dy-123"]
    assert result["notice"]


def test_semantic_search_applies_scope_before_ranking_and_never_expands_empty_topic(
    tmp_path, monkeypatch
):
    from douyin_wiki.models import Evidence
    from tests.test_tags import source

    config, service, _ = video_fixture(tmp_path)
    source(service, "1000", ["其他"], managed=True)
    service.embeddings.provider_name = "sentence-transformers:test"
    monkeypatch.setattr(service.embeddings, "signature", lambda: "test")
    calls = []

    def search(query, *, entry_ids, limit, scope_cosine_floor=True):
        assert scope_cosine_floor is False
        calls.append(entry_ids)
        return [
            Evidence(
                entry_id=entry_id,
                snippet="窗边布局使房间明亮。",
                timestamp_ms=1200,
                original_url="https://www.douyin.com/video/123",
                status="active",
                confidence=0.9,
            )
            for entry_id in ["dy-1000", "dy-123"]
        ]

    monkeypatch.setattr(service, "search_knowledge", search)
    topic_id = service.create_topic("空范围", entry_ids=["dy-123"])["topic"]["id"]
    service.set_topic_sources(topic_id, [{"entry_id": "dy-123", "enabled": False}])
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        result = client.get("/api/library/search", params={"q": "自然采光", "tag": "咖啡"}).json()
        assert result["mode"] == "semantic"
        assert [item["entry_id"] for item in result["items"]] == ["dy-123"]
        assert result["truncated"] is False
        assert result["total"] == 1
        assert result["items"][0]["search_evidence"][0]["timestamp_ms"] == 1200
        assert calls == [["dy-123"]]
        result = client.get(
            "/api/library/search", params={"q": "自然采光", "topic_id": topic_id}
        ).json()
        assert result["items"] == []
        assert result["truncated"] is False
        assert result["total"] == 0
        assert len(calls) == 1


def test_library_search_unknown_topic_is_not_found(tmp_path):
    config, service, _ = video_fixture(tmp_path)
    app = create_app(
        config,
        config_path=config.vault_path / "unused-config.toml",
        service=service,
        start_watcher=False,
    )
    with local_client(app) as client:
        response = client.get(
            "/api/library/search", params={"q": "任意词", "topic_id": "不存在"}
        )
    assert response.status_code == 404
    assert "专题不存在" in response.json()["detail"]


def test_knowledge_search_keeps_scoped_weak_vector_hits(service, monkeypatch):
    now = datetime.now(UTC)
    entry = EntryRecord(
        id="dy-weak",
        video_id="weak1",
        title="弱命中",
        original_url="https://www.douyin.com/video/weak1",
        canonical_url="https://www.douyin.com/video/weak1",
        raw_path="raw/weak.md",
        source_path="wiki/sources/weak.md",
        status="active",
        media_status="present",
        retention=RetentionPolicy.KEEP,
        created_at=now,
        updated_at=now,
    )
    service.database.upsert_entry(entry, {"metadata": {"title": "弱命中"}, "analysis": {}})
    service.database.replace_chunks(
        entry.id,
        [
            {
                "id": "chunk-transcript",
                "kind": "transcript",
                "text": "自然采光让房间更亮",
                "embedding": [1.0, 0.0],
                "purposes_text": "",
            }
        ],
    )
    search = KnowledgeSearch(service.database, service.embeddings)

    def hits(vector, entry_ids=None, *, scope_cosine_floor=True):
        monkeypatch.setattr(service.embeddings, "embed", lambda texts, **kwargs: [vector])
        return search.search(
            "qqqvquerytoken",
            entry_ids=entry_ids,
            limit=10,
            scope_cosine_floor=scope_cosine_floor,
        )

    weak = [0.45, math.sqrt(1 - 0.45 * 0.45)]
    assert hits(weak, [entry.id]) == []
    assert [item.entry_id for item in hits(weak, [entry.id], scope_cosine_floor=False)] == [
        entry.id
    ]
    assert hits([0.20, math.sqrt(1 - 0.04)]) == []
    assert [item.entry_id for item in hits(weak)] == [entry.id]

    service.database.replace_chunks(
        entry.id,
        [
            {
                "id": "chunk-atom",
                "kind": "knowledge_atom",
                "text": "完全无关的原子正文",
                "embedding": [1.0, 0.0],
                "purposes_text": "",
            }
        ],
    )
    assert hits([0.0, 1.0], [entry.id], scope_cosine_floor=False) == []


def test_semantic_search_reports_the_page_cap_without_a_score_floor(tmp_path, monkeypatch):
    from douyin_wiki.models import Evidence
    from tests.test_tags import source

    config, service, _ = video_fixture(tmp_path)
    for work_id in ("1001", "1002", "1003"):
        source(service, work_id, ["咖啡"], managed=True)
    service.embeddings.provider_name = "sentence-transformers:test"
    monkeypatch.setattr(service.embeddings, "signature", lambda: "test")
    mode = {"saturated": False}
    seen = {}

    def search(query, *, entry_ids, limit, scope_cosine_floor=True):
        assert scope_cosine_floor is False
        seen["ids"] = list(entry_ids)
        seen["limit"] = limit
        page = sorted(entry_id for entry_id in entry_ids if entry_id != "dy-123")[:2]
        chosen = page if mode["saturated"] else list(entry_ids)
        repeats = limit if mode["saturated"] else 1
        rows = []
        for _ in range(repeats):
            for entry_id in chosen:
                rows.append(
                    Evidence(
                        entry_id=entry_id,
                        snippet="低分证据仍应出现。",
                        match_method="semantic_weak",
                        timestamp_ms=1200,
                        original_url="https://www.douyin.com/video/123",
                        status="active",
                        confidence=0.01,
                        score=0.01,
                    )
                )
                if mode["saturated"] and len(rows) >= limit:
                    return rows
        return rows

    monkeypatch.setattr(service, "search_knowledge", search)
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        capped = client.get("/api/library/search", params={"q": "采光", "limit": 2}).json()
        assert capped["mode"] == "semantic"
        assert capped["truncated"] is True
        assert capped["total"] == len(seen["ids"]) > 2
        assert seen["limit"] == 6
        assert len(capped["items"]) == 2
        assert "仅列出相近内容" in capped["notice"]
        assert "显示前 2 条" in capped["notice"]
        assert all(item["search_evidence"][0]["score"] == 0.01 for item in capped["items"])
        mode["saturated"] = True
        saturated = client.get("/api/library/search", params={"q": "采光", "limit": 2}).json()
    assert saturated["truncated"] is True
    assert saturated["total"] == 2
    assert "仅列出相近内容" in saturated["notice"]
    assert len(saturated["items"]) == 2
    assert "显示前 2 条" in saturated["notice"]
    assert {item["entry_id"] for item in saturated["items"]} == {"dy-1001", "dy-1002"}


def test_semantic_search_marks_a_duplicate_filled_short_page_as_truncated(
    tmp_path, monkeypatch
):
    from douyin_wiki.models import Evidence
    from tests.test_tags import source

    config, service, _ = video_fixture(tmp_path)
    for work_id in ("3001", "3002"):
        source(service, work_id, ["咖啡"], managed=True)
    service.embeddings.provider_name = "sentence-transformers:test"
    monkeypatch.setattr(service.embeddings, "signature", lambda: "test")
    mode = {"fill": True}

    def search(query, *, entry_ids, limit, scope_cosine_floor=True):
        assert scope_cosine_floor is False
        count = limit if mode["fill"] else 1
        return [
            Evidence(
                entry_id="dy-3001",
                snippet="重复证据",
                timestamp_ms=index,
                original_url="https://www.douyin.com/video/3001",
                status="active",
                confidence=0.2,
                score=0.2,
            )
            for index in range(count)
        ]

    monkeypatch.setattr(service, "search_knowledge", search)
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        saturated = client.get("/api/library/search", params={"q": "采光", "limit": 2}).json()
        mode["fill"] = False
        complete = client.get("/api/library/search", params={"q": "采光", "limit": 2}).json()
    assert saturated["mode"] == "semantic"
    assert saturated["truncated"] is True
    assert saturated["total"] == 1
    assert len(saturated["items"]) == 1
    assert "显示前 1 条" in saturated["notice"]
    assert complete["truncated"] is False
    assert complete["total"] == 1
    assert "显示前" not in complete["notice"]


def test_keyword_fallback_truncates_only_past_the_packed_page(tmp_path, monkeypatch):
    from tests.test_tags import source

    config, service, _ = video_fixture(tmp_path)
    for work_id in ("2001", "2002", "2003"):
        source(service, work_id, ["咖啡"], managed=True)
    service.embeddings.provider_name = "hashing:test"
    monkeypatch.setattr(service.embeddings, "signature", lambda: "test")
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        short = client.get("/api/library/search", params={"q": "资料 2001", "limit": 2}).json()
        packed = client.get("/api/library/search", params={"q": "资料", "limit": 2}).json()
    assert short["mode"] == "keyword"
    assert short["truncated"] is False
    assert len(short["items"]) == 1
    assert short["total"] == 1
    assert "显示前" not in short["notice"]
    assert packed["mode"] == "keyword"
    assert packed["truncated"] is True
    assert packed["total"] > 2
    assert len(packed["items"]) == 2
    assert "显示前 2 条" in packed["notice"]


def test_legacy_frames_have_only_verified_filename_timestamps(tmp_path):
    config, service, video = video_fixture(tmp_path)
    root = video.parent / "frames"
    root.mkdir()
    (root / "frame-0000001200.jpg").write_bytes(b"frame")
    (root / "frame-001.jpg").write_bytes(b"frame")
    (root / "cover.jpg").write_bytes(b"cover")
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        frames = client.get("/api/articles/dy-123").json()["keyframes"]
    assert len(frames) == 2
    assert [frame["timestamp_ms"] for frame in frames] == [1200, None]


def test_creator_keyframes_remain_visible_when_the_video_has_expired(tmp_path):
    config, service, video = video_fixture(tmp_path)
    entry = service.database.get_entry("dy-123")
    creator = config.vault_path / "creators/作者_123"
    (creator / "sources").mkdir(parents=True)
    (creator / "raw/assets").mkdir(parents=True)
    source = creator / "sources/资料_123.md"
    (config.vault_path / entry.source_path).rename(source)
    assets = creator / "raw/assets/123"
    video.parent.rename(assets)
    (assets / video.name).unlink()
    frame = assets / "frames/frame-0000001200.png"
    frame.parent.mkdir()
    frame.write_bytes(b"frame")
    entry = entry.model_copy(
        update={
            "source_path": source.relative_to(config.vault_path).as_posix(),
            "raw_path": "creators/作者_123/raw/records/123.md",
            "media_status": "removed",
        }
    )
    data = service.database.get_entry_data(entry.id)
    data["frames"] = [
        {"path": frame.relative_to(config.vault_path).as_posix(), "timestamp_ms": 1200}
    ]
    service.database.upsert_entry(entry, data)
    with service.database.connect() as conn:
        conn.execute(
            "UPDATE entries SET raw_path=?, source_path=? WHERE id=?",
            (entry.raw_path, entry.source_path, entry.id),
        )
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        materials = client.get("/api/articles/dy-123").json()
    assert materials["item"]["local_video_url"] is None
    assert len(materials["keyframes"]) == 1
    assert "/creators/" in materials["keyframes"][0]["url"]


async def test_frame_policy_survives_publication_rebuild_deletion_and_restore(service):
    job = service.capture_douyin(
        "https://v.douyin.com/uvHsRpXIn8s/", options=CaptureOptions(keep_keyframes=True)
    )
    await Worker(service).run_once()
    completed = await complete_gateway_job(service, job.id, gateway_protocol=2)
    entry_id = completed.result["entry_id"]
    data = service.database.get_entry_data(entry_id)
    frame = service.config.vault_path / data["frames"][0]["path"]
    assert frame.exists()
    service.rebuild_database_from_vault(apply=True)
    rebuilt = service.database.get_entry_data(entry_id)
    assert rebuilt["frame_manifest_version"] == 1
    assert rebuilt["frames"] == data["frames"]
    assert rebuilt["media_policy"] == {"keep_keyframes": True}
    removed = service.trash_entry(entry_id, confirmed=True)
    assert not frame.exists()
    service.restore_trashed_entry(removed["trash_id"], confirmed=True)
    assert frame.exists()
    assert service.database.get_entry_data(entry_id)["media_policy"] == rebuilt["media_policy"]


@pytest.mark.parametrize("policy", [None, False, "true", {"keep_keyframes": "true"}])
def test_malformed_or_legacy_policy_never_extends_retention(tmp_path, policy):
    config, service, _ = video_fixture(tmp_path)
    entry = service.database.get_entry("dy-123").model_copy(
        update={"retention": RetentionPolicy.TEMPORARY}
    )
    data = service.database.get_entry_data(entry.id)
    data.update({"media_policy": policy, "frames": None, "frame_manifest_version": 1})
    service.database.upsert_entry(entry, data)
    assert not service._preserve_keyframes(entry)
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        material = client.get("/api/articles/dy-123").json()
    assert material["keyframes"] == []
    assert material["keep_keyframes"] is False


def test_preserving_frames_never_traverses_linked_asset_directory(tmp_path, monkeypatch):
    _config, service, video = video_fixture(tmp_path)
    external = tmp_path / "private-assets"
    video.parent.rename(external)
    video.parent.symlink_to(external, target_is_directory=True)
    removed = []
    monkeypatch.setattr("douyin_wiki.service_maintenance.send2trash", removed.append)
    entry = service.database.get_entry("dy-123").model_copy(
        update={"retention": RetentionPolicy.TEMPORARY}
    )
    with pytest.raises(ValueError):
        service.trash_assets(entry, preserve_keyframes=True)
    assert (external / video.name).exists()
    assert removed == []


@pytest.mark.parametrize("kind", ["creator", "favorites", "collection"])
async def test_batch_children_keep_creation_time_frame_policy(service, kind):
    from tests.test_capture_option_compatibility import confirm_batch, selected_batch
    from tests.test_collection_flow import A

    service.config.media.keep_keyframes = True
    job_id = await selected_batch(service, kind, (A,))
    service.config.media.keep_keyframes = False
    result = confirm_batch(service, kind, job_id)
    child = service.get_job(result.result["child_job_ids"][0])
    assert child.request.options.keep_keyframes is True


async def test_reacquisition_keeps_the_existing_entry_frame_policy(service):
    share = "https://v.douyin.com/uvHsRpXIn8s/"
    first = service.capture_douyin(share, options=CaptureOptions(keep_keyframes=False))
    await Worker(service).run_once()
    completed = await complete_gateway_job(service, first.id, gateway_protocol=2)
    entry_id = completed.result["entry_id"]
    entry = service.database.get_entry(entry_id).model_copy(update={"media_status": "removed"})
    service.database.upsert_entry(entry, service.database.get_entry_data(entry_id))
    service.config.media.keep_keyframes = True
    second = service.capture_douyin(share)
    assert second.request.options.keep_keyframes is True
    await Worker(service).run_once()
    await complete_gateway_job(service, second.id, gateway_protocol=2)
    assert service.database.get_entry_data(entry_id)["media_policy"] == {"keep_keyframes": False}
