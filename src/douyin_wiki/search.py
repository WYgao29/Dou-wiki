from __future__ import annotations

import json
import re
import uuid
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import AbstractContextManager
from typing import Any

from .adapters.embeddings import EmbeddingService, cosine_similarity
from .database import Database, lexical_tokens
from .errors import EntryNotFoundError
from .models import AnalysisResult, EntryRecord, Evidence, OCRObservation, TranscriptSegment
from .timing import audio_timing, coarse_label


def _transcript_chunks(
    segments: Iterable[tuple[int, int, str]],
) -> Iterator[tuple[int, int, str]]:
    parts: list[str] = []
    start = end = size = 0
    for segment_start, segment_end, text in segments:
        if parts and size + len(text) > 800:
            yield start, end, "".join(parts)
            parts, size = [], 0
        if not parts:
            start, end = segment_start, segment_end
        end = max(end, segment_end)
        parts.append(text)
        size += len(text)
    if parts:
        yield start, end, "".join(parts)


class KnowledgeIndexer:
    def __init__(
        self,
        database: Database,
        embeddings: EmbeddingService,
        *,
        entry_operations_locked: Callable[[], AbstractContextManager[bool]],
    ) -> None:
        self.database = database
        self.embeddings = embeddings
        self.entry_operations_locked = entry_operations_locked

    def ensure_embedding_compatibility(self) -> int:
        """Rebuild cached vectors if the effective local embedding model changed."""
        signature = self.embeddings.signature()
        if self.database.get_index_metadata("embedding_signature") == signature:
            return 0
        with self.entry_operations_locked():
            if self.database.get_index_metadata("embedding_signature") == signature:
                return 0
            entries = self.database.list_entries()
            # Each entry commits separately. An interrupted rebuild must be retried by either model.
            self.database.set_index_metadata("embedding_signature", "rebuilding")
            for entry in entries:
                self.index_entry(entry, self.database.get_entry_data(entry.id))
            final_signature = self.embeddings.signature()
            if final_signature != signature:
                # Rebuild the whole corpus if the model switched to the fallback midway.
                for entry in entries:
                    self.index_entry(entry, self.database.get_entry_data(entry.id))
            self.database.set_index_metadata("embedding_signature", final_signature)
            return len(entries)

    def record_embedding_signature(self) -> None:
        self.database.set_index_metadata("embedding_signature", self.embeddings.signature())

    def index_entry(
        self, entry: EntryRecord, data: dict[str, Any], *, persist: bool = True
    ) -> list[dict[str, Any]]:
        analysis = AnalysisResult.model_validate(data["analysis"])
        inspirations_text = "\n".join(inspiration.text for inspiration in entry.inspirations)
        tags_text = " ".join(entry.tags)
        chunks: list[dict[str, Any]] = []

        def add(
            kind: str,
            text: str,
            timestamp_ms: int | None = None,
            image_index: int | None = None,
            stale: bool = False,
            chunk_id: str | None = None,
        ) -> None:
            clean = text.strip()
            if clean:
                chunks.append(
                    {
                        "id": chunk_id or uuid.uuid4().hex,
                        "kind": kind,
                        "text": clean,
                        "timestamp_ms": timestamp_ms,
                        "image_index": image_index,
                        # The physical SQLite column keeps its legacy name for a
                        # non-destructive schema migration.
                        "purposes_text": inspirations_text,
                        "tags_text": tags_text,
                        "stale": stale,
                    }
                )

        summary_context = "\n".join(
            filter(
                None,
                [
                    entry.title,
                    f"内容类型：{analysis.content_type}",
                    analysis.one_liner,
                    analysis.relevance_to_inspiration,
                ],
            )
        )
        add("summary", summary_context)
        for inspiration in entry.inspirations:
            inspiration_text = inspiration.text
            if inspiration.quote:
                inspiration_text += f"\n指定原句：{inspiration.quote}"
            add("inspiration", inspiration_text, inspiration.start_ms)
        for value in analysis.takeaways:
            add("takeaway", value)
        for value in analysis.actions:
            add("action", value)
        for atom in analysis.knowledge_atoms:
            contextual_text = "\n".join(
                filter(
                    None,
                    [
                        entry.title,
                        f"内容类型：{analysis.content_type}",
                        f"灵感：{inspirations_text}" if inspirations_text else "",
                        atom.context,
                        atom.statement,
                        f"原文：{atom.quote}" if atom.quote else "",
                    ],
                )
            )
            add(
                "knowledge_atom",
                contextual_text,
                atom.timestamp_ms,
                atom.image_index,
                stale=atom.stale,
                chunk_id=f"{entry.id}:atom:{atom.id}",
            )
        transcript = [
            TranscriptSegment.model_validate(item) for item in data.get("transcript_corrected", [])
        ]
        for start, _, text in _transcript_chunks(
            (row.start_ms, row.end_ms, row.text) for row in transcript
        ):
            add("transcript", text, start)

        post_text = str(data.get("metadata", {}).get("post_text") or "").strip()
        if post_text:
            add("post_text", post_text)
        for observation_data in data.get("ocr", []):
            observation = OCRObservation.model_validate(observation_data)
            add(
                "image_ocr" if observation.image_index is not None else "ocr",
                observation.text,
                observation.timestamp_ms,
                observation.image_index,
            )

        vectors = self.embeddings.embed(
            [chunk["text"] + "\n" + inspirations_text for chunk in chunks],
            persistent=True,
        )
        for chunk, vector in zip(chunks, vectors, strict=True):
            chunk["embedding"] = vector
        if persist:
            self.database.replace_chunks(entry.id, chunks)
        return chunks

    def build_relations(
        self, entry: EntryRecord, data: dict[str, Any], *, persist: bool = True
    ) -> list[dict[str, Any]]:
        analysis = AnalysisResult.model_validate(data["analysis"])
        source_text = "\n".join(
            [
                analysis.one_liner,
                *analysis.takeaways,
                *[atom.statement for atom in analysis.knowledge_atoms],
                *[inspiration.text for inspiration in entry.inspirations],
            ]
        )
        source_vector = self.embeddings.embed([source_text], persistent=True)[0]
        candidates: list[tuple[float, dict[str, Any]]] = []
        for row in self.database.fetch_chunks(include_stale=False):
            if row["entry_id"] == entry.id or row["kind"] != "summary" or not row["embedding_json"]:
                continue
            vector = json.loads(row["embedding_json"])
            score = cosine_similarity(source_vector, vector)
            if score >= 0.65:
                target = self.database.get_entry(row["entry_id"])
                relation_type = "semantic" if score >= 0.82 else "maintenance_suggestion"
                candidates.append(
                    (
                        score,
                        {
                            "target_entry_id": target.id,
                            "target_title": target.title,
                            "target_source_path": target.source_path,
                            "relation_type": relation_type,
                            "reason": (
                                "灵感、摘要或核心观点高度相关"
                                if relation_type == "semantic"
                                else "语义可能相关，建议在维护时人工确认"
                            ),
                            "confidence": score,
                        },
                    )
                )
        relations: list[dict[str, Any]] = []
        contradiction_targets: set[str] = set()
        for contradiction in analysis.contradictions:
            try:
                target = self.database.get_entry(contradiction.conflicts_with_entry_id)
            except EntryNotFoundError:  # invalid model output must not break ingestion
                continue
            contradiction_targets.add(target.id)
            relations.append(
                {
                    "target_entry_id": target.id,
                    "target_title": target.title,
                    "target_source_path": target.source_path,
                    "relation_type": "contradiction",
                    "reason": contradiction.reason,
                    "confidence": contradiction.confidence,
                }
            )
        semantic = [
            item
            for _, item in sorted(candidates, key=lambda candidate: candidate[0], reverse=True)
            if item["target_entry_id"] not in contradiction_targets
        ]
        relations.extend(semantic[:5])
        if persist:
            self.database.replace_relations(entry.id, relations)
        return relations

    def find_related_claims(self, text: str, *, limit: int = 12) -> list[dict[str, Any]]:
        """Provide local prior claims as bounded context for contradiction detection."""
        if not text.strip():
            return []
        query_vector = self.embeddings.embed([text[:12_000]])[0]
        candidates: list[tuple[float, dict[str, Any]]] = []
        for row in self.database.fetch_chunks(include_stale=False):
            if row["kind"] not in {"claim", "knowledge_atom"} or not row["embedding_json"]:
                continue
            score = cosine_similarity(query_vector, json.loads(row["embedding_json"]))
            if score < 0.45:
                continue
            entry = self.database.get_entry(row["entry_id"])
            entry_data = self.database.get_entry_data(entry.id)
            analysis_data = entry_data.get("analysis", {})
            claim = next(
                (
                    item
                    for item in analysis_data.get("knowledge_atoms", [])
                    if f"{entry.id}:atom:{item.get('id')}" == row["id"]
                ),
                None,
            ) or next(
                (
                    item
                    for item in analysis_data.get("claims", [])
                    if item.get("text") == row["text"]
                ),
                {},
            )
            candidates.append(
                (
                    score,
                    {
                        "entry_id": entry.id,
                        "entry_title": entry.title,
                        "source_path": entry.source_path,
                        "original_url": entry.original_url,
                        "claim_id": claim.get("id"),
                        "claim_text": claim.get("statement") or claim.get("text") or row["text"],
                        "source_quote": claim.get("quote") or claim.get("source_quote"),
                        "similarity": round(score, 4),
                    },
                )
            )
        return [
            item
            for _, item in sorted(candidates, key=lambda candidate: candidate[0], reverse=True)[
                :limit
            ]
        ]


