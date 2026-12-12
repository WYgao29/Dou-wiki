from __future__ import annotations

import re
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient

from douyin_wiki.errors import EntryNotFoundError
from douyin_wiki.models import EntryRecord, InspirationInput, JobStatus, RetentionPolicy
from douyin_wiki.service import DouyinWikiService
from douyin_wiki.webapp.app import WEB_VERSION, create_app
from tests.support.web import _web_fixture, local_client

RETIRED_MODEL_ENDPOINTS = [
    ("POST", "/api/topics/missing/artifacts"),
    ("GET", "/api/chat/sessions"),
    ("POST", "/api/chat/sessions"),
    ("GET", "/api/chat/sessions/missing"),
    ("DELETE", "/api/chat/sessions/missing"),
    ("POST", "/api/chat/sessions/missing/messages"),
    ("GET", "/api/settings/model"),
    ("POST", "/api/settings/model"),
    ("POST", "/api/settings/model/test"),
    ("GET", "/api/system/model-health"),
]


@pytest.mark.parametrize(("method", "path"), RETIRED_MODEL_ENDPOINTS)
@pytest.mark.parametrize("payload", [None, {}, {"kind": "overview", "content": "旧请求"}])
def test_retired_model_features_have_no_side_effects(tmp_path, method, path, payload):
    config, service = _web_fixture(tmp_path)
    before_jobs = {job.id for job in service.database.list_jobs()}
    with service.database.connect() as conn:
        before_notes = {row[0] for row in conn.execute("SELECT id FROM topic_artifacts")}
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        response = client.request(
            method, path, **({"json": payload} if payload is not None else {})
        )
    assert response.status_code == 410
    assert "已停用" in response.json()["detail"]
    assert {job.id for job in service.database.list_jobs()} == before_jobs
    with service.database.connect() as conn:
        assert {row[0] for row in conn.execute("SELECT id FROM topic_artifacts")} == before_notes


