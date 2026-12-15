from __future__ import annotations

import re
import sqlite3
import unicodedata
import uuid
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import Any, NamedTuple

import numpy as np

from .adapters.embeddings import EmbeddingService, cosine_similarity
from .database import Database, identifier_tokens, lexical_tokens
from .errors import EntryNotFoundError
from .evidence import locate_quote
from .models import (
    AnalysisResult,
    EntryRecord,
    Evidence,
    OCRObservation,
    TimestampQuality,
    TranscriptSegment,
)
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


def _similarities(matrix: np.ndarray, vector: np.ndarray) -> np.ndarray:
    """Cosine per row, including zero vectors from unavailable query models."""
    dots = matrix @ vector
    scale = np.linalg.norm(matrix, axis=1) * np.linalg.norm(vector)
    return np.divide(dots, scale, out=np.zeros_like(dots), where=scale > 0)


def _batch_scores(
    batches: Iterable[list[sqlite3.Row]], query_vector: list[float]
) -> Iterator[tuple[sqlite3.Row, float]]:
    query = np.asarray(query_vector, dtype="<f4")
    for rows in batches:
        matrix = np.zeros((len(rows), query.size), dtype="<f4")
        for i, row in enumerate(rows):
            raw = row["embedding"]
            if raw and len(raw) == query.nbytes:
                matrix[i] = np.frombuffer(raw, dtype="<f4")
        for row, score in zip(rows, _similarities(matrix, query), strict=True):
            yield row, max(0.0, float(score))


class RelationIndex:
    """One set of work-level vectors for all comparisons within a maintenance run."""

    def __init__(self, rows: list[sqlite3.Row]) -> None:
        self.rows = [r for r in rows if r["relation_target"]]
        self.sources = {
            row["entry_id"]: np.frombuffer(row["relation_source"], dtype="<f4")
            for row in rows
            if row["relation_source"]
        }
        self.targets = (
            np.stack([np.frombuffer(row["relation_target"], dtype="<f4") for row in self.rows])
            if self.rows
            else np.empty((0, 0), dtype="<f4")
        )

    def candidates(self, source_id: str, vector: np.ndarray):
        if self.targets.shape[1] != vector.size:
            return
        scores = _similarities(self.targets, vector)
        # Preserve the scalar calculation at the two decision boundaries and in
        # saved confidence values, independent of the BLAS reduction order.
        for i in np.flatnonzero(scores >= 0.65 - 1e-6):
            row = self.rows[i]
            if row["entry_id"] == source_id:
                continue
            score = cosine_similarity(vector, self.targets[i])
            if score >= 0.65:
                yield score, row