class KnowledgeSearch:
    def __init__(self, database: Database, embeddings: EmbeddingService) -> None:
        self.database = database
        self.embeddings = embeddings

    def search(
        self,
        query: str,
        *,
        include_stale: bool = False,
        limit: int = 10,
        entry_ids: Collection[str] | None = None,
        scope_cosine_floor: bool = True,
    ) -> list[Evidence]:
        cleaned = query.strip()
        if not cleaned or (entry_ids is not None and not entry_ids):
            return []
        allowed_ids = None if entry_ids is None else tuple(dict.fromkeys(entry_ids))
        fts_query = _fts_query(cleaned)
        relaxed_fts_query = _fts_query(cleaned, relaxed=True)
        lexical_rows = self.database.fts_search(
            fts_query,
            relaxed_query=(relaxed_fts_query if relaxed_fts_query != fts_query else None),
            raw_query=cleaned,
            include_stale=include_stale,
            limit=max(limit * 5, 50),
            entry_ids=allowed_ids,
        )
        lexical_scores: dict[str, float] = {}
        lexical_ranks: dict[str, int] = {}
        for index, row in enumerate(lexical_rows):
            # bm25() is negative in SQLite FTS5 and its absolute magnitude is not
            # a normalized probability. SQL already orders each FTS channel, so use
            # an explicit channel quality and a small reciprocal-rank bonus below.
            lexical_scores[row["id"]] = float(row.get("match_quality", 1.0))
            lexical_ranks[row["id"]] = index

        query_vector = self.embeddings.embed([cleaned])[0]
        rows = self.database.fetch_chunks(include_stale=include_stale, entry_ids=allowed_ids)
        results: list[tuple[float, dict[str, Any]]] = []
        for row in rows:
            vector_score = 0.0
            if row["embedding_json"]:
                vector_score = max(
                    0.0, cosine_similarity(query_vector, json.loads(row["embedding_json"]))
                )
            lexical_score = lexical_scores.get(row["id"], 0.0)
            rank_bonus = 1.0 / (60 + lexical_ranks[row["id"]]) if row["id"] in lexical_ranks else 0
            inspiration_bonus = 0.12 if _contains_overlap(cleaned, row["purposes_text"]) else 0.0
            # Type priority can rank relevant evidence, but cannot by itself make an
            # unrelated chunk eligible inside a topic or Gateway entry boundary.
            # The library page turns scope_cosine_floor off so a weak in-range vector
            # hit is kept. A zero vector with no lexical or inspiration overlap is not.
            if lexical_score == 0 and inspiration_bonus == 0:
                if allowed_ids is None:
                    if vector_score < 0.32:
                        continue
                elif scope_cosine_floor:
                    floor = (
                        0.42
                        if row["kind"]
                        in {"knowledge_atom", "inspiration", "summary", "takeaway"}
                        else 0.52
                    )
                    if vector_score < floor:
                        continue
                elif vector_score <= 0:
                    continue
            kind_bonus = {
                "knowledge_atom": 0.12,
                "inspiration": 0.08,
                "summary": 0.04,
                "takeaway": 0.03,
                "transcript": 0.0,
                "ocr": 0.0,
                "image_ocr": 0.0,
            }.get(row["kind"], 0.01)
            score = (
                0.49 * lexical_score
                + 0.39 * vector_score
                + inspiration_bonus
                + rank_bonus
                + kind_bonus
            )
            if score > 0.05:
                results.append((score, row))

        per_entry: dict[str, int] = defaultdict(int)
        evidence: list[Evidence] = []
        for score, row in sorted(results, key=lambda item: item[0], reverse=True):
            if per_entry[row["entry_id"]] >= 3:
                continue
            entry = self.database.get_entry(row["entry_id"])
            relation_reason = {
                "knowledge_atom": "知识原子与问题匹配",
                "inspiration": "用户灵感与问题匹配",
                "summary": "作品摘要与问题匹配",
                "takeaway": "核心收获与问题匹配",
                "transcript": "逐字稿片段与问题匹配",
                "ocr": "视频画面文字与问题匹配",
                "image_ocr": "图片文字与问题匹配",
                "post_text": "作品正文与问题匹配",
            }.get(row["kind"])
            saved = self.database.get_entry_data(entry.id)
            transcript = saved.get("transcript_corrected") or saved.get("transcript_raw", [])
            source, quote = "", row["text"]
            transcript_range = None
            if row["kind"] == "transcript":
                source = "audio"
                # Match the stored chunk against the current corrected transcript.
                # This also recovers ranges for indexes created before the Web jump.
                transcript_range = next(
                    (
                        (start, end)
                        for start, end, text in _transcript_chunks(
                            (segment["start_ms"], segment["end_ms"], segment["text"])
                            for segment in saved.get("transcript_corrected", [])
                        )
                        if start == row["timestamp_ms"] and text.strip() == row["text"]
                    ),
                    None,
                )
            elif row["kind"] == "knowledge_atom":
                atom = next(
                    (
                        item
                        for item in saved.get("analysis", {}).get("knowledge_atoms", [])
                        if f"{entry.id}:atom:{item.get('id')}" == row["id"]
                    ),
                    {},
                )
                source, quote = atom.get("provenance"), atom.get("quote")
            timing = audio_timing(
                transcript if source in {"audio", "audio+ocr"} else [], row["timestamp_ms"], quote
            )
            label = coarse_label(timing)
            evidence.append(
                Evidence(
                    entry_id=entry.id,
                    title=entry.title,
                    snippet=(label + "\n" if label else "") + row["text"],
                    **timing,
                    timestamp_ms=row["timestamp_ms"],
                    image_index=row.get("image_index"),
                    match_kind=row["kind"],
                    transcript_range_ms=transcript_range,
                    original_url=entry.original_url,
                    inspirations=entry.inspirations,
                    relation_reason=relation_reason,
                    status=entry.status,
                    confidence=max(0.0, min(1.0, score)),
                    score=score,
                )
            )
            per_entry[entry.id] += 1
            if len(evidence) >= limit:
                break
        return evidence


