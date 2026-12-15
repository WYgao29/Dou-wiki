"""Server-owned precision annotations for audio evidence."""

from .evidence import locate_quote, transcript_match_rank, transcript_matches, transcript_timing
from .models import TimestampQuality


def audio_timing(transcript, timestamp_ms, quote=None) -> dict:
    rows = [row if isinstance(row, dict) else row.model_dump() for row in transcript]
    default = TimestampQuality().model_dump()
    if timestamp_ms is None and not quote:
        return default
    if not any(row.get("timestamp_precision") == "window" for row in rows):
        if rows and all(row.get("timestamp_precision") == "aligned" for row in rows):
            return {**default, "timestamp_precision": "aligned"}
        return default
    selected = []
    if quote:
        # A punctuation-insensitive match in a neighbouring segment must not
        # override the literal occurrence used for publishing the quotation.
        if timestamp_ms is not None:
            location = locate_quote(
                {"transcript_corrected": rows}, {"quote": quote, "timestamp_ms": timestamp_ms}
            )
            if location:
                if location["timestamp_precision"] == "window":
                    return TimestampQuality.model_validate(location).model_dump()
                return {**default, "timestamp_precision": location["timestamp_precision"]}
        texts = [row.get("text", "") for row in rows]
        best = None
        for first, last, _ in transcript_matches(texts, quote):
            if timestamp_ms is not None:
                if not (
                    rows[first]["start_ms"] - 1000 <= timestamp_ms <= rows[last]["end_ms"] + 1000
                ):
                    continue
                # Do not merge two different occurrences into one coarse
                # window just because both fall within the timing tolerance.
                rank = transcript_match_rank(rows[first], timestamp_ms)
                if best is not None and rank > best:
                    continue
                if best is None or rank < best:
                    best = rank
                    selected.clear()
            selected.extend(rows[first : last + 1])
    if not selected and timestamp_ms is not None:
        selected = [row for row in rows if row["start_ms"] <= timestamp_ms <= row["end_ms"]]
    return {**default, **transcript_timing(selected)}


def apply_timing(item, info):
    for name, value in info.items():
        setattr(item, name, value)


def coarse_label(item) -> str:
    getter = (
        item.get
        if isinstance(item, dict)
        else lambda name, default=None: getattr(item, name, default)
    )
    if getter("timestamp_precision") != "window":
        return ""
    start = getter("timestamp_start_ms")
    end = getter("timestamp_end_ms")
    if start is None:
        start = getter("start_ms", getter("timestamp_ms"))
    if end is None:
        end = getter("end_ms")

    def clock(value):
        seconds = int(value or 0) // 1000
        return f"{seconds // 60:02d}:{seconds % 60:02d}"

    return f"约 {clock(start)}–{clock(end)}（时间未经精确对齐）"
