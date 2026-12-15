"""Compare enabled topic sources against a saved note, without generating any prose."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .evidence import locate_quote
from .models import EntryRecord, SourceRevision, TopicArtifact
from .time_utils import parse_datetime, utc_now

SourceRows = dict[str, tuple[EntryRecord, dict[str, Any]]]


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode()).hexdigest()


def _transcript(data):
    return data.get("transcript_corrected") or data.get("transcript_raw") or []


def _atoms(data):
    analysis = data.get("analysis") or {}
    return analysis.get("knowledge_atoms") or [
        {**claim, "quote": claim.get("source_quote"), "statement": claim.get("text"),
         "timestamp_ms": claim.get("start_ms"), "provenance": "audio"}
        for claim in analysis.get("claims") or []
    ]


def fingerprint(entry: EntryRecord, data: dict) -> SourceRevision:
    """Keep housekeeping, user annotations and source order out of both fingerprints."""
    material = [
        (data.get("metadata") or {}).get("post_text") or "",
        [[s.get(k) for k in ("start_ms", "end_ms", "timestamp_precision", "text")]
         for s in _transcript(data)],
        [[s.get(k) for k in ("timestamp_ms", "image_index", "text")]
         for s in data.get("ocr") or []],
    ]
    analysis = data.get("analysis") or {}
    # Vault rebuilds fill in omitted defaults and may also copy the summary into
    # takeaways. Neither is a new interpretation of the underlying material.
    summary = analysis.get("one_liner") or analysis.get("summary") or ""
    points = analysis.get("takeaways") or analysis.get("core_points") or []
    atoms = [
        _digest([
            a.get("statement"), a.get("atom_type", "fact"), a.get("provenance", "audio"),
            a.get("quote"), a.get("context", ""), a.get("timestamp_ms"), a.get("image_index"),
            a.get("valid_until"), a.get("review_after"), a.get("stale", False),
        ])
        for a in _atoms(data)
    ]
    interpretation = [
        summary, [point for point in points if point and point != summary],
        sorted(atoms), analysis.get("open_questions") or [],
    ]
    return SourceRevision(
        entry_id=entry.id, updated_at=entry.updated_at,
        material_hash=_digest(material), analysis_hash=_digest(interpretation),
        actions_hash=_digest(analysis.get("actions") or []),
    )


def revision_id(revisions: list[SourceRevision], rows: SourceRows) -> str:
    # A link becoming visible changes the scope, not either article's own analysis.
    sources = sorted((r.entry_id, r.material_hash, r.analysis_hash) for r in revisions)
    links = [
        _digest([entry_id, c.get("claim_id"), c.get("conflicts_with_entry_id"),
                 c.get("conflicts_with_claim_id"), c.get("reason")])
        for entry_id, (_, data) in rows.items()
        for c in (data.get("analysis") or {}).get("contradictions") or []
        if c.get("conflicts_with_entry_id") in rows and c.get("status", "open") == "open"
    ]
    # Keep existing versions stable for works without action recommendations.
    empty = _digest([])
    actions = sorted(
        (r.entry_id, r.actions_hash)
        for r in revisions if r.actions_hash and r.actions_hash != empty
    )
    return _digest([sources, sorted(links), actions] if actions else [sources, sorted(links)])


def _compact(text):
    return "".join((text or "").split())


def _quote_key(point: dict) -> tuple[str, str]:
    # Keep the old literal fingerprint. The same excerpt can have a different
    # meaning when a condition or a negation sits just outside it.
    quote = _compact(point["quote"])
    context = point.get("source_context") or {}
    around = [_compact(context.get(side, {}).get("text")) for side in ("before", "after")]
    return _digest(quote), _digest([quote, *around])


def quote_fingerprints(data: dict) -> tuple[list[str], list[str]]:
    keys = {_quote_key(point) for atom in _atoms(data) if (point := locate_quote(data, atom))}
    return sorted({key[0] for key in keys}), sorted({key[1] for key in keys})


def _review_reason(atom, now):
    if atom.get("stale"):
        return "已标记过时"
    for key, label in (("valid_until", "已过有效期"), ("review_after", "已到复核时间")):
        if (due := parse_datetime(atom.get(key))) and due <= now:
            return label
    return None


def _source(entry):
    return {"entry_id": entry.id, "title": entry.title, "original_url": entry.original_url}


def _conflicts(rows, verified):
    seen = set()
    for entry_id, (_, data) in rows.items():
        for record in (data.get("analysis") or {}).get("contradictions") or []:
            target = record.get("conflicts_with_entry_id")
            if target == entry_id or record.get("status", "open") != "open":
                continue
            left = (entry_id, record.get("claim_id"))
            right = (target, record.get("conflicts_with_claim_id"))
            pair = frozenset((left, right))
            if pair in seen or left not in verified or right not in verified:
                continue
            if _quote_key(verified[left]) == _quote_key(verified[right]):
                continue
            seen.add(pair)
            yield {"left": verified[left], "right": verified[right], "reason": record["reason"]}


def compare_sources(
    rows: SourceRows, revisions: list[SourceRevision], note: TopicArtifact | None,
) -> dict:
    result = {
        "baseline_id": note.id if note else None,
        "review_questions": note.open_questions if note else [],
        "status": "no_baseline", "added": [], "modified": [], "reanalyzed": [],
        "excluded_count": 0, "new_evidence": [], "repeated": [], "conflicts": [],
        "needs_review": [], "questions": [],
    }
    if not note:
        return result
    old = {r.entry_id: r for r in note.source_revisions if r.enabled}
    if not old or any(not r.material_hash or not r.analysis_hash for r in old.values()):
        result["status"] = "legacy"
        return result
    result["status"] = "compared"
    result["excluded_count"] = len(old.keys() - rows.keys())
    changed = set()
    for item in revisions:
        previous = old.get(item.entry_id)
        source = _source(rows[item.entry_id][0])
        if not previous or previous.material_hash != item.material_hash:
            result["modified" if previous else "added"].append(source)
            changed.add(item.entry_id)
        elif previous.analysis_hash != item.analysis_hash or (
            previous.actions_hash is not None and previous.actions_hash != item.actions_hash
        ):
            result["reanalyzed"].append(source)

    now = utc_now()
    verified = {}
    quotes = {}
    statements = {}
    pending = []
    for item in revisions:
        entry_id = item.entry_id
        entry, data = rows[entry_id]
        source = _source(entry)
        for question in (data.get("analysis") or {}).get("open_questions") or []:
            result["questions"].append({**source, "question": question})
        previous = old.get(entry_id)
        known = set(previous.quote_hashes or []) if previous else set()
        contexts = set(previous.quote_context_hashes or []) if previous else set()
        located = False
        for atom in _atoms(data):
            if not (location := locate_quote(data, atom)):
                continue
            located = True
            point = {**source, **location, "statement": atom.get("statement") or ""}
            if reason := _review_reason(atom, now):
                result["needs_review"].append({**point, "reason": reason})
                continue
            if atom.get("id"):
                verified[entry_id, atom["id"]] = point
            key = _quote_key(point)
            statement = _compact(point["statement"])
            if entry_id in changed and key[0] not in known:
                pending.append((key, statement, point))
            else:
                if entry_id in changed and key[1] not in contexts:
                    reason = ("旧复盘未记录前后文，原文已更新"
                              if previous.quote_context_hashes is None
                              else "引句相同，前后文已变化")
                    result["needs_review"].append({**point, "reason": reason})
                quotes.setdefault(key, point)
                if statement:
                    statements.setdefault(statement, point)
        if not located and entry_id in changed:
            result["needs_review"].append({**source, "reason": "没有可定位的原文引句"})
    # Index retained evidence first, independent of the user's ordering of sources.
    for key, statement, point in pending:
        # Equal summaries can conceal a different amount, date or condition.
        if key not in quotes:
            result["new_evidence"].append(point)
        match = quotes.get(key) or statements.get(statement)
        if match and (key in quotes or _compact(match["quote"]) != _compact(point["quote"])):
            result["repeated"].append({
                "basis": "quote" if key in quotes else "statement",
                "evidence": point, "matches": match,
            })
        quotes.setdefault(key, point)
        if statement:
            statements.setdefault(statement, point)
    result["conflicts"] = list(_conflicts(rows, verified))
    return result