def test_retired_model_features_do_not_read_keys_or_construct_providers(tmp_path, monkeypatch):
    from douyin_wiki.webapp import app as app_module

    config, service = _web_fixture(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("停用入口不应访问密钥、创建对话模型或连接模型")

    original_run = subprocess.run

    def guarded_run(command, *args, **kwargs):
        assert Path(command[0]).name != "security", "停用入口不应访问 Keychain"
        return original_run(command, *args, **kwargs)

    assert not hasattr(app_module, "OpenAICompatibleChatProvider")
    assert not hasattr(app_module, "get_secret")
    assert not hasattr(app_module, "store_secret")
    monkeypatch.setattr(subprocess, "run", guarded_run)
    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        for method, path in RETIRED_MODEL_ENDPOINTS:
            response = client.request(method, path, json={})
            assert response.status_code == 410


def test_catalog_skips_bad_date_and_keeps_valid_articles(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    bad = config.vault_path / "wiki" / "sources" / "坏日期_456.md"
    bad.write_text(
        "---\ntype: source\nvideo_id: '456'\ncaptured_at: not-a-date\n---\n# 坏日期",
        encoding="utf-8",
    )
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        response = client.get("/api/library")
        assert response.status_code == 200
        assert {item["entry_id"] for item in response.json()["items"]} == {"dy-123"}
    assert app.state.catalog.load_errors[0]["path"] == "wiki/sources/坏日期_456.md"
    bad.write_text(
        "---\n"
        "type: source\n"
        "video_id: '456'\n"
        "captured_at: '2026-08-24T09:00:00+08:00'\n"
        "---\n# 修复日期",
        encoding="utf-8",
    )
    items = app.state.catalog.refresh()
    assert {item.entry_id for item in items} == {"dy-123", "dy-456"}
    assert app.state.catalog.load_errors == []


def test_library_article_rendering_and_media_security(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(
        config,
        service=service,
        start_watcher=False,
    )
    with local_client(app) as client:
        library = client.get("/api/library").json()
        assert library["total"] == 1
        assert library["items"][0]["content_type_label"] == "教程"
        assert library["items"][0]["captured_at"].endswith("+08:00")

        article = client.get("/api/articles/dy-123").json()
        assert "关键结论" in article["html"]
        assert "<script" not in article["html"]
        assert "原始采集记录" not in article["html"]
        assert article["html"].count("cover.webp") == 0
        assert client.get("/media/raw/assets/123/cover.webp").status_code == 200
        assert client.get("/media/../state.sqlite3").status_code == 404
        assert "机器数据" not in str(library)

        rejected = client.post(
            "/api/inspirations/confirm",
            json={"entry_id": "dy-123", "text": "网页灵感", "confirmed": False},
        )
        assert rejected.status_code == 400


def test_unmanaged_markdown_is_readable_but_not_database_managed(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    asset_dir = config.vault_path / "raw" / "assets" / "456"
    asset_dir.mkdir(parents=True)
    (asset_dir / "example.webp").write_bytes(b"RIFFfakeWEBP")
    source = config.vault_path / "wiki" / "sources" / "只读文章_456.md"
    source.write_text(
        """---
type: source
video_id: '456'
author: 只读作者
source_kind: image_note
content_type: explanation
---
# 只读文章

## 一句话

这是一篇没有数据库记录的 Markdown 文章。

![示例图](../../raw/assets/456/example.webp)
""",
        encoding="utf-8",
    )
    app = create_app(config, service=service, start_watcher=False)

    with local_client(app) as client:
        library = client.get("/api/library")
        assert library.status_code == 200
        item = next(item for item in library.json()["items"] if item["entry_id"] == "dy-456")
        assert item["database_managed"] is False

        article = client.get("/api/articles/dy-456")
        assert article.status_code == 200
        assert article.json()["item"]["database_managed"] is False
        assert "只读文章" in article.json()["html"]
        assert client.get("/media/raw/assets/456/example.webp").status_code == 200

        assert (
            client.post(
                "/api/chat/sessions", json={"scope": "entry", "context_entry_id": "dy-456"}
            ).status_code
            == 410
        )
        managed = next(item for item in library.json()["items"] if item["entry_id"] == "dy-123")
        assert managed["database_managed"] is True


@pytest.mark.parametrize("image_count", [1, 3])
def test_image_note_reader_keeps_every_original_image(tmp_path: Path, image_count: int) -> None:
    config, service = _web_fixture(tmp_path)
    image_dir = config.vault_path / "raw" / "images" / "456"
    image_dir.mkdir(parents=True)
    for index in range(1, image_count + 1):
        (image_dir / f"{index:03d}.webp").write_bytes(b"RIFFfakeIMAGE")
    images = [
        f"![抖音图文第 {index} 张](../../raw/images/456/{index:03d}.webp)"
        for index in range(1, image_count + 1)
    ]
    source = config.vault_path / "wiki" / "sources" / "图文_456.md"
    body = f"# 图文\n\n{images[0]}\n\n## 一句话\n\n摘要。\n"
    if image_count > 1:
        body += "\n## 原图\n\n" + "\n".join(images[1:]) + "\n"
    body += "\n## 来源\n\n[打开原作品](https://www.douyin.com/note/456)\n"
    source.write_text(
        "---\ntype: source\nvideo_id: '456'\nsource_kind: image_note\n"
        "cover_image: raw/images/456/001.webp\n---\n" + body,
        encoding="utf-8",
    )
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        article = client.get("/api/articles/dy-456").json()
        assert article["item"]["cover_url"] == "/media/raw/images/456/001.webp"
        urls = re.findall(r'<img[^>]+src="([^"]+)"', article["html"])
        assert urls == [f"/media/raw/images/456/{index:03d}.webp"
                        for index in range(1, image_count + 1)]
        assert all(client.get(url).status_code == 200 for url in urls)
    assert source.read_text(encoding="utf-8").endswith(body)


def test_web_can_favorite_and_unfavorite_an_article(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(config, service=service, start_watcher=False)

    with local_client(app) as client:
        initial = client.get("/api/library").json()["items"][0]
        assert initial["favorite"] is False

        favorited = client.put("/api/articles/dy-123/favorite", json={"favorite": True})
        assert favorited.status_code == 200
        assert favorited.json()["item"]["favorite"] is True
        assert favorited.json()["restore_job"] is None
        assert service.database.get_entry("dy-123").retention == RetentionPolicy.KEEP

        unfavorited = client.put("/api/articles/dy-123/favorite", json={"favorite": False})
        assert unfavorited.status_code == 200
        assert unfavorited.json()["item"]["favorite"] is False
        assert service.database.get_entry("dy-123").retention == RetentionPolicy.TEMPORARY
        assert client.get("/api/library").json()["items"][0]["favorite"] is False


def test_web_favorite_queues_removed_media_restore_and_exposes_job(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    entry = service.database.get_entry("dy-123").model_copy(update={"media_status": "removed"})
    service.database.upsert_entry(entry, service.database.get_entry_data(entry.id))
    app = create_app(config, service=service, start_watcher=False)

    with local_client(app) as client:
        response = client.put("/api/articles/dy-123/favorite", json={"favorite": True})
        assert response.status_code == 202
        restore_job = response.json()["restore_job"]
        assert restore_job["kind"] == "media_restore"
        assert restore_job["status"] == "queued"

        job = client.get(f"/api/jobs/{restore_job['id']}")
        assert job.status_code == 200
        assert job.json()["id"] == restore_job["id"]
        assert job.json()["status"] == "queued"


def test_web_favorite_returns_404_for_missing_article(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(config, service=service, start_watcher=False)

    with local_client(app) as client:
        response = client.put("/api/articles/missing/favorite", json={"favorite": True})
    assert response.status_code == 404


def test_web_favorite_returns_committed_state_when_catalog_refresh_fails(
    tmp_path: Path, monkeypatch
) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(config, service=service, start_watcher=False)

    def broken_refresh():
        raise OSError("catalog unavailable")

    monkeypatch.setattr(app.state.catalog, "refresh", broken_refresh)
    with local_client(app) as client:
        response = client.put("/api/articles/dy-123/favorite", json={"favorite": True})

    assert response.status_code == 200
    assert response.json()["item"]["favorite"] is True
    assert response.json()["item"]["retention"] == "keep"
    assert "目录刷新失败" in response.json()["warnings"][0]


@pytest.mark.parametrize("status", [JobStatus.NEEDS_AUTH, JobStatus.FAILED])
def test_web_can_retry_media_restore_job(tmp_path: Path, status: JobStatus) -> None:
    config, service = _web_fixture(tmp_path)
    entry = service.database.get_entry("dy-123").model_copy(update={"media_status": "removed"})
    service.database.upsert_entry(entry, service.database.get_entry_data(entry.id))
    restore = service.set_entry_favorite(entry.id, True)["restore_job"]
    service.database.update_job(
        restore.id,
        status=status,
        error_code="auth" if status == JobStatus.NEEDS_AUTH else "download_failed",
        error_message="需要重试",
        unlock=True,
    )
    app = create_app(config, service=service, start_watcher=False)

    with local_client(app) as client:
        response = client.post(f"/api/jobs/{restore.id}/retry")
        repeated = client.post(f"/api/jobs/{restore.id}/retry")

    assert response.status_code == 202
    assert response.json()["status"] == "queued"
    assert repeated.status_code == 202
    assert repeated.json()["id"] == restore.id


def test_web_retry_reuses_replacement_media_restore_job(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    entry = service.database.get_entry("dy-123").model_copy(update={"media_status": "removed"})
    service.database.upsert_entry(entry, service.database.get_entry_data(entry.id))
    failed = service.set_entry_favorite(entry.id, True)["restore_job"]
    service.database.update_job(
        failed.id,
        status=JobStatus.FAILED,
        error_code="download_failed",
        error_message="需要重试",
        unlock=True,
    )
    replacement = service.set_entry_favorite(entry.id, True)["restore_job"]
    assert replacement.id != failed.id
    app = create_app(config, service=service, start_watcher=False)

    with local_client(app) as client:
        response = client.post(f"/api/jobs/{failed.id}/retry")

    assert response.status_code == 202
    assert response.json()["id"] == replacement.id
    active = [
        job
        for job in service.list_jobs()
        if job.kind == "media_restore" and job.status == JobStatus.QUEUED
    ]
    assert [job.id for job in active] == [replacement.id]


def test_web_ui_uses_local_accessible_redesign_assets(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(
        config,
        service=service,
        start_watcher=False,
    )
    with local_client(app) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert '<main class="library-main" id="main-content"' in page.text
        assert 'aria-label="资料库导航"' in page.text
        assert 'aria-label="右侧面板"' in page.text
        assert 'data-library-view="list"' in page.text
        assert 'data-library-view="gallery"' in page.text
        assert 'data-section="favorite"' in page.text
        assert "收藏" in page.text
        assert 'aria-label="专辑墙视图"' in page.text
        assert 'aria-label="画廊视图"' not in page.text
        assert "data-theme-select" in page.text
        assert 'id="chat-close"' in page.text
        assert 'id="applied-filters"' in page.text
        assert 'id="command-dialog"' in page.text
        assert 'id="trash-nav"' in page.text
        assert 'id="trash-view"' in page.text
        assert 'id="trash-select-all"' in page.text
        assert 'id="trash-clear-selection"' in page.text
        assert 'id="trash-confirm"' in page.text
        assert 'id="trash-restore-selected"' in page.text
        assert 'id="trash-purge-selected"' in page.text
        assert 'id="destructive-dialog"' in page.text
        assert 'id="imports-toggle"' not in page.text
        assert 'id="settings-nav"' in page.text
        assert 'id="auth-nav"' not in page.text
        assert "已保存视图" not in page.text
        assert "全部视频" not in page.text
        assert "全部图文" not in page.text
        assert "导入单条" in page.text
        assert "导入博主" in page.text
        assert "导入抖音收藏" in page.text
        assert "库内收藏" in page.text
        assert 'id="library-todo"' in page.text
        assert 'id="settings-view"' in page.text
        assert 'value="in_progress"' in page.text
        assert 'id="creator-focus-bar"' in page.text
        assert 'id="imports-single-view"' in page.text
        assert 'id="single-share"' not in page.text
        assert 'id="capture-dialog"' not in page.text
        assert "/static/icons.svg#" in page.text
        assert "cdn." not in page.text

        article_page = client.get("/articles/dy-123")
        assert article_page.status_code == 200
        assert 'data-entry-id="dy-123"' in article_page.text

        icons = client.get("/static/icons.svg")
        assert icons.status_code == 200
        assert '<symbol id="search"' in icons.text
        theme = client.get("/static/theme.js")
        assert theme.status_code == 200
        assert "douyin-wiki.theme" in theme.text
        stylesheet = client.get("/static/app.css")
        assert stylesheet.status_code == 200
        assert "--bg:" in stylesheet.text
        assert 'data-theme="dark"' in stylesheet.text
        assert ".gallery-cover" in stylesheet.text
        assert "aspect-ratio: 3 / 4" in stylesheet.text
        assert ".editorial-cover" not in stylesheet.text
        assert ".article-hero.has-cover" not in stylesheet.text
        assert ".article-cover-frame" not in stylesheet.text
        assert ".article-cover" in stylesheet.text
        assert "--font-reading:" in stylesheet.text
        assert re.search(
            r"\.article-body\s*\{\s*max-inline-size: var\(--measure\)", stylesheet.text
        )
        assert "::view-transition-group(active-album-cover)" in stylesheet.text
        assert "view-transition-name: app-sidebar" in stylesheet.text
        assert ".message.is-new" not in stylesheet.text
        script = client.get("/static/app.js")
        assert script.status_code == 200
        assert 'uiVersion: "douyin-wiki.ui-version"' in script.text
        assert 'const UI_PREFERENCE_VERSION = "3"' in script.text
        assert 'makeCover(item, "gallery-cover")' in script.text
        assert 'makeCover(item, "article-cover")' in script.text
        assert 'hero.querySelector(".article-cover")' in script.text
        assert "makeEditorialCover" not in script.text
        assert "article-cover-frame" not in script.text
        assert "image.width = 900" not in script.text
        assert "image.height = 560" not in script.text
        assert "animatedEntryIds" in script.text
        assert "删除文章" in script.text
        assert "彻底删除" in script.text
        assert "最近一次用量：${latestAssistant.total_tokens} token" not in script.text
        assert "function isDatabaseManaged(item)" in script.text
        assert "if (!isDatabaseManaged(item)) return null;" in script.text
        assert "if (state.topicSelectionMode && isDatabaseManaged(item))" in script.text
        assert "if (!isDatabaseManaged(findLibraryItem(entryId))) return;" in script.text
        assert ".filter(isDatabaseManaged)" in script.text
        assert 'state.panelPage === "article" && isDatabaseManaged(item)' not in script.text
        assert "只读 Markdown，发送时使用全库对话" not in script.text
        assert "只读 Markdown 文章不能保存灵感" in script.text
        assert "currentArticleItem: null" in script.text
        assert "state.currentArticleItem = data.item;" in script.text
        assert "state.currentArticleItem?.entry_id === entryId" in script.text
        assert 'const topicsCreateButton = $("#topics-create-button");' in script.text
        assert 'topicsCreateButton.classList.toggle("hidden", !hasManagedItems);' in script.text


def test_web_filter_popover_can_paint_above_sidebar(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(config, service=service, start_watcher=False)

    with local_client(app) as client:
        stylesheet = client.get("/static/app.css")
        script = client.get("/static/app.js")

    assert stylesheet.status_code == 200
    assert re.search(r"\.library-sidebar\s*\{\s*position: relative;\s*z-index: 0;", stylesheet.text)
    assert re.search(
        r"\.library-main\s*\{\s*position: relative;\s*z-index: 1;\s*min-width: 0;", stylesheet.text
    )
    assert re.search(
        r"\.filter-popover\s*\{\s*position: fixed;\s*z-index: 50;\s*top: var\(--filter-popover-top",
        stylesheet.text,
    )

    assert script.status_code == 200
    assert "function positionFilterPopover()" in script.text


@pytest.mark.parametrize(
    "share_text",
    [
        "https://www.douyin.com/video/7659645255277039717",
        ("3.21 复制打开抖音，看看【测试作者的作品】实用技巧 https://v.douyin.com/AbCdEfG/ 08/31"),
    ],
)
def test_web_capture_is_disabled_for_link_or_share_text(tmp_path: Path, share_text: str) -> None:
    config, service = _web_fixture(tmp_path)

    def reject_resolution(request):
        raise AssertionError("Disabled capture must not resolve links")

    service.resolver.transport = httpx.MockTransport(reject_resolution)
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        response = client.post("/api/captures", json={"share_text": share_text})
    assert response.status_code == 410
    assert "capture_douyin" in response.json()["detail"]
    assert service.list_jobs() == []


def test_web_capture_stops_before_validating_share_text(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    with local_client(create_app(config, service=service, start_watcher=False)) as client:
        response = client.post(
            "/api/captures", json={"share_text": "https://example.com/video/123"}
        )
    assert response.status_code == 410
    assert "Agent" in response.json()["detail"]
    assert service.list_jobs() == []


def test_article_trash_restore_and_permanent_delete(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(
        config,
        service=service,
        start_watcher=False,
    )
    source = config.vault_path / "wiki" / "sources" / "测试文章_123.md"
    assets = config.vault_path / "raw" / "assets" / "123"
    images = config.vault_path / "raw" / "images" / "123"
    cover = config.vault_path / "raw" / "covers" / "123.jpg"
    raw_record = config.vault_path / "raw" / "测试记录.md"
    machine = config.vault_path / "wiki" / ".data" / "sources" / "123.md"
    source_before = source.read_bytes()
    machine_before = machine.read_bytes()
    with local_client(app) as client:
        topic_id = service.create_topic("删除恢复测试", ["dy-123"], goal="验证专题来源恢复")[
            "topic"
        ]["id"]
        rejected = client.request("DELETE", "/api/articles/dy-123", json={"confirmed": False})
        assert rejected.status_code == 400

        deleted = client.request("DELETE", "/api/articles/dy-123", json={"confirmed": True})
        assert deleted.status_code == 200
        trash_id = deleted.json()["trash_id"]
        assert client.get("/api/library").json()["total"] == 0
        assert service.database.list_entries() == []
        assert not source.exists()
        assert not assets.exists()
        assert not images.exists()
        assert not cover.exists()
        assert not raw_record.exists()
        assert not machine.exists()
        assert service.database.get_topic(topic_id).sources == []
        trash = client.get("/api/trash").json()
        assert trash["total"] == 1
        assert trash["items"][0]["title"] == "测试文章"
        assert client.get("/trash").status_code == 200

        restored = client.post(f"/api/trash/{trash_id}/restore", json={"confirmed": True})
        assert restored.status_code == 200, restored.text
        assert restored.json()["entry_id"] == "dy-123"
        assert client.get("/api/library").json()["total"] == 1
        assert source.is_file()
        assert assets.is_dir()
        assert images.is_dir()
        assert cover.is_file()
        assert raw_record.is_file()
        assert machine.is_file()
        assert source.read_bytes() == source_before
        assert machine.read_bytes() == machine_before
        assert [item.entry_id for item in service.database.get_topic(topic_id).sources] == [
            "dy-123"
        ]
        assert client.get("/api/trash").json()["total"] == 0

        deleted_again = client.request(
            "DELETE", "/api/articles/dy-123", json={"confirmed": True}
        ).json()
        trash_id = deleted_again["trash_id"]
        rejected_purge = client.request(
            "DELETE", f"/api/trash/{trash_id}", json={"confirmed": False}
        )
        assert rejected_purge.status_code == 400
        purged = client.request("DELETE", f"/api/trash/{trash_id}", json={"confirmed": True})
        assert purged.status_code == 200
        assert purged.json()["status"] == "已彻底删除"
        assert not (config.vault_path / ".douyin-wiki" / "trash" / "entries" / trash_id).exists()
        assert client.get("/api/trash").json()["total"] == 0
        invalid = client.request("DELETE", "/api/trash/not-a-valid-id", json={"confirmed": True})
        assert invalid.status_code == 400


def _add_managed_article(
    service: DouyinWikiService, vault: Path, video_id: str, title: str
) -> None:
    now = datetime.now(UTC)
    source_name = f"{title}_{video_id}.md"
    raw_name = f"{title}_{video_id}.md"
    (vault / "wiki" / "sources" / source_name).write_text(
        f"---\ntype: source\nvideo_id: '{video_id}'\n---\n# {title}\n",
        encoding="utf-8",
    )
    (vault / "raw" / raw_name).write_text("原始记录", encoding="utf-8")
    (vault / "wiki" / ".data" / "sources" / f"{video_id}.md").write_text(
        "机器数据", encoding="utf-8"
    )
    service.database.upsert_entry(
        EntryRecord(
            id=f"dy-{video_id}",
            video_id=video_id,
            title=title,
            original_url=f"https://www.douyin.com/video/{video_id}",
            canonical_url=f"https://www.douyin.com/video/{video_id}",
            raw_path=f"raw/{raw_name}",
            source_path=f"wiki/sources/{source_name}",
            status="active",
            media_status="present",
            retention=RetentionPolicy.KEEP,
            summary=title,
            created_at=now,
            updated_at=now,
        ),
        {
            "metadata": {
                "video_id": video_id,
                "title": title,
                "author": "测试博主",
                "source_kind": "video",
            },
            "analysis": {
                "analysis_version": 2,
                "title": title,
                "one_liner": title,
            },
        },
    )


def test_trash_batch_restore_and_permanent_delete(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    _add_managed_article(service, config.vault_path, "456", "第二篇")
    app = create_app(
        config,
        service=service,
        start_watcher=False,
    )
    with local_client(app) as client:
        first = client.request("DELETE", "/api/articles/dy-123", json={"confirmed": True}).json()
        second = client.request("DELETE", "/api/articles/dy-456", json={"confirmed": True}).json()
        trash_ids = [first["trash_id"], second["trash_id"]]
        assert client.get("/api/trash").json()["total"] == 2

        rejected = client.post(
            "/api/trash/batch/restore", json={"confirmed": False, "trash_ids": trash_ids}
        )
        assert rejected.status_code == 400
        empty = client.post("/api/trash/batch/restore", json={"confirmed": True, "trash_ids": []})
        assert empty.status_code == 422

        restored = client.post(
            "/api/trash/batch/restore", json={"confirmed": True, "trash_ids": trash_ids}
        )
        assert restored.status_code == 200, restored.text
        assert len(restored.json()["restored"]) == 2
        assert restored.json()["failed"] == []
        assert client.get("/api/library").json()["total"] == 2
        assert client.get("/api/trash").json()["total"] == 0

        again = [
            client.request("DELETE", f"/api/articles/{entry_id}", json={"confirmed": True}).json()[
                "trash_id"
            ]
            for entry_id in ("dy-123", "dy-456")
        ]
        missing = "0" * 32
        partial = client.post(
            "/api/trash/batch/restore",
            json={"confirmed": True, "trash_ids": [again[0], missing]},
        )
        assert partial.status_code == 200, partial.text
        assert len(partial.json()["restored"]) == 1
        assert len(partial.json()["failed"]) == 1
        assert client.get("/api/trash").json()["total"] == 1

        remaining = client.get("/api/trash").json()["items"][0]["trash_id"]
        rejected_purge = client.post(
            "/api/trash/batch/purge", json={"confirmed": False, "trash_ids": [remaining]}
        )
        assert rejected_purge.status_code == 400
        purged = client.post(
            "/api/trash/batch/purge",
            json={"confirmed": True, "trash_ids": [remaining, remaining]},
        )
        assert purged.status_code == 200, purged.text
        assert len(purged.json()["deleted"]) == 1
        assert client.get("/api/trash").json()["total"] == 0
        assert not (config.vault_path / ".douyin-wiki" / "trash" / "entries" / remaining).exists()


def test_interrupted_delete_is_rolled_back_on_recovery(tmp_path: Path, monkeypatch) -> None:
    config, service = _web_fixture(tmp_path)
    source = config.vault_path / "wiki" / "sources" / "测试文章_123.md"
    original_delete = service.database.delete_entry_projection

    def interrupt_delete(entry_id: str, *, trash_id: str):
        raise SystemExit(entry_id)

    monkeypatch.setattr(service.database, "delete_entry_projection", interrupt_delete)
    with pytest.raises(SystemExit):
        service.trash_entry("dy-123", confirmed=True)

    assert not source.exists()
    assert service.database.get_entry("dy-123").id == "dy-123"
    manifests = list(
        (config.vault_path / ".douyin-wiki" / "trash" / "entries").glob("*/manifest.json")
    )
    assert len(manifests) == 1
    assert '"phase": "files_moved"' in manifests[0].read_text(encoding="utf-8")

    monkeypatch.setattr(service.database, "delete_entry_projection", original_delete)
    report = service.recover_entry_trash_operations()
    assert report["recovered"]
    assert source.is_file()
    assert service.list_trashed_entries() == []


def test_interrupted_restore_is_completed_without_ghost_trash(tmp_path: Path, monkeypatch) -> None:
    config, service = _web_fixture(tmp_path)
    deleted = service.trash_entry("dy-123", confirmed=True)
    original_write = service._write_trash_manifest

    def interrupt_after_database_restore(item_dir: Path, manifest: dict) -> None:
        if manifest.get("phase") == "restored":
            raise SystemExit("模拟恢复完成后的进程中断")
        original_write(item_dir, manifest)

    monkeypatch.setattr(service, "_write_trash_manifest", interrupt_after_database_restore)
    with pytest.raises(SystemExit):
        service.restore_trashed_entry(deleted["trash_id"], confirmed=True)

    assert service.database.get_entry("dy-123").id == "dy-123"
    assert (config.vault_path / "wiki" / "sources" / "测试文章_123.md").is_file()
    item_dir = config.vault_path / ".douyin-wiki" / "trash" / "entries" / deleted["trash_id"]
    assert item_dir.is_dir()

    monkeypatch.setattr(service, "_write_trash_manifest", original_write)
    report = service.recover_entry_trash_operations()
    assert deleted["trash_id"] in report["completed"]
    assert service.list_trashed_entries() == []
    assert not item_dir.exists()


def test_delete_lock_prevents_stale_writer_from_resurrecting_entry(
    tmp_path: Path, monkeypatch
) -> None:
    _config, service = _web_fixture(tmp_path)
    finalizing = threading.Event()
    release = threading.Event()
    writer_started = threading.Event()
    errors: list[Exception] = []
    original_finalize = service._finalize_deleted_entry

    def blocking_finalize(*args, **kwargs):
        finalizing.set()
        assert release.wait(timeout=3)
        return original_finalize(*args, **kwargs)

    monkeypatch.setattr(service, "_finalize_deleted_entry", blocking_finalize)

    delete_thread = threading.Thread(
        target=lambda: service.trash_entry("dy-123", confirmed=True), daemon=True
    )

    def add_inspiration() -> None:
        writer_started.set()
        try:
            service.add_inspiration("dy-123", InspirationInput(text="并发灵感"))
        except Exception as exc:
            errors.append(exc)

    delete_thread.start()
    assert finalizing.wait(timeout=3)
    writer_thread = threading.Thread(target=add_inspiration, daemon=True)
    writer_thread.start()
    assert writer_started.wait(timeout=1)
    sleep(0.05)
    assert writer_thread.is_alive()
    release.set()
    delete_thread.join(timeout=3)
    writer_thread.join(timeout=3)

    assert not delete_thread.is_alive()
    assert not writer_thread.is_alive()
    assert any(isinstance(error, EntryNotFoundError) for error in errors)
    with pytest.raises(EntryNotFoundError):
        service.database.get_entry("dy-123")


def test_secondary_delete_and_restore_failures_return_success_with_warning(
    tmp_path: Path, monkeypatch
) -> None:
    _config, service = _web_fixture(tmp_path)
    topic_id = service.create_topic("次要更新失败", ["dy-123"])["topic"]["id"]
    monkeypatch.setattr(
        service.vault,
        "rebuild_index",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("索引故障")),
    )
    deleted = service.trash_entry("dy-123", confirmed=True)
    assert deleted["warnings"]
    with pytest.raises(EntryNotFoundError):
        service.database.get_entry("dy-123")

    monkeypatch.undo()
    monkeypatch.setattr(
        service,
        "persist_topic",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("专题故障")),
    )
    restored = service.restore_trashed_entry(deleted["trash_id"], confirmed=True)
    assert restored["status"] == "已恢复"
    assert any("专题" in warning for warning in restored["warnings"])
    assert service.database.get_entry("dy-123").id == "dy-123"
    assert service.database.get_topic(topic_id).sources[0].entry_id == "dy-123"
    assert service.list_trashed_entries() == []


def test_web_delete_survives_catalog_refresh_failure(tmp_path: Path, monkeypatch) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(config, service=service, start_watcher=False)
    monkeypatch.setattr(
        app.state.catalog,
        "refresh",
        lambda: (_ for _ in ()).throw(RuntimeError("目录故障")),
    )
    with local_client(app) as client:
        response = client.request("DELETE", "/api/articles/dy-123", json={"confirmed": True})
    assert response.status_code == 200
    assert any("网页目录刷新失败" in item for item in response.json()["warnings"])
    with pytest.raises(EntryNotFoundError):
        service.database.get_entry("dy-123")


def test_topic_web_flow_notes_and_retired_generation(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(
        config,
        service=service,
        start_watcher=False,
    )
    with local_client(app) as client:
        created = client.post(
            "/api/topics",
            json={
                "title": "测试专题",
                "goal": "验证严格来源",
                "instructions": "只比较资料内的方法",
                "entry_ids": ["dy-123"],
            },
        )
        assert created.status_code == 201
        topic_id = created.json()["topic"]["id"]
        assert client.get(f"/topics/{topic_id}").status_code == 200
        page = client.get("/").text
        assert 'id="topics-nav"' in page
        assert 'id="topic-select-toggle"' in page

        retired = client.post(f"/api/topics/{topic_id}/artifacts", json={"kind": "decision_brief"})
        assert retired.status_code == 410
        assert client.post("/api/chat/sessions", json={"scope": "topic"}).status_code == 410

        cancelled = client.post(
            f"/api/topics/{topic_id}/notes",
            json={"content": "逐字保存", "confirmed": False},
        )
        assert cancelled.status_code == 400
        saved = client.post(
            f"/api/topics/{topic_id}/notes",
            json={"content": "逐字保存", "confirmed": True},
        )
        assert saved.status_code == 201
        assert saved.json()["content_markdown"] == "逐字保存"

        request = {"content": "逐字保存", "confirmed": True, "request_id": "web-note-1"}
        first = client.post(f"/api/topics/{topic_id}/notes", json=request)
        retry = client.post(f"/api/topics/{topic_id}/notes", json=request)
        assert first.status_code == retry.status_code == 201
        assert retry.json()["id"] == first.json()["id"] != saved.json()["id"]
        changed = client.post(
            f"/api/topics/{topic_id}/notes", json={**request, "content": "这次正文不同"}
        )
        assert changed.status_code == 400
        assert len(service.database.list_topic_artifacts(topic_id)) == 2


def test_model_settings_page_shares_theme_and_accessible_controls(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(
        config,
        service=service,
        start_watcher=False,
    )
    with local_client(app) as client:
        page = client.get("/settings/model")
        assert page.status_code == 404
        assert "data-theme-select" in page.text
        assert 'id="app-shell"' in page.text
        assert 'id="model-view"' not in page.text
        assert 'id="not-found-view" class="content-view"' in page.text
        assert 'data-missing="1"' in page.text
        assert "页面不存在" in page.text
        assert 'id="analysis-view"' in page.text
        assert 'aria-label="显示 API Key"' not in page.text
        assert 'id="model-api-key"' not in page.text
        assert f"/static/model-settings.js?v={WEB_VERSION}" not in page.text
        assert "共用模型" not in page.text
        assert 'name="analysis-mode"' not in page.text
        assert "保存分析方式" not in page.text
        assert 'href="/settings/analysis"' in page.text
        assert 'data-route="/settings/model"' not in page.text
        assert "settings-info-panel" not in page.text
        assert "settings-shell" not in page.text

        analysis = client.get("/settings/analysis")
        assert analysis.status_code == 200
        assert 'id="app-shell"' in analysis.text
        assert "外部 Agent" in analysis.text
        assert "Gateway Agent" not in analysis.text
        assert 'value="provider"' not in analysis.text
        assert f"/static/analysis-settings.js?v={WEB_VERSION}" in analysis.text
        assert 'href="/settings/model"' not in analysis.text
        assert 'data-route="/settings/analysis"' in analysis.text


def test_local_host_and_same_origin_are_enforced(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(config, service=service, start_watcher=False)
    with TestClient(app) as client:
        assert client.get("/", headers={"host": "example.com"}).status_code == 400
        blocked = client.post(
            "/api/chat/sessions",
            json={"scope": "library"},
            headers={"origin": "https://evil.example"},
        )
        assert blocked.status_code == 403
        blocked_referer = client.post(
            "/api/chat/sessions",
            json={"scope": "library"},
            headers={"referer": "https://evil.example/attack"},
        )
        assert blocked_referer.status_code == 403
        # Fetch Metadata also rejects cross-site writes that omit both headers.
        assert (
            client.post(
                "/api/chat/sessions",
                json={"scope": "library"},
                headers={"sec-fetch-site": "cross-site"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/chat/sessions",
                json={"scope": "library"},
                headers={"sec-fetch-site": "same-site"},
            ).status_code
            == 403
        )
        # Matching Origin is accepted.
        assert (
            client.post(
                "/api/chat/sessions",
                json={"scope": "library"},
                headers={"origin": "http://testserver", "sec-fetch-site": "same-origin"},
            ).status_code
            == 410
        )
        # Matching Referer (no Origin) is accepted — classic form posts.
        assert (
            client.post(
                "/api/chat/sessions",
                json={"scope": "library"},
                headers={"referer": "http://testserver/"},
            ).status_code
            == 410
        )
        # Neither Origin nor Referer — headerless writes are rejected.
        assert client.post("/api/chat/sessions", json={"scope": "library"}).status_code == 403


def test_creator_sources_are_visible_and_machine_files_are_excluded(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    creator_source = config.vault_path / "creators" / "示例_abcd" / "sources" / "图文_456.md"
    creator_source.parent.mkdir(parents=True)
    creator_source.write_text(
        """---
type: source
video_id: '456'
author: 示例博主
source_kind: image_note
content_type: explanation
inspirations: []
---
# 图文资料

## 灵感

- 未填写

## 一句话

正文里包含独特检索词“本地模型量化”。
""",
        encoding="utf-8",
    )
    hidden = config.vault_path / "creators" / "示例_abcd" / ".data" / "sources" / "999.md"
    hidden.parent.mkdir(parents=True)
    hidden.write_text("---\ntype: source\nvideo_id: '999'\n---\n# 不应出现", encoding="utf-8")
    app = create_app(config, service=service, start_watcher=False)
    with local_client(app) as client:
        library = client.get("/api/library").json()
        assert {item["entry_id"] for item in library["items"]} == {"dy-123", "dy-456"}
        creator_item = next(item for item in library["items"] if item["entry_id"] == "dy-456")
        assert creator_item["inspirations"] == []
        result = client.get("/api/library", params={"q": "本地模型量化"}).json()
        assert [item["entry_id"] for item in result["items"]] == ["dy-456"]


def test_file_watcher_refreshes_library_without_generating_html(tmp_path: Path) -> None:
    config, service = _web_fixture(tmp_path)
    app = create_app(config, service=service, start_watcher=True)
    with local_client(app) as client:
        assert client.get("/api/library").json()["total"] == 1
        added = config.vault_path / "wiki" / "sources" / "自动刷新_789.md"
        added.write_text(
            "---\ntype: source\nvideo_id: '789'\nauthor: 文件监听\n---\n# 自动刷新文章\n",
            encoding="utf-8",
        )
        deadline = monotonic() + 3
        while monotonic() < deadline:
            if client.get("/api/library").json()["total"] == 2:
                break
            sleep(0.05)
        assert client.get("/api/library").json()["total"] == 2
        assert not list(config.vault_path.rglob("*.html"))


def test_web_preserves_gateway_mode_with_retired_model_settings(tmp_path):
    config, service = _web_fixture(tmp_path)
    config_path = tmp_path / "config.toml"
    app = create_app(config, config_path=config_path, service=service, start_watcher=False)
    with local_client(app) as client:
        assert client.get("/api/settings/model").status_code == 410
        saved = client.post("/api/settings/analysis-mode", json={"mode": "gateway"})
        assert saved.status_code == 200
        assert saved.json()["mode"] == "gateway"
        assert not config_path.exists()
        assert client.post("/api/settings/analysis-mode", json={"mode": "cloud"}).status_code == 422


def test_analysis_mode_post_returns_the_current_status_without_writing(tmp_path):
    config, service = _web_fixture(tmp_path)
    config_path = tmp_path / "config.toml"
    config_path.write_text('analysis_mode = "gateway"\n', encoding="utf-8")
    written_at = config_path.stat().st_mtime_ns
    app = create_app(config, config_path=config_path, service=service, start_watcher=False)
    with local_client(app) as client:
        saved = client.post("/api/settings/analysis-mode", json={"mode": "gateway"})
        current = client.get("/api/system/analysis")
    assert saved.status_code == 200
    assert saved.json() == current.json()
    assert saved.json()["mode"] == "gateway"
    assert saved.json()["web_can_complete"] is False
    assert "worker_reload" not in saved.json()
    assert config_path.read_text(encoding="utf-8") == 'analysis_mode = "gateway"\n'
    assert config_path.stat().st_mtime_ns == written_at
    assert service.database.worker_reload_requested_at() is None
