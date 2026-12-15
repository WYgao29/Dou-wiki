"""Validate evidence and extract quotations from their original locations."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterator
from itertools import accumulate

# Keep signs, decimal separators, fractions and unit symbols attached to their
# number. Ordinary punctuation may be ignored when validating model output.
_NUMBER = (
    r"(?:[+＋±−－-]\s*)?"
    r"(?:[.．]\d+|\d+(?:[.．,，:/：／]\d+)*)"
    r"(?:\s*[%％‰℃℉°])?"
)
_WORDS = re.compile(rf"({_NUMBER})|[^\W_]")
_LITERAL = re.compile(rf"({_NUMBER})|\S")
_SENTENCE_END = re.compile(r"""(?:[。！？!?；;]|\.(?!\d))["'”’」』]*""")
_ENDS_SENTENCE = re.compile(_SENTENCE_END.pattern + r"\s*$")
_CONTEXT_LIMIT = 160
_MAX_GAP_MS = 1500


def quote_spans(source: str, quote: str, *, literal: bool = False) -> Iterator[tuple[int, int]]:
    """Match complete numbers and Unicode characters, yielding original offsets."""
    pattern = _LITERAL if literal else _WORDS

    def token(match: re.Match) -> str:
        value = match[0]
        if match[1] is not None:
            # Delimit each number, so two separate values cannot merge into one.
            return "\0" + "".join(value.split()) + "\0"
        return value if literal else value.casefold()

    needle = "".join(token(m) for m in pattern.finditer(quote))
    if not needle:
        return
    parts = []
    spans = []
    for match in pattern.finditer(source):
        part = token(match)
        parts.append(part)
        spans.extend([match.span()] * len(part))
    text = "".join(parts)
    position = text.find(needle)
    while position >= 0:
        end = position + len(needle)
        # Some characters expand when case-folded, e.g. ß to ss.
        if (position == 0 or spans[position - 1] != spans[position]) and (
            end == len(text) or spans[end - 1] != spans[end]
        ):
            yield spans[position][0], spans[end - 1][1]
        position = text.find(needle, position + 1)


def _transcript_spans(
    texts: list[str], quote: str, *, literal: bool,
) -> Iterator[tuple[int, int, int, int, str]]:
    """Return the segment indices and offsets of the matched passage."""
    offsets = list(accumulate(map(len, texts), initial=0))
    text = "".join(texts)
    for left, right in quote_spans(text, quote, literal=literal):
        first = bisect_right(offsets, left) - 1
        last = bisect_right(offsets, right - 1) - 1
        yield first, last, left - offsets[first], right - offsets[last], text[left:right]


def transcript_matches(
    texts: list[str], quote: str, *, literal: bool = False,
) -> Iterator[tuple[int, int, str]]:
    """Return first and last segment indices and the exact passage, even across segments."""
    for first, last, _, _, excerpt in _transcript_spans(texts, quote, literal=literal):
        yield first, last, excerpt


def _context(rows: list[dict], first: int, last: int, left: int, right: int) -> dict:
    """Read the unfinished sentence on either side without extending the citation."""
    result = {}
    for side, index, step in (("before", first, -1), ("after", last, 1)):
        before = step < 0
        row = rows[index]
        local = row["text"][:left] if before else row["text"][right:]
        if not before and _ENDS_SENTENCE.search(row["text"][:right]):
            continue
        # Only a contiguous neighbour may complete a cut sentence. Long pauses
        # may indicate a different scene or speaker.
        other = index + step
        a, b = sorted((index, other))
        adjacent = ""
        if (0 <= other < len(rows) and not _SENTENCE_END.search(local)
                and 0 <= rows[b]["start_ms"] - rows[a]["end_ms"] <= _MAX_GAP_MS):
            adjacent = rows[other]["text"]
        if before:
            adjacent = _SENTENCE_END.split(adjacent)[-1]
            text = adjacent + _SENTENCE_END.split(local)[-1]
        else:
            text = local + adjacent
            if boundary := _SENTENCE_END.search(text):
                text = text[:boundary.end()]
        text = text.strip()
        if not text or not any(ch.isalnum() for ch in text):
            continue
        start = end = index
        if adjacent.strip():
            start, end = (a, b) if local.strip() else (other, other)
        precisions = {r.get("timestamp_precision") for r in rows[start:end + 1]}
        result[side] = {
            "text": text[-_CONTEXT_LIMIT:] if before else text[:_CONTEXT_LIMIT],
            "start_ms": rows[start]["start_ms"], "end_ms": rows[end]["end_ms"],
            "timestamp_precision": "window" if "window" in precisions else (
                "aligned" if precisions == {"aligned"} else "unknown"
            ),
        }
        if len(text) > _CONTEXT_LIMIT:
            result[side]["truncated"] = True
    return result


