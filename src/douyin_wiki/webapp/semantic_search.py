"""Read-only, scoped text search using the existing knowledge index."""

import asyncio
import sqlite3
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import HTTPException, Query

from ..errors import DouyinWikiError, ExternalToolError
from ..time_utils import utc_now


def register_semantic_search(app, core, catalog, item_payload, facets, read_tags):
    @app.get("/api/library/search")
    async def search(
        q: str = Query("", max_length=2000),
        author: Annotated[list[str] | None, Query()] = None,
        type: Annotated[list[str] | None, Query()] = None,
        tag: Annotated[list[str] | None, Query()] = None,
        source: Annotated[list[str] | None, Query()] = None,
        inspiration_only: bool = False,
        section: Literal["all", "recent", "favorite", "inspiration"] = "all",
        favorites_job: str | None = None,
        topic_id: str | None = None,
        limit: int = Query(100, ge=1, le=500),
    ):
        overview = await asyncio.to_thread(read_tags, refresh=True)
        all_items = catalog.list_items()
        resolved_tags = set(core.tags.resolve(tag or []))
        items = [
            item
            for item in all_items
            if (not author or item.author in author)
            and (not type or item.content_type in type)
            and (not resolved_tags or resolved_tags.intersection(item.tags))
            and (not source or item.source_kind in source)
            and (not inspiration_only or item.inspirations)
            and (section != "favorite" or item.favorite)
            and (section != "inspiration" or item.inspirations)
            and (
                section != "recent"
                or (
                    item.captured_at is not None
                    and item.captured_at >= utc_now() - timedelta(days=7)
                )
            )
        ]
        try:
            if favorites_job:
                selected = set(
                    (await asyncio.to_thread(core.favorites.get, favorites_job, limit=1))[
                        "imported_entry_ids"
                    ]
                )
                items = [item for item in items if item.entry_id in selected]
            if topic_id:
                try:
                    topic = await asyncio.to_thread(core.database.get_topic, topic_id)
                except KeyError as exc:
                    raise HTTPException(404, str(exc)) from exc
                selected = {item.entry_id for item in topic.sources if item.enabled}
                items = [item for item in items if item.entry_id in selected]
        except DouyinWikiError as exc:
            raise HTTPException(404, str(exc)) from exc

        semantic_notice = "语义检索覆盖已入库资料；只读笔记可使用关键词搜索"

        def pack(matched, mode, notice, evidence):
            shown = matched[:limit]
            truncated = len(matched) > len(shown)
            if truncated:
                notice = f"{notice} 显示前 {len(shown)} 条。"
            return shown, mode, notice, evidence, truncated, len(matched)

        def retrieve():
            if not q.strip() or not items:
                return [], "semantic", "当前范围没有匹配证据", {}, False, 0
            try:
                core.embeddings.signature()
                if core.embeddings.provider_name.startswith("sentence-transformers:"):
                    found = core.search_knowledge(
                        q,
                        entry_ids=[item.entry_id for item in items if item.database_managed],
                        limit=limit * 3,
                        scope_cosine_floor=False,
                    )
                    if not core.embeddings.last_error:
                        by_id = {item.entry_id: item for item in items}
                        ordered, evidence = [], {}
                        for match in found:
                            if match.entry_id not in by_id:
                                continue
                            if match.entry_id not in evidence:
                                evidence[match.entry_id] = []
                                ordered.append(by_id[match.entry_id])
                            payload = match.model_dump(mode="json")
                            if match.match_kind is not None:
                                payload["match_kind"] = match.match_kind
                            if match.transcript_range_ms is not None:
                                payload["transcript_range_ms"] = list(match.transcript_range_ms)
                            evidence[match.entry_id].append(payload)
                        notice = semantic_notice
                        if ordered and all(hit.match_method == "semantic_weak" for hit in found):
                            notice = "没有找到足够的证据。下方仅列出相近内容，供浏览。"
                        shown, mode, notice, evidence, truncated, total = pack(
                            ordered, "semantic", notice, evidence
                        )
                        # A saturated candidate window can still hide later unique entries
                        # behind duplicate evidence, even when this page is not full.
                        if not truncated and len(found) >= limit * 3:
                            truncated = True
                            notice = f"{notice} 显示前 {len(shown)} 条。"
                        return shown, mode, notice, evidence, truncated, total
            except (ExternalToolError, OSError, sqlite3.Error, ValueError):
                pass
            keyword_ids = {item.entry_id for item in catalog.filter(query=q)}
            return pack(
                [item for item in items if item.entry_id in keyword_ids],
                "keyword",
                (
                    "语义检索暂不可用，已显示关键词结果。请检查本地模型与索引；首次准备模型后需重启服务。"
                ),
                {},
            )

        found, mode, notice, evidence, truncated, total = await asyncio.to_thread(retrieve)
        return {
            "items": [
                {**item_payload(item), "search_evidence": evidence.get(item.entry_id, [])}
                for item in found
            ],
            "facets": facets(all_items, overview),
            "total": total,
            "truncated": truncated,
            "limit": limit,
            "mode": mode,
            "notice": notice,
            "version": catalog.version,
        }
