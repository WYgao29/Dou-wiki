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


def transcript_matches(
    texts: list[str], quote: str, *, literal: bool = False,
) -> Iterator[tuple[int, int, str]]:
    """Return first and last segment indices and the exact passage, even across segments."""
    ends = list(accumulate(map(len, texts)))
    text = "".join(texts)
    for left, right in quote_spans(text, quote, literal=literal):
        yield bisect_right(ends, left), bisect_right(ends, right - 1), text[left:right]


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
    for first, last, excerpt in transcript_matches(texts, quote, literal=True):
        first += begin
        last += begin
        if first not in candidates:
            continue
        start = rows[first]["start_ms"]
        precision = rows[first].get("timestamp_precision")
        if any(r.get("timestamp_precision") == "window" for r in rows[first:last + 1]):
            precision = "window"
        return {
            "quote": excerpt, "match_kind": "transcript", "timestamp_ms": start,
            "timestamp_start_ms": start, "timestamp_end_ms": rows[last]["end_ms"],
            "timestamp_precision": precision,
        }
    return None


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