def _relation_text(entry: EntryRecord, analysis: AnalysisResult) -> str:
    return "\n".join(
        [
            analysis.one_liner,
            *analysis.takeaways,
            *[atom.statement for atom in analysis.knowledge_atoms],
            *[inspiration.text for inspiration in entry.inspirations],
        ]
    )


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

    @contextmanager
    def read_snapshot(self) -> Iterator[sqlite3.Connection]:
        # A first SELECT pins a WAL snapshot. Never observe an intermediate rebuild,
        # even if a second process changes models between the check and the query.
        signature = self.embeddings.signature()
        with self.database.connect() as conn:
            conn.execute("BEGIN")
            marker = "SELECT value FROM index_metadata WHERE key='embedding_signature'"
            row = conn.execute(marker).fetchone()
            if not row or row[0] != signature:
                conn.rollback()
                with self.entry_operations_locked():
                    self.ensure_embedding_compatibility()
                    conn.execute("BEGIN")
                    conn.execute(marker).fetchone()
            yield conn

    def index_entry(
        self,
        entry: EntryRecord,
        data: dict[str, Any],
        *,
        persist: bool = True,
        rebuilding: bool = False,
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
                        "tags_text": tags_text,
                        "stale": stale,
                    }
                )

        add("summary", "\n".join([entry.title, analysis.content_type, analysis.one_liner]))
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
                        atom.context,
                        atom.statement,
                        atom.quote,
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

        # Retain the previous work-level comparison inputs, isolated from search.
        target = "\n".join(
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
        cached = (
            {}
            if persist or rebuilding
            else self.database.cached_embeddings(entry.id, self.embeddings.signature())
        )
        texts = list(
            dict.fromkeys(chunk["text"] for chunk in chunks if chunk["text"] not in cached)
        )
        texts.extend([_relation_text(entry, analysis), target.strip() + "\n" + inspirations_text])
        vectors = self.embeddings.embed(texts, persistent=True)
        cached.update(zip(texts[:-2], vectors[:-2], strict=True))
        for chunk in chunks:
            chunk["embedding"] = cached[chunk["text"]]
        chunks[0]["relation_source"], chunks[0]["relation_target"] = vectors[-2:]
        if persist:
            self.database.replace_chunks(entry.id, chunks)
        return chunks

    def relation_index(self) -> RelationIndex:
        return RelationIndex(self.database.relation_vectors())

    def build_relations(
        self,
        entry: EntryRecord,
        data: dict[str, Any],
        *,
        persist: bool = True,
        index: RelationIndex | None = None,
        source_vector: list[float] | np.ndarray | None = None,
    ) -> list[dict[str, Any]]:
        analysis = AnalysisResult.model_validate(data["analysis"])
        if index is None:
            index = self.relation_index()
        if source_vector is None:
            source_vector = self.embeddings.embed(
                [_relation_text(entry, analysis)], persistent=True
            )[0]
        candidates: list[tuple[float, dict[str, Any]]] = []
        for score, target in index.candidates(
            entry.id, np.asarray(source_vector, dtype=np.float32)
        ):
            relation_type = "semantic" if score >= 0.82 else "maintenance_suggestion"
            candidates.append(
                (
                    score,
                    {
                        "target_entry_id": target["entry_id"],
                        "target_title": target["title"],
                        "target_source_path": target["source_path"],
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
        with self.read_snapshot() as conn:
            query = self.embeddings.embed([text[:12_000]])[0]
            batches = self.database.vector_batches(conn, claims_only=True)
            candidates = [
                (score, row) for row, score in _batch_scores(batches, query) if score >= 0.45
            ]
            best = sorted(candidates, key=lambda item: item[0], reverse=True)[:limit]
            entries = self.database.search_entries(conn, {row["entry_id"] for _, row in best})
            chunks = self.database.search_chunks(conn, [row["id"] for _, row in best])
        results = []
        for score, candidate in best:
            row = chunks[candidate["id"]]
            entry, entry_data = entries[row["entry_id"]]
            analysis_data = entry_data.get("analysis", {})
            claim = _atom(entry.id, row["id"], analysis_data) or next(
                (
                    item
                    for item in analysis_data.get("claims", [])
                    if item.get("text") == row["text"]
                ),
                {},
            )
            location = _claim_location(entry_data, claim)
            results.append(
                {
                    "entry_id": entry.id,
                    "entry_title": entry.title,
                    "source_path": entry.source_path,
                    "original_url": entry.original_url,
                    "claim_id": claim.get("id"),
                    "claim_text": claim.get("statement") or claim.get("text") or row["text"],
                    "source_quote": location.get("quote"),
                    "source_context": location.get("source_context"),
                    "similarity": round(score, 4),
                }
            )
        return results


def _claim_location(data: dict[str, Any], claim: dict[str, Any]) -> dict[str, Any]:
    if "source_quote" in claim and "quote" not in claim:
        claim = {"quote": claim["source_quote"], "timestamp_ms": claim.get("start_ms")}
    return locate_quote(data, claim) or {}


def _atom(entry_id: str, chunk_id: str, analysis: dict[str, Any]) -> dict[str, Any]:
    return next(
        (
            item
            for item in analysis.get("knowledge_atoms", [])
            if f"{entry_id}:atom:{item.get('id')}" == chunk_id
        ),
        {},
    )


# Display and provenance are separate. A matching analysis atom may have a
# supporting quote, but its statement remains a model interpretation.
_FIELDS = {
    "transcript": ("original", "transcript_corrected", "audio", "逐字稿片段与问题匹配"),
    "post_text": ("original", "metadata.post_text", "post_text", "作品正文与问题匹配"),
    "image_ocr": ("original", "ocr", "image_ocr", "图片文字与问题匹配"),
    "ocr": ("original", "ocr", "ocr", "视频画面文字与问题匹配"),
    "knowledge_atom": ("analysis", "analysis.knowledge_atoms", None, "知识原子与问题匹配"),
    "takeaway": ("analysis", "analysis.takeaways", None, "核心收获与问题匹配"),
    "action": ("analysis", "analysis.actions", None, "行动建议与问题匹配"),
    "summary": ("analysis", "analysis.one_liner", None, "作品摘要与问题匹配"),
    "inspiration": ("inspiration", "inspirations", None, "用户灵感与问题匹配"),
}


def _evidence(
    row: sqlite3.Row,
    entry: EntryRecord,
    saved: dict[str, Any],
    query: str,
    method: str,
    score: float,
) -> Evidence:
    kind = row["kind"]
    category, field, provenance, reason = _FIELDS.get(kind, ("analysis", kind, None, None))
    text, timestamp, image = row["text"], row["timestamp_ms"], row["image_index"]
    transcript = saved.get("transcript_corrected") or saved.get("transcript_raw", [])
    quote = text if category == "original" else None
    locator = None
    location = None
    context = None
    transcript_range = None
    if kind == "transcript":
        transcript_range = next(
            (
                (start, end)
                for start, end, chunk in _transcript_chunks(
                    (s["start_ms"], s["end_ms"], s["text"])
                    for s in saved.get("transcript_corrected", [])
                )
                if start == timestamp and chunk.strip() == text
            ),
            None,
        )
        if transcript_range:
            start, end = transcript_range
            # Keep the full reader context. Narrow a literal hit only to an
            # existing unique segment, never interpolate a word-level timestamp.
            exact = [
                segment
                for segment in transcript
                if start <= segment["start_ms"]
                and segment["end_ms"] <= end
                and query.casefold() in segment["text"].casefold()
            ]
            if len(exact) == 1:
                segment = exact[0]
                start, end = segment["start_ms"], segment["end_ms"]
                timestamp, quote = start, segment["text"]
            locator = {"field": field, "start_ms": start, "end_ms": end}
            if len(exact) == 1:
                locator["segment_id"] = exact[0]["id"]
            location = locate_quote(saved, {"quote": quote, "timestamp_ms": start})
            if location:
                context = location.get("source_context")
    elif kind in {"ocr", "image_ocr"}:
        locator = next(
            (
                {"field": field, "index": i}
                for i, item in enumerate(saved.get("ocr", []))
                if item.get("timestamp_ms") == timestamp
                and item.get("image_index") == image
                and item.get("text", "").strip() == text
            ),
            None,
        )
    elif kind == "post_text":
        locator = {"field": field}
    elif kind == "knowledge_atom":
        atom = _atom(entry.id, row["id"], saved.get("analysis", {}))
        provenance = atom.get("provenance")
        if atom:
            locator = {"field": field, "id": atom["id"]}
            # Old index rows may include an unverified model quote. Construct
            # the snippet from the analysis and a fresh excerpt of the material.
            location = _claim_location(saved, atom)
            quote = location.get("quote")
            context = location.get("source_context")
            if location.get("match_kind") == "transcript":
                transcript_range = (location["timestamp_start_ms"], location["timestamp_end_ms"])
            text = "\n".join(filter(None, (atom.get("context"), atom.get("statement"))))
            if quote and not context:
                text += "\n原文：" + quote
    elif kind == "summary":
        content_type = str(saved.get("analysis", {}).get("content_type", ""))
        if method == "tags":
            category, field, reason = "metadata", "tags", "作品标签与问题匹配"
            text = " ".join(entry.tags)
        elif _matches_summary_field(entry.title, query, method):
            category, field, reason = "metadata", "title", "作品标题与问题匹配"
            text = entry.title
        elif _matches_summary_field(content_type, query, method):
            category, field, reason = "metadata", "analysis.content_type", "作品类型与问题匹配"
            text = content_type

    if context:
        lines = []
        if before := context.get("before"):
            lines.append("前文 · " + ("…" if before.get("truncated") else "") + before["text"])
        lines.append("原文：" + quote)
        if after := context.get("after"):
            lines.append("后文 · " + after["text"] + ("…" if after.get("truncated") else ""))
        if category == "analysis":
            lines.append("AI 归纳（需结合上下文核对） · " + text)
        text = "\n".join(lines)
    if location and location["match_kind"] == "transcript":
        timestamp = location["timestamp_ms"]
        timing = TimestampQuality.model_validate(location).model_dump()
    else:
        timing = audio_timing(
            transcript if provenance in {"audio", "audio+ocr"} else [], timestamp, quote
        )
    label = coarse_label(timing)
    return Evidence(
        entry_id=entry.id,
        title=entry.title,
        snippet=(label + "\n" if label else "") + text,
        **timing,
        timestamp_ms=timestamp,
        image_index=image,
        match_kind=kind,
        transcript_range_ms=transcript_range,
        original_url=entry.original_url,
        inspirations=entry.inspirations,
        relation_reason=reason,
        status=entry.status,
        confidence=max(0.0, min(1.0, score)),
        score=score,
        source_type=category,
        match_field=field,
        match_method=method,
        provenance=provenance,
        source_quote=quote,
        source_locator=locator,
        source_context=context,
    )


class _Match(NamedTuple):
    score: float
    chunk_id: str
    entry_id: str
    method: str


class KnowledgeSearch:
    def __init__(
        self,
        database: Database,
        embeddings: EmbeddingService,
        *,
        indexer: KnowledgeIndexer | None = None,
    ) -> None:
        self.database = database
        self.embeddings = embeddings
        self.indexer = indexer

    def search(
        self,
        query: str,
        *,
        include_stale: bool = False,
        limit: int = 10,
        entry_ids: Collection[str] | None = None,
        scope_cosine_floor: bool = True,
        topic_id: str | None = None,
    ) -> list[Evidence]:
        cleaned = query.strip()
        if not cleaned or limit <= 0 or (entry_ids is not None and not entry_ids):
            return []
        allowed_ids = None if entry_ids is None else tuple(dict.fromkeys(entry_ids))
        vector = self.embeddings.embed([cleaned])[0]
        snapshot = self.indexer.read_snapshot() if self.indexer else self.database.connect()
        with snapshot as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            if topic_id is not None:
                enabled = self.database.enabled_topic_entry_ids(topic_id, conn=conn)
                allowed_ids = tuple(k for k in enabled if allowed_ids is None or k in allowed_ids)
                if not allowed_ids:
                    return []
            phrases = tuple(_phrases(cleaned))
            identifiers = _query_identifiers(cleaned)
            fts_query = _fts_query(lexical_tokens(cleaned))
            substring = cleaned
            if identifiers:
                relaxed = _fts_query(sorted(identifiers), relaxed=True)
                # A lone word may occur only inside a longer name (MaxKBPro).
                # For mixed queries the full-word subject is always required.
                substring = "" if _CJK_PHRASE.search(cleaned) else next(iter(identifiers))
            else:
                relaxed = _fts_query(dict.fromkeys(
                    part[i:i + 2] for part in phrases for i in range(len(part) - 1)
                ), relaxed=True)
            lexical_rows = self.database.fts_search(
                fts_query,
                relaxed_query=relaxed if relaxed != fts_query else None,
                raw_query=substring,
                include_stale=include_stale,
                limit=max(limit * 5, 50),
                entry_ids=allowed_ids,
                conn=conn,
            )
            lexical = {}
            # With no textual occurrence at all a lone English word can be a
            # translation. A partial name cannot establish a semantic match.
            named_entries = None
            if identifiers and (lexical_rows or not substring):
                lexical_rows = [r for r in lexical_rows if r["match_kind"] != "exact_substring"]
                named_entries = {row["entry_id"] for row in lexical_rows}
            for match in lexical_rows:
                if match["match_kind"] == "fts_relaxed":
                    support = _phrase_support(match["text"], phrases, identifiers)
                    if not support:
                        continue
                    match["match_quality"] *= support
                lexical[match["id"]] = (len(lexical), match)
            # Character hashes improve ordering, but collisions are not evidence.
            # A real fallback vector has the configured hash width.
            hashed = (
                self.embeddings.provider_name == "char-ngram-fallback"
                and len(vector) == self.embeddings.settings.fallback_dimensions
            )
            batches = self.database.vector_batches(
                conn,
                include_stale=include_stale,
                entry_ids=allowed_ids,
                chunk_ids=lexical.keys() if hashed else None,
            )
            candidates: list[_Match] = []
            for row, similarity in _batch_scores(batches, vector):
                kind = row["kind"]
                hit = lexical.get(row["id"])
                weak = hit is None and (
                    (named_entries is not None and row["entry_id"] not in named_entries)
                    or not self._eligible(similarity, kind, allowed_ids is not None)
                )
                if weak and (allowed_ids is None or scope_cosine_floor or similarity <= 0):
                    continue
                # Type priority can order eligible hits, never admit an unrelated passage.
                bonus = {
                    "knowledge_atom": 0.10,
                    "inspiration": 0.08,
                    "summary": 0.04,
                    "takeaway": 0.03,
                    "transcript": 0.09,
                    "ocr": 0.09,
                    "image_ocr": 0.09,
                    "post_text": 0.09,
                }.get(kind, 0.01)
                score = 0.39 * similarity + bonus
                method = "semantic_weak" if weak else "semantic"
                if hit:
                    rank, match = hit
                    score += 0.49 * match["match_quality"] + 1.0 / (60 + rank)
                    method = match["match_kind"]
                if score > 0.05:
                    candidates.append(_Match(score, row["id"], row["entry_id"], method))

            # Web keeps weak matches for browsing. They must not displace a
            # direct match (particularly a user's own note) for the same work.
            strong = {item.entry_id for item in candidates if item.method != "semantic_weak"}
            per_entry: dict[str, int] = defaultdict(int)
            selected = []
            for item in sorted(candidates, key=lambda c: (c.method == "semantic_weak", -c.score)):
                if item.method == "semantic_weak" and item.entry_id in strong:
                    continue
                if per_entry[item.entry_id] < 3:
                    per_entry[item.entry_id] += 1
                    selected.append(item)
                    if len(selected) == limit:
                        break
            entries = self.database.search_entries(conn, per_entry.keys())
            chunks = self.database.search_chunks(conn, [item.chunk_id for item in selected])
        return [
            _evidence(chunks[chunk_id], *entries[entry_id], cleaned, method, score)
            for score, chunk_id, entry_id, method in selected
        ]

    def _eligible(self, score: float, kind: str, scoped: bool) -> bool:
        if self.embeddings.provider_name == "sentence-transformers:BAAI/bge-small-zh-v1.5":
            # Text on unrelated screens (menus, fees, forms) can score above
            # the prose threshold. Literal hits bypass this semantic-only test.
            return score >= (0.60 if kind in {"ocr", "image_ocr"} else 0.55)
        if not scoped:
            return score >= 0.32
        return score >= (
            0.42 if kind in {"knowledge_atom", "inspiration", "summary", "takeaway"} else 0.52
        )


_CJK_PHRASE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]{2,}")
_QUESTION = re.compile(r"请问|为什么|如何|怎么样?|怎样|什么是|是?什么|是?多少")


def _query_identifiers(value: str) -> set[str]:
    names = identifier_tokens(value)
    if _CJK_PHRASE.search(value) or unicodedata.normalize("NFKC", value).casefold() in names:
        return names
    return set()


def _phrases(value: str) -> Iterator[str]:
    # Keep question words in strict searches, but never count them as
    # corroboration for a partial hit, even in the middle or at the end.
    for part in _CJK_PHRASE.findall(unicodedata.normalize("NFKC", value)):
        for phrase in _QUESTION.split(part):
            if len(phrase) >= 2:
                yield phrase


def _phrase_support(text: str, phrases: tuple[str, ...], identifiers: set[str]) -> float:
    """Require a subject or independent word pairs, not an incidental suffix."""
    if identifiers:
        if identifier_tokens(text).isdisjoint(identifiers):
            return 0.0
        # A name is more specific than a generic verb such as 部署. Prefer
        # passages that also discuss the requested action.
        return 1.0 if any(part in text for part in phrases) else 0.85
    if not phrases:
        return 0.0
    text = unicodedata.normalize("NFKC", text)
    length = sum(map(len, phrases))
    # A leading topic (知识库怎么…) may stand alone. Longer questions
    # require more than a two-character prefix.
    leading = phrases[0]
    if (len(leading) >= 3 or length == 2) and leading in text:
        return 1.0
    subject = leading.partition("的")[0]
    width = 3 if length > 6 or 3 <= len(subject) < len(leading) else 2
    support = 0.0
    if len(leading) > width and leading[:width] in text:
        support = 0.95 if width == 3 else 0.8

    # Two disjoint pairs allow insertions such as 手机技巧 -> 手机拍照技巧.
    # 手续 + 续费 count only once, even when 手续费 is a separate word.
    pairs = set()
    for phrase in phrases:
        start = 0
        for i in range(len(phrase) - 1):
            pair = phrase[i:i + 2]
            if i >= start and pair not in pairs and pair in text:
                pairs.add(pair)
                start = i + 2
    if len(pairs) >= 2:
        support = max(support, min(1.0, 2 * len(pairs) / length))
    return support


def _fts_query(terms: Iterable[str], *, relaxed: bool = False) -> str:
    # Do not let one broad token (e.g. AI) exhaust the strict candidate
    # window before we retrieve partial matches for the rest of the query.
    operator = " OR " if relaxed else " AND "
    return operator.join(f'"{term}"' for term in terms)


def _matches_summary_field(value: str, query: str, method: str) -> bool:
    if method == "fts_relaxed":
        return bool(_phrase_support(value, tuple(_phrases(query)), _query_identifiers(query)))
    if method == "fts_strict":
        return set(lexical_tokens(value)).issuperset(lexical_tokens(query))
    return query.casefold() in value.casefold()