def transcript_match_rank(row: dict, time: int) -> tuple[int, int]:
    """Prefer the segment containing the cited time, then the nearest start."""
    start = row["start_ms"]
    distance = max(start - time, time - row["end_ms"] + 1, 0)
    return distance, abs(time - start)


def transcript_timing(selected: list[dict]) -> dict:
    """Describe only the segments that contributed to this occurrence."""
    coarse = [row for row in selected if row.get("timestamp_precision") == "window"]
    if coarse:
        return {
            "timestamp_precision": "window",
            "timestamp_start_ms": min(row["start_ms"] for row in selected),
            "timestamp_end_ms": max(row["end_ms"] for row in selected),
            "alignment_reason": ",".join(
                sorted({row.get("alignment_reason") or "alignment_failed" for row in coarse})
            ),
        }
    aligned = selected and all(row.get("timestamp_precision") == "aligned" for row in selected)
    return {"timestamp_precision": "aligned" if aligned else "unknown"}


def _audio_location(rows: list[dict], time: int, quote: str) -> dict | None:
    # Limit the literal search to possible starting segments plus enough text to
    # complete a cross-segment quote. Include adjacent text for numeric boundaries.
    candidates = [
        i for i, row in enumerate(rows)
        if row["start_ms"] - 1000 <= time <= row["end_ms"] + 1000
    ]
    if not candidates:
        return None
    # The separator of e.g. 1/2 may itself occupy a separate segment.
    begin = candidates[0]
    preceding = 2
    while begin > 0 and preceding > 0:
        begin -= 1
        preceding -= len("".join(rows[begin]["text"].split()))
    stop = candidates[-1] + 1
    remaining = len(quote) + 2
    while stop < len(rows) and remaining > 0:
        remaining -= len("".join(rows[stop]["text"].split()))
        stop += 1
    texts = [row["text"] for row in rows[begin:stop]]
    # The one-second tolerance can include a repeated phrase in a neighbouring
    # segment with a different meaning. Prefer the segment at the cited time.
    best = None
    for first, last, left, right, excerpt in _transcript_spans(texts, quote, literal=True):
        first += begin
        last += begin
        if first not in candidates:
            continue
        rank = transcript_match_rank(rows[first], time)
        if best is None or rank < best[0]:
            best = rank, first, last, left, right, excerpt
        if rank == (0, 0):
            break
    if best is None:
        return None
    _, first, last, left, right, excerpt = best
    start = rows[first]["start_ms"]
    context = _context(rows, first, last, left, right)
    return {
        "quote": excerpt, "match_kind": "transcript", "timestamp_ms": start,
        "timestamp_start_ms": start, "timestamp_end_ms": rows[last]["end_ms"],
        **transcript_timing(rows[first:last + 1]),
        **({"source_context": context} if context else {}),
    }


def _excerpt(text: str, quote: str) -> str | None:
    span = next(quote_spans(text, quote, literal=True), None)
    return text[slice(*span)] if span else None


def locate_quote(data: dict, atom: dict) -> dict | None:
    """Publish only literal text at the claimed time, image or post, preserving its spacing."""
    origin = atom.get("provenance") or "audio"
    quote = (atom.get("quote") or "").strip()
    if not quote or atom.get("atom_type") == "inference" or origin == "ai_inference":
        return None
    time = atom.get("timestamp_ms")
    if "audio" in origin and time is not None:
        rows = data.get("transcript_corrected") or data.get("transcript_raw") or []
        if location := _audio_location(rows, time, quote):
            return location
    if "ocr" in origin:
        for row in data.get("ocr") or []:
            image = row.get("image_index")
            observed = row.get("timestamp_ms")
            if "image_ocr" in origin and image and image == atom.get("image_index"):
                locator = {"image_index": image}
            elif (origin in {"ocr", "audio+ocr"} and time is not None
                  and observed is not None and abs(time - observed) <= 1500):
                locator = {"timestamp_ms": observed}
            else:
                continue
            if excerpt := _excerpt(row["text"], quote):
                return {"quote": excerpt, "match_kind": "ocr", **locator}
    if "post_text" in origin:
        post = (data.get("metadata") or {}).get("post_text") or ""
        if excerpt := _excerpt(post, quote):
            return {"quote": excerpt, "match_kind": "post_text"}
    return None
