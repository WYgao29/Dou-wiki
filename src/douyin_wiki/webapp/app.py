from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from datetime import date
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware
from watchfiles import awatch

from ..config import (
    AppConfig,
    default_config_path,
    load_config,
)
from ..errors import (
    DouyinWikiError,
    EntryNotFoundError,
    JobStateError,
    ReviewConflictError,
    SourceConflictError,
)
from ..localization import add_display_labels, label_entry_status
from ..models import (
    InspirationDraft,
    InspirationInput,
    TopicNoteType,
)
from ..operation import analysis_presentation
from ..service import DouyinWikiService
from ..time_utils import beijing_iso, format_beijing
from ..vault import entry_operation_observer
from ..web_operation import WebOperationService
from .catalog import CONTENT_TYPE_LABELS, LibraryCatalog
from .rendering import render_article, render_topic_note
from .semantic_search import register_semantic_search
from .version import WEB_VERSION


class CreateTopicRequest(BaseModel):
    request_id: str | None = Field(default=None, min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=200)
    entry_ids: list[str] = Field(min_length=1, max_length=500)
    goal: str = Field(default="", max_length=4000)
    instructions: str = Field(default="", max_length=8000)
    report_date: date | None = None


class TopicSourceRequest(BaseModel):
    entry_id: str = Field(min_length=1, max_length=128)
    enabled: bool = True


class SetTopicSourcesRequest(BaseModel):
    sources: list[TopicSourceRequest] = Field(min_length=1, max_length=500)
    report_date: date | None = None


class SaveTopicNoteRequest(BaseModel):
    content: str = Field(min_length=1, max_length=50_000)
    title: str = Field(default="专题笔记", min_length=1, max_length=200)
    confirmed: bool = False
    request_id: str | None = Field(default=None, max_length=200)
    expected_revision: str | None = None
    expected_review_id: str | None = None
    note_type: TopicNoteType = "review"
    open_questions: list[str] | None = None


class ConfirmDestructiveActionRequest(BaseModel):
    confirmed: bool = False


class TrashBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: bool = False
    trash_ids: list[str] = Field(min_length=1, max_length=500)


class SetFavoriteRequest(BaseModel):
    favorite: bool


class AnalysisModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["gateway"]


_change_origin: ContextVar[str | None] = ContextVar("change_origin", default=None)
_change_base: ContextVar[tuple | None] = ContextVar("change_base", default=None)
_change_spans: ContextVar[list | None] = ContextVar("change_spans", default=None)


class ChangeNotifier:
    def __init__(self, fingerprint_provider: Callable | None = None) -> None:
        self.version = 0
        self.last_name = "library"
        self.last_payload: dict[str, Any] = {"version": 0}
        self._condition = asyncio.Condition()
        self._events = deque(maxlen=256)
        self._fingerprint_provider = fingerprint_provider
        self._acknowledged = {}

    async def publish(self, name: str = "library", payload: dict[str, Any] | None = None) -> None:
        async with self._condition:
            self.version += 1
            self.last_name = name
            self.last_payload = payload or {"version": self.version}
            self._events.append((self.version, name, _change_origin.get()))
            if name == "library" and _change_origin.get():
                spans = _change_spans.get()
                if spans is None and self._fingerprint_provider and _change_base.get() is not None:
                    spans = [(_change_base.get(), self._fingerprint_provider())]
                for base, current in spans or []:
                    if base != current:
                        self._acknowledged[current] = base
                while len(self._acknowledged) > 256:
                    del self._acknowledged[next(iter(self._acknowledged))]
            self._condition.notify_all()

    def already_published(self, before: tuple, after: tuple) -> bool:
        seen = set()
        while after != before:
            if after in seen or after not in self._acknowledged:
                return False
            seen.add(after)
            after = self._acknowledged[after]
        return True

    def library_payload(self, since: int) -> dict[str, Any]:
        origins = {
            origin
            for version, name, origin in self._events
            if version > since and name == "library"
        }
        if self._events and since < self._events[0][0] - 1:
            origins.add(None)  # Missing history must not suppress a background update.
        return {"version": self.version, "origins": list(origins)}

    async def wait(self, last_version: int) -> int:
        async with self._condition:
            await self._condition.wait_for(lambda: self.version > last_version)
            return self.version

    async def wait_named(self, last_version: int) -> tuple[int, str, dict[str, Any]]:
        async with self._condition:
            await self._condition.wait_for(lambda: self.version > last_version)
            return self.version, self.last_name, self.last_payload


