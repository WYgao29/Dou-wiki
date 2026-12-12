"""Compare enabled topic sources against a saved note, without generating any prose."""

from __future__ import annotations

import hashlib
import json
from typing import Any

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
    return _digest([sources, sorted(links)])


def _compact(text):
    return "".join((text or "").split())


def _excerpt(text: str, needle: str) -> str | None:
    """Match across whitespace but return the spelling and spacing of the source."""
    start = _compact(text).find(needle)
    if start < 0:
        return None
    offsets = [i for i, char in enumerate(text) if not char.isspace()]
    return text[offsets[start]:offsets[start + len(needle) - 1] + 1]


def _locate(data: dict, atom: dict) -> dict | None:
    """Require literal text at the claimed location. Never quote the AI paraphrase."""
    origin = atom.get("provenance", "audio")
    quote = (atom.get("quote") or "").strip()
    needle = _compact(quote)
    if not needle or atom.get("atom_type") == "inference" or origin == "ai_inference":
        return None
    time = atom.get("timestamp_ms")
    if "audio" in origin and time is not None:
        rows = _transcript(data)
        for index, row in enumerate(rows):
            start = row["start_ms"]
            if not start - 1000 <= time <= row["end_ms"] + 1000:
                continue
            text = _compact(row["text"])
            length = len(text)
            last = index
            coarse = row.get("timestamp_precision") == "window"
            while last + 1 < len(rows) and needle not in text and len(text) < length + len(needle):
                last += 1
                text += _compact(rows[last]["text"])
                coarse |= rows[last].get("timestamp_precision") == "window"
            if 0 <= text.find(needle) < length:
                original = "".join(r["text"] for r in rows[index:last + 1])
                return {
                    "quote": _excerpt(original, needle),
                    "match_kind": "transcript", "timestamp_ms": start,
                    "timestamp_start_ms": start, "timestamp_end_ms": rows[last]["end_ms"],
                    "timestamp_precision": "window" if coarse else row.get("timestamp_precision"),
                }
    if "ocr" in origin:
        for row in data.get("ocr") or []:
            if not (quote := _excerpt(row["text"], needle)):
                continue
            image = row.get("image_index")
            if "image_ocr" in origin and image and image == atom.get("image_index"):
                return {"quote": quote, "match_kind": "ocr", "image_index": image}
            observed = row.get("timestamp_ms")
            if (origin in {"ocr", "audio+ocr"} and time is not None
                    and observed is not None and abs(time - observed) <= 1500):
                return {"quote": quote, "match_kind": "ocr", "timestamp_ms": observed}
    if "post_text" in origin:
        post = (data.get("metadata") or {}).get("post_text") or ""
        if quote := _excerpt(post, needle):
            return {"quote": quote, "match_kind": "post_text"}
    return None


def quote_hashes(data: dict) -> list[str]:
    return sorted({_digest(_compact(a["quote"])) for a in _atoms(data) if _locate(data, a)})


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
            if _compact(verified[left]["quote"]) == _compact(verified[right]["quote"]):
                continue
            seen.add(pair)
            yield {"left": verified[left], "right": verified[right], "reason": record["reason"]}


def compare_sources(
    rows: SourceRows, revisions: list[SourceRevision], note: TopicArtifact | None,
) -> dict:
    result = {
        "baseline_id": note.id if note else None,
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
        elif previous.analysis_hash != item.analysis_hash:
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
        located = False
        for atom in _atoms(data):
            if not (location := _locate(data, atom)):
                continue
            located = True
            point = {**source, **location, "statement": atom.get("statement") or ""}
            if reason := _review_reason(atom, now):
                result["needs_review"].append({**point, "reason": reason})
                continue
            if atom.get("id"):
                verified[entry_id, atom["id"]] = point
            key = _digest(_compact(point["quote"]))
            statement = _compact(point["statement"])
            if entry_id in changed and key not in known:
                pending.append((key, statement, point))
            else:
                quotes.setdefault(key, point)
                if statement:
                    statements.setdefault(statement, point)
        if not located and entry_id in changed:
            result["needs_review"].append({**source, "reason": "没有可定位的原文引句"})
    # Index retained evidence first, independent of the user's ordering of sources.
    for key, statement, point in pending:
        match = quotes.get(key) or statements.get(statement)
        if match:
            result["repeated"].append({
                "basis": "quote" if key in quotes else "statement",
                "evidence": point, "matches": match,
            })
        else:
            result["new_evidence"].append(point)
        quotes.setdefault(key, point)
        if statement:
            statements.setdefault(statement, point)
    result["conflicts"] = list(_conflicts(rows, verified))
    return result