def _fts_query(value: str, *, relaxed: bool = False) -> str:
    groups: list[str] = []
    for part in re.split(r"\s+", value):
        tokens = lexical_tokens(part)
        if tokens:
            if relaxed and re.fullmatch(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+", part):
                # A continuous phrase may contain useful terms separated by other
                # words in the document (e.g. 手机技巧 -> 手机拍照技巧). Use CJK
                # bigrams as a lower-weight recall channel without broad unigram hits.
                bigrams = [token for token in tokens if len(token) == 2]
                terms = bigrams or tokens
                groups.append(" OR ".join(f'"{token.replace(chr(34), "")}"' for token in terms))
            else:
                groups.append(" AND ".join(f'"{token.replace(chr(34), "")}"' for token in tokens))
    return " OR ".join(f"({group})" for group in groups)


def _contains_overlap(query: str, text: str) -> bool:
    if not text:
        return False
    normalized_query = re.sub(r"\s+", "", query.lower())
    normalized_text = re.sub(r"\s+", "", text.lower())
    if normalized_query in normalized_text or normalized_text in normalized_query:
        return True
    bigrams = {normalized_query[index : index + 2] for index in range(len(normalized_query) - 1)}
    return bool(
        bigrams and sum(token in normalized_text for token in bigrams) / len(bigrams) >= 0.4
    )