def _library_facets(all_items, tags):
    return {
        "authors": sorted({item.author for item in all_items}),
        "content_types": [
            {"value": code, "label": label}
            for code, label in CONTENT_TYPE_LABELS.items()
            if any(item.content_type == code for item in all_items)
        ],
        "tags": sorted(row["name"] for row in tags["tags"] if row["count"] > 0),
        "tag_details": tags["tags"],
        "sidebar_tags": tags["sidebar"],
        "tag_aliases": tags["aliases"],
    }


def _item_payload(item: Any, *, query: str = "", fuzzy: bool = False) -> dict[str, Any]:
    payload = item.model_dump(mode="json", exclude={"body_markdown"})
    payload["content_type_label"] = CONTENT_TYPE_LABELS.get(item.content_type, "其他")
    payload["status"] = label_entry_status(item.status)
    payload["published_at"] = beijing_iso(item.published_at)
    payload["published_display"] = format_beijing(item.published_at)
    payload["captured_at"] = beijing_iso(item.captured_at)
    payload["captured_display"] = format_beijing(item.captured_at)
    payload["inspirations"] = [value.model_dump(mode="json") for value in item.inspirations]
    if query.strip():
        match = LibraryCatalog.search_match(item, query, fuzzy=fuzzy)
        if match is not None:
            payload["search_match"] = match
    return payload


def _job_payload(job: Any) -> dict[str, Any]:
    return {
        "id": job.id,
        "kind": job.kind,
        "status": job.status.value,
        "progress": job.progress,
        "result": job.result,
        "error_code": job.error_code,
        "error_message": job.error_message,
    }


def _event(name: str, payload: Any) -> str:
    return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _topic_payload(value: dict[str, Any]) -> dict[str, Any]:
    labels = {
        "overview": "专题总览",
        "comparison": "跨来源对比表",
        "evidence_map": "证据地图",
        "consensus": "共识与分歧",
        "decision_brief": "决策简报",
        "faq": "专题 FAQ",
        "note": "专题笔记",
    }
    topic = dict(value["topic"])
    topic["created_display"] = format_beijing(topic.get("created_at"))
    topic["updated_display"] = format_beijing(topic.get("updated_at"))
    artifacts = []
    for raw in value.get("artifacts", []):
        artifact = dict(raw)
        artifact["kind_label"] = labels.get(artifact["kind"], artifact["kind"])
        artifact["status_label"] = (
            "需要更新" if artifact["status"] == "needs_update" else "当前版本"
        )
        artifact["created_display"] = format_beijing(artifact.get("created_at"))
        artifact["html"] = render_topic_note(artifact["content_markdown"])
        artifacts.append(artifact)
    return {**value, "topic": topic, "artifacts": artifacts}


async def _watch_catalog(
    catalog: LibraryCatalog,
    notifier: ChangeNotifier,
    stop_event: asyncio.Event,
) -> None:
    roots: list[Path] = []
    legacy = catalog.vault_path / "wiki" / "sources"
    creators = catalog.vault_path / "creators"
    topics = catalog.vault_path / "topics"
    roots.extend(path for path in (legacy, creators, topics) if path.is_dir())
    if not roots:
        roots = [catalog.vault_path]
    known_fingerprint = catalog.fingerprint

    def refresh_snapshot():
        with catalog.tags.vault.entry_operations_locked():
            current = catalog.compute_fingerprint()
            if current != known_fingerprint:
                catalog.refresh()
            return current

    async for _changes in awatch(
        *roots,
        stop_event=stop_event,
        rust_timeout=500,
        yield_on_timeout=True,
    ):
        current = await asyncio.to_thread(refresh_snapshot)
        if current == known_fingerprint:
            continue
        published = notifier.already_published(known_fingerprint, current)
        known_fingerprint = current
        if not published:
            await notifier.publish()


class FavoritesFilterBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    folder_id: str | None = None
    query: str = ""
    only_new: bool = False
    only_unimported: bool = False


class FavoritesSelectionChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    work_id: str = Field(min_length=1)
    selected: bool


class FavoritesSelectionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    selected: bool | None = None
    work_ids: list[str] | None = None
    folder_id: str | None = None
    filters: FavoritesFilterBody | None = None
    changes: list[FavoritesSelectionChange] | None = None

    @model_validator(mode="after")
    def one_selection_shape(self) -> FavoritesSelectionBody:
        if self.changes is not None:
            if (
                self.selected is not None
                or self.work_ids is not None
                or self.folder_id is not None
                or self.filters is not None
            ):
                raise ValueError("混合选择不能同时指定整批选择或筛选")
            if not self.changes:
                raise ValueError("选择变更不能为空")
            work_ids = [item.work_id for item in self.changes]
            if len(set(work_ids)) != len(work_ids):
                raise ValueError("同一作品不能在一次选择里重复出现")
        elif self.selected is None:
            raise ValueError("必须指定选择结果")
        return self


class FavoritesConfirmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    accept_partial: bool = False


def create_app(
    config: AppConfig | None = None,
    *,
    config_path: Path | None = None,
    service: DouyinWikiService | None = None,
    start_watcher: bool = True,
) -> FastAPI:
    cfg = config or load_config()
    target_config_path = config_path or default_config_path()
    core = service or DouyinWikiService(cfg)
    if service is None:
        core.initialize_runtime()
    else:
        core.database.initialize()
        core.recover_entry_trash_operations()
    catalog = LibraryCatalog(cfg.vault_path, core.database, tags=core.tags)
    catalog.refresh()
    notifier = ChangeNotifier(catalog.compute_fingerprint)
    operations = WebOperationService(core)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        stop_event = asyncio.Event()
        task = (
            asyncio.create_task(_watch_catalog(catalog, notifier, stop_event))
            if start_watcher
            else None
        )
        try:
            yield
        finally:
            await operations.auth.close()
            if task:
                stop_event.set()
                with suppress(asyncio.CancelledError, TimeoutError):
                    await asyncio.wait_for(task, timeout=2)
                if not task.done():
                    task.cancel()

    app = FastAPI(
        title="Dou-wiki Web",
        version="0.1",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.exception_handler(SourceConflictError)
    async def handle_source_conflict(_: Request, exc: SourceConflictError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc), **exc.details})

    @app.exception_handler(RequestValidationError)
    async def handle_request_validation_error(
        _: Request, exc: RequestValidationError
    ) -> JSONResponse:
        details = [
            {key: value for key, value in error.items() if key not in {"input", "ctx"}}
            for error in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": details})

    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["127.0.0.1", "localhost", "testserver"],
    )
    package_root = Path(str(files("douyin_wiki.webapp")))
    from .tag_api import install_tag_api

    templates = Jinja2Templates(directory=str(package_root / "templates"))
    app.mount("/static", StaticFiles(directory=str(package_root / "static")), name="static")
    app.state.config = cfg
    app.state.config_path = target_config_path
    app.state.service = core
    app.state.catalog = catalog
    app.state.operations = operations

    async def publish_mutation(
        result: dict[str, Any], *, refresh_catalog: bool = True
    ) -> dict[str, Any]:
        """Keep a completed mutation successful when a UI refresh needs retrying."""
        warnings = list(result.get("warnings") or [])
        if refresh_catalog:
            try:
                await asyncio.to_thread(catalog.refresh)
            except Exception as exc:
                warnings.append(f"操作已完成，但网页目录刷新失败：{exc}")
        try:
            await notifier.publish()
        except Exception as exc:
            warnings.append(f"操作已完成，但网页更新通知失败：{exc}")
        return {**result, "warnings": warnings}

    install_tag_api(app, core, catalog, publish_mutation)

    def read_tag_overview(*, refresh: bool = False):
        if refresh:
            with core.vault.entry_operations_locked(blocking=False) as acquired:
                if acquired and catalog.compute_fingerprint() != catalog.fingerprint:
                    catalog.refresh()
        return core.tags.overview(catalog.list_items(), persist=False)

    def _local_write_origin_ok(request: Request) -> bool:
        """Require Origin or Referer to match this local host on write requests.

        The app binds to 127.0.0.1/localhost only. Same-origin browser UI always
        sends Origin (fetch/XHR) or Referer (form posts); both must match
        http(s)://{Host}. Fetch Metadata still rejects cross-site / same-site
        writes. Headerless mutating clients (curl without -H Origin/Referer)
        are rejected so a local process cannot CSRF the Web API blindly.
        """
        if request.headers.get("sec-fetch-site", "").lower() in {"cross-site", "same-site"}:
            return False
        host = (request.headers.get("host") or "").strip()
        if not host:
            return False
        allowed = {f"http://{host}", f"https://{host}"}
        origin = (request.headers.get("origin") or "").strip().rstrip("/")
        if origin:
            return origin in allowed
        referer = (request.headers.get("referer") or "").strip()
        if referer:
            parsed = urlsplit(referer)
            if not parsed.scheme or not parsed.netloc:
                return False
            return f"{parsed.scheme}://{parsed.netloc}" in allowed
        return False

    @app.middleware("http")
    async def same_origin(request: Request, call_next):
        if request.method in {"POST", "PUT", "PATCH", "DELETE"} and not _local_write_origin_ok(
            request
        ):
            return JSONResponse({"detail": "拒绝跨来源请求"}, status_code=403)
        origin = request.headers.get("X-Douku-Client", "")[:80]
        token = _change_origin.set(origin or None)
        spans = []
        span_token = _change_spans.set(spans)

        def observe_entry_write():
            before = catalog.compute_fingerprint()
            return lambda: spans.append((before, catalog.compute_fingerprint()))

        observer_token = entry_operation_observer.set(
            observe_entry_write if request.method in {"POST", "PUT", "PATCH", "DELETE"} else None
        )
        try:
            response = await call_next(request)
        finally:
            _change_origin.reset(token)
            _change_spans.reset(span_token)
            entry_operation_observer.reset(observer_token)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: https:; style-src 'self'; "
            "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        return response

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request):
        return templates.TemplateResponse(
            request,
            "app.html",
            {"page_title": "资料库", "initial_entry_id": "", "web_version": WEB_VERSION},
        )

    def shell_page(
        request: Request,
        *,
        title: str,
        entry_id: str = "",
        topic_id: str = "",
        status_code: int = 200,
        missing: bool = False,
    ):
        return templates.TemplateResponse(
            request,
            "app.html",
            {
                "page_title": title,
                "initial_entry_id": entry_id,
                "initial_topic_id": topic_id,
                "web_version": WEB_VERSION,
                "missing": missing,
            },
            status_code=status_code,
        )

    @app.get("/articles/{entry_id}", response_class=HTMLResponse)
    async def article_page(request: Request, entry_id: str):
        item = catalog.get(entry_id)
        if item is None:
            return shell_page(request, title="页面不存在", status_code=404, missing=True)
        return shell_page(request, title=item.title, entry_id=entry_id)

    @app.get("/topics/{topic_id}", response_class=HTMLResponse)
    async def topic_page(request: Request, topic_id: str):
        try:
            value = await asyncio.to_thread(core.get_topic, topic_id)
        except KeyError:
            return shell_page(request, title="页面不存在", status_code=404, missing=True)
        return shell_page(
            request,
            title=value["topic"]["title"],
            topic_id=topic_id,
        )

    @app.get("/topics", response_class=HTMLResponse)
    async def topics_page(request: Request):
        return templates.TemplateResponse(
            request,
            "app.html",
            {
                "page_title": "专题",
                "initial_entry_id": "",
                "initial_topic_id": "",
                "web_version": WEB_VERSION,
            },
        )

    @app.get("/tags", response_class=HTMLResponse)
    async def tags_page(request: Request):
        return templates.TemplateResponse(
            request,
            "app.html",
            {
                "page_title": "标签管理",
                "initial_entry_id": "",
                "web_version": WEB_VERSION,
            },
        )

    @app.get("/trash", response_class=HTMLResponse)
    async def trash_page(request: Request):
        return templates.TemplateResponse(
            request,
            "app.html",
            {
                "page_title": "废纸篓",
                "initial_entry_id": "",
                "initial_topic_id": "",
                "web_version": WEB_VERSION,
            },
        )

    @app.get("/settings/analysis", response_class=HTMLResponse)
    async def analysis_settings_page(request: Request):
        return templates.TemplateResponse(
            request,
            "app.html",
            {
                "page_title": "导入分析",
                "initial_entry_id": "",
                "initial_topic_id": "",
                "web_version": WEB_VERSION,
            },
        )

    @app.get("/settings/model", response_class=HTMLResponse)
    async def model_settings_page(request: Request):
        return shell_page(request, title="页面不存在", status_code=404, missing=True)

    @app.get("/api/library")
    async def library(
        q: str = "",
        author: str = "",
        content_type: str = "",
        tag: str = "",
        inspiration_only: bool = False,
        recent: bool = False,
        fuzzy: bool = False,
        limit: int | None = Query(None, ge=1, le=500),
        favorites_job: str | None = None,
    ):
        tags = await asyncio.to_thread(read_tag_overview, refresh=True)
        resolved_tags = core.tags.resolve([tag])
        tag = resolved_tags[0] if resolved_tags else ""
        items = catalog.filter(
            query=q,
            fuzzy=fuzzy,
            author=author,
            content_type=content_type,
            tag=tag,
            inspiration_only=inspiration_only,
        )
        if favorites_job:
            try:
                detail = await asyncio.to_thread(core.favorites.get, favorites_job, limit=1)
            except JobStateError as exc:
                raise HTTPException(404, str(exc)) from exc
            entry_ids = set(detail["imported_entry_ids"])
            items = [item for item in items if item.entry_id in entry_ids]
        total = len(items)
        if recent:
            items = items[:20]
        if limit is not None:
            items = items[:limit]
        all_items = catalog.list_items()
        return {
            "items": [_item_payload(item, query=q, fuzzy=fuzzy) for item in items],
            "facets": _library_facets(all_items, tags),
            "total": total,
            "limit": limit,
            "version": catalog.version,
        }

    register_semantic_search(app, core, catalog, _item_payload, _library_facets, read_tag_overview)

    @app.post("/api/captures")
    async def create_capture():
        raise HTTPException(
            status_code=410,
            detail="网页新建请求已停用，请通过 Agent 使用 MCP 工具 capture_douyin。",
        )

    @app.get("/api/articles/{entry_id}")
    async def article(entry_id: str):
        item = catalog.get(entry_id)
        if item is None:
            raise HTTPException(status_code=404, detail="文章不存在")
        materials = await asyncio.to_thread(catalog.article_materials, item)
        return {
            "item": {**_item_payload(item), "local_video_url": materials["local_video_url"]},
            "html": render_article(
                item.body_markdown,
                source_path=item.source_path,
                catalog=catalog,
            ),
            "transcript": materials["transcript"],
            "keyframes": materials["keyframes"],
            "keep_keyframes": materials["keep_keyframes"],
        }

    @app.api_route("/api/articles/{entry_id}/video", methods=["GET", "HEAD"])
    async def article_video(entry_id: str):
        item = catalog.get(entry_id)
        target = await asyncio.to_thread(catalog.local_video_path, item) if item else None
        if target is None:
            raise HTTPException(status_code=404, detail="本地视频不存在或已清理")
        return FileResponse(target, headers={"Cache-Control": "private, no-cache"})

    @app.put("/api/articles/{entry_id}/favorite")
    async def set_article_favorite(entry_id: str, payload: SetFavoriteRequest):
        existing_item = catalog.get(entry_id)
        if existing_item is None:
            raise HTTPException(status_code=404, detail="文章不存在")
        try:
            result = await asyncio.to_thread(core.set_entry_favorite, entry_id, payload.favorite)
        except EntryNotFoundError as exc:
            raise HTTPException(status_code=404, detail="文章不存在") from exc
        mutation = await publish_mutation({})
        item = catalog.get(entry_id) or existing_item
        item_payload = _item_payload(item)
        persisted = result["entry"]
        item_payload.update(
            {
                "favorite": persisted.favorite,
                "media_status": persisted.media_status,
                "retention": persisted.retention.value,
            }
        )
        restore_job = result["restore_job"]
        response = {
            "item": item_payload,
            "restore_job": _job_payload(restore_job) if restore_job else None,
            "warnings": mutation["warnings"],
        }
        return JSONResponse(response, status_code=202 if restore_job else 200)

    @app.get("/api/jobs/{job_id}")
    async def job_status(job_id: str):
        try:
            return operations.get_job(job_id)
        except JobStateError as exc:
            raise HTTPException(status_code=404, detail="任务不存在") from exc

    @app.post("/api/jobs/{job_id}/retry", status_code=202)
    async def retry_job(job_id: str):
        try:
            core.get_job(job_id)
        except JobStateError as exc:
            raise HTTPException(status_code=404, detail="任务不存在") from exc
        try:
            return operations.present(await asyncio.to_thread(core.retry_job, job_id))
        except JobStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.delete("/api/articles/{entry_id}")
    async def trash_article(entry_id: str, payload: ConfirmDestructiveActionRequest):
        try:
            result = await asyncio.to_thread(
                core.trash_entry, entry_id, confirmed=payload.confirmed
            )
        except EntryNotFoundError as exc:
            raise HTTPException(status_code=404, detail="文章不存在") from exc
        except (ValueError, DouyinWikiError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await publish_mutation(result)

    @app.get("/api/trash")
    async def list_trash():
        items = []
        for raw in sorted(
            [*core.list_trashed_entries(), *core.list_trashed_topics()],
            key=lambda item: item["deleted_at"], reverse=True,
        ):
            item = dict(raw)
            item["deleted_display"] = format_beijing(item.get("deleted_at"))
            items.append(item)
        return {"items": items, "total": len(items)}

    @app.post("/api/trash/batch/restore")
    async def restore_trash_items(payload: TrashBatchRequest):
        try:
            result = await asyncio.to_thread(
                core.restore_trashed_entries, payload.trash_ids, confirmed=payload.confirmed
            )
        except EntryNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, DouyinWikiError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await publish_mutation(result)

    @app.post("/api/trash/batch/purge")
    async def permanently_delete_trash_items(payload: TrashBatchRequest):
        try:
            result = await asyncio.to_thread(
                core.permanently_delete_trashed_entries,
                payload.trash_ids,
                confirmed=payload.confirmed,
            )
        except EntryNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await publish_mutation(result, refresh_catalog=False)

    @app.post("/api/trash/{trash_id}/restore")
    async def restore_trash_item(trash_id: str, payload: ConfirmDestructiveActionRequest):
        try:
            result = await asyncio.to_thread(
                core.restore_trashed_entry, trash_id, confirmed=payload.confirmed
            )
        except EntryNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, DouyinWikiError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await publish_mutation(result)

    @app.delete("/api/trash/{trash_id}")
    async def permanently_delete_trash_item(
        trash_id: str, payload: ConfirmDestructiveActionRequest
    ):
        try:
            result = await asyncio.to_thread(
                core.permanently_delete_trashed_entry, trash_id, confirmed=payload.confirmed
            )
        except EntryNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await publish_mutation(result, refresh_catalog=False)

    @app.get("/api/topics")
    async def list_topics():
        values = await asyncio.to_thread(core.list_topics)
        return {"topics": [_topic_payload(item) for item in values]}

    @app.post("/api/topics", status_code=201)
    async def create_topic(payload: CreateTopicRequest):
        try:
            value = await asyncio.to_thread(
                core.create_topic,
                payload.title,
                payload.entry_ids,
                goal=payload.goal,
                instructions=payload.instructions,
                report_date=payload.report_date,
                request_id=payload.request_id,
            )
        except (ValueError, EntryNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await asyncio.to_thread(catalog.refresh)
        await notifier.publish()
        return _topic_payload(value)

    @app.get("/api/topics/{topic_id}")
    async def get_topic(topic_id: str, baseline_id: str | None = None):
        try:
            return _topic_payload(
                await asyncio.to_thread(core.get_topic, topic_id, baseline_id=baseline_id)
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/topics/{topic_id}")
    async def trash_topic(topic_id: str, payload: ConfirmDestructiveActionRequest):
        try:
            result = await asyncio.to_thread(
                core.trash_topic, topic_id, confirmed=payload.confirmed
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="专题不存在") from exc
        except (ValueError, DouyinWikiError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await publish_mutation(result)

    @app.put("/api/topics/{topic_id}/sources")
    async def set_topic_sources(topic_id: str, payload: SetTopicSourcesRequest):
        try:
            value = await asyncio.to_thread(
                core.set_topic_sources,
                topic_id,
                [item.model_dump() for item in payload.sources],
                report_date=payload.report_date,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, EntryNotFoundError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await asyncio.to_thread(catalog.refresh)
        await notifier.publish()
        return _topic_payload(value)

    @app.post("/api/topics/{topic_id}/artifacts", status_code=201)
    async def generate_topic_artifact(topic_id: str):
        raise HTTPException(status_code=410, detail="专题自动生成已停用")

    @app.post("/api/topics/{topic_id}/notes", status_code=201)
    async def save_topic_note(topic_id: str, payload: SaveTopicNoteRequest):
        try:
            artifact = await asyncio.to_thread(
                core.save_topic_note,
                topic_id,
                payload.content,
                title=payload.title,
                confirmed=payload.confirmed,
                request_id=payload.request_id,
                expected_revision=payload.expected_revision,
                expected_review_id=payload.expected_review_id,
                note_type=payload.note_type,
                open_questions=payload.open_questions,
            )
        except ReviewConflictError as exc:
            return JSONResponse(status_code=409, content={
                "detail": str(exc),
                "latest_review": {"id": exc.review_id, "open_questions": exc.questions},
            })
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await asyncio.to_thread(catalog.refresh)
        await notifier.publish()
        result = {
            "topic": (await asyncio.to_thread(core.get_topic, topic_id))["topic"],
            "artifacts": [artifact],
        }
        return _topic_payload(result)["artifacts"][0]

    @app.get("/api/library/events")
    async def library_events(request: Request):
        async def events() -> AsyncIterator[str]:
            version = notifier.version
            yield _event("ready", {"version": version})
            while not await request.is_disconnected():
                try:
                    since = version
                    await asyncio.wait_for(notifier.wait(version), timeout=20)
                    payload = notifier.library_payload(since)
                    version = payload["version"]
                    if payload["origins"]:
                        yield _event("library", payload)
                except TimeoutError:
                    yield ": keep-alive\n\n"

        return StreamingResponse(events(), media_type="text/event-stream")

    @app.get("/api/chat/sessions")
    async def list_sessions():
        raise HTTPException(status_code=410, detail="聊天已停用")

    @app.post("/api/chat/sessions", status_code=201)
    async def create_session():
        raise HTTPException(status_code=410, detail="聊天已停用")

    @app.get("/api/chat/sessions/{session_id}")
    async def get_session(session_id: str):
        raise HTTPException(status_code=410, detail="聊天已停用")

    @app.delete("/api/chat/sessions/{session_id}")
    async def delete_session(session_id: str):
        raise HTTPException(status_code=410, detail="聊天已停用")

    @app.post("/api/chat/sessions/{session_id}/messages")
    async def send_message(session_id: str):
        raise HTTPException(status_code=410, detail="聊天已停用")

    @app.get("/api/settings/model")
    async def get_model_settings():
        raise HTTPException(status_code=410, detail="模型设置已停用")

    @app.post("/api/settings/model")
    async def save_model_settings():
        raise HTTPException(status_code=410, detail="模型设置已停用")

    @app.post("/api/settings/analysis-mode")
    async def save_analysis_mode(_payload: AnalysisModeRequest):
        return analysis_presentation(operations.analysis_mode)

    @app.post("/api/settings/model/test")
    async def test_model_settings():
        raise HTTPException(status_code=410, detail="模型连接测试已停用")

    @app.post("/api/inspirations/confirm")
    async def confirm_inspiration(payload: InspirationDraft):
        if not payload.confirmed:
            raise HTTPException(status_code=400, detail="保存灵感前必须由用户确认")
        if catalog.get(payload.entry_id) is None:
            raise HTTPException(status_code=404, detail="目标文章不存在")
        try:
            entry = await asyncio.to_thread(
                core.add_inspiration,
                payload.entry_id,
                InspirationInput(
                    text=payload.text,
                    quote=payload.quote,
                    start_ms=payload.start_ms,
                    end_ms=payload.end_ms,
                ),
            )
        except EntryNotFoundError as exc:
            raise HTTPException(status_code=404, detail="目标文章尚未进入知识索引") from exc
        await asyncio.to_thread(catalog.refresh)
        await notifier.publish()
        return {
            "status": "灵感已保存",
            "entry_id": entry.id,
            "inspirations": [item.model_dump(mode="json") for item in entry.inspirations],
        }

    @app.get("/media/{media_path:path}")
    async def media(media_path: str):
        target = catalog.safe_media_path(media_path)
        if target is None:
            raise HTTPException(status_code=404, detail="图片不存在或不允许访问")
        return FileResponse(target, headers={"Cache-Control": "private, max-age=3600"})

    async def favorites_call(method, *args, **kwargs):
        try:
            return await asyncio.to_thread(method, *args, **kwargs)
        except EntryNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except JobStateError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/favorites/daily-sync")
    async def favorites_daily_sync(day: str | None = None):
        return await favorites_call(core.favorites_daily.get, day)

    @app.post("/api/favorites/imports")
    async def favorites_scan():
        raise HTTPException(
            status_code=410,
            detail="网页新建请求已停用，请通过 Agent 使用 MCP 工具 scan_favorites。",
        )

    @app.get("/api/favorites/imports")
    async def favorites_history(limit: int = Query(50, ge=1, le=200)):
        return add_display_labels(await favorites_call(core.favorites.history, limit=limit))

    @app.get("/api/favorites/imports/{job_id}")
    async def favorites_detail(
        job_id: str,
        page: int = Query(1, ge=1),
        limit: int = Query(50, ge=1, le=200),
        folder_id: str | None = None,
        query: str = "",
        only_new: bool = False,
        only_unimported: bool = False,
    ):
        options = {"only_unimported": True} if only_unimported else {}
        return add_display_labels(
            await favorites_call(
                core.favorites.get,
                job_id,
                page=page,
                limit=limit,
                folder_id=folder_id,
                query=query,
                only_new=only_new,
                **options,
            )
        )

    @app.post("/api/favorites/imports/{job_id}/selection")
    async def favorites_selection(job_id: str, body: FavoritesSelectionBody):
        if body.changes is not None:
            return add_display_labels(
                await favorites_call(
                    core.favorites.select,
                    job_id,
                    changes=[(item.work_id, item.selected) for item in body.changes],
                )
            )
        if body.filters is not None:
            if body.work_ids is not None or body.folder_id is not None:
                raise HTTPException(422, "筛选选择不能同时指定作品或收藏夹")
            return add_display_labels(
                await favorites_call(
                    core.favorites.select_filtered,
                    job_id,
                    selected=body.selected,
                    **body.filters.model_dump(),
                )
            )
        return add_display_labels(
            await favorites_call(
                core.favorites.select,
                job_id,
                selected=body.selected,
                work_ids=body.work_ids,
                folder_id=body.folder_id,
            )
        )

    @app.post("/api/favorites/imports/{job_id}/confirm", status_code=202)
    async def favorites_confirm(job_id: str, body: FavoritesConfirmBody):
        job = await favorites_call(core.favorites.confirm, job_id, **body.model_dump())
        return {"job_id": job.id, "status": job.status}

    @app.post("/api/favorites/imports/{job_id}/retry", status_code=202)
    async def favorites_retry(job_id: str):
        job = await favorites_call(core.favorites.retry_failed, job_id)
        return {"job_id": job.id, "status": job.status}

    from .operation_api import register_operation_routes

    register_operation_routes(
        app,
        core=core,
        operations=operations,
        catalog=catalog,
        templates=templates,
        notifier=notifier,
        web_version=WEB_VERSION,
    )

    @app.get("/{full_path:path}", response_class=HTMLResponse)
    async def spa_fallback(request: Request, full_path: str):
        """Serve the SPA shell for unknown browser paths instead of bare JSON 404."""
        if full_path.startswith(("api/", "static/", "media/")):
            raise HTTPException(status_code=404, detail="Not Found")
        accept = request.headers.get("accept", "")
        if "text/html" not in accept and "*/*" not in accept and accept != "":
            raise HTTPException(status_code=404, detail="Not Found")
        return templates.TemplateResponse(
            request,
            "app.html",
            {
                "page_title": "页面不存在",
                "initial_entry_id": "",
                "initial_topic_id": "",
                "web_version": WEB_VERSION,
            },
            status_code=404,
        )

    return app


def run_web(config_path: Path | None = None) -> None:
    config = load_config(config_path)
    if not config.web.enabled:
        raise RuntimeError("Web 服务未启用，请在配置中设置 web.enabled=true")
    uvicorn.run(
        create_app(config, config_path=config_path or default_config_path()),
        host=config.web.host,
        port=config.web.port,
        access_log=False,
    )
