"""Evidence quotes must consume complete original Unicode characters."""

import pytest

from douyin_wiki.errors import JobStateError
from douyin_wiki.evidence import locate_quote
from douyin_wiki.models import AnalysisResult, TranscriptSegment
from douyin_wiki.timing import audio_timing

KINDS = [
    "audio",
    "audio+ocr",
    "ocr",
    "image_ocr",
    "post_text",
    "post_text+image_ocr",
    "reminder",
]


def citation(kind, text, quote, *, actual_quote_later=False):
    image = kind in {"image_ocr", "post_text", "post_text+image_ocr"}
    metadata = {"source_kind": "image_note" if image else "video", "duration_seconds": 60}
    if image:
        metadata["image_paths"] = ["one.png", "two.png"]
        metadata["post_text"] = text if kind == "post_text" else "无关正文"
        transcript = []
        ocr = [{"image_index": 1, "text": text}]
        if actual_quote_later:
            ocr.append({"image_index": 2, "text": quote})
    else:
        transcript = [{"start_ms": 0, "end_ms": 1000, "text": text}]
        ocr = [{"timestamp_ms": 0, "text": text}]
        if actual_quote_later:
            transcript.append({"start_ms": 10000, "end_ms": 11000, "text": quote})
            ocr.append({"timestamp_ms": 10000, "text": quote})
    context = {"metadata": metadata, "transcript_corrected": transcript, "ocr": ocr}
    if kind == "reminder":
        analysis = AnalysisResult(
            title="引用",
            reminders=[
                {
                    "id": "r",
                    "title": "提醒",
                    "reason": "原话",
                    "source_quote": quote,
                    "confidence": 0.8,
                }
            ],
        )
    else:
        atom = {"id": "a", "statement": "原话", "provenance": kind, "quote": quote}
        if image:
            if kind != "post_text":
                atom["image_index"] = 1
        else:
            atom["timestamp_ms"] = 0
        analysis = AnalysisResult(title="引用", knowledge_atoms=[atom])
    return analysis, context


def chapter_citation(kind, text, quote, *, actual_quote_later=False):
    _, context = citation(kind, text, quote, actual_quote_later=actual_quote_later)
    analysis = AnalysisResult(
        title="章节",
        chapters=[
            {
                "start_ms": 0,
                "end_ms": 20000,
                "title": "章节",
                "summary": "原话依据",
                "evidence": [{"timestamp_ms": 0, "quote": quote, "evidence_type": kind}],
            }
        ],
    )
    return analysis, context


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("text,quote", [
    ("工期是1.2小时。", "工期是12小时。"),
    ("工期是12小时。", "工期是1.2小时。"),
    ("约.5小时", "约5小时"),
    ("气温为-5℃。", "气温为5℃。"),
    ("气温为−5℃。", "5℃"),
    ("需时1.2小时。", "2小时"),
    ("增长了3%。", "增长了3。"),
])
def test_numeric_changes_cannot_pass_quote_validation(service, kind, text, quote):
    analysis, context = citation(kind, text, quote)
    with pytest.raises(JobStateError):
        service.validate_analysis_evidence(analysis, context)
    _, removed = service.prune_unverified_analysis_evidence(analysis, context)
    assert removed == 1
    if kind != "reminder":
        assert locate_quote(context, analysis.knowledge_atoms[0].model_dump()) is None


def test_decimal_quote_across_segments_selects_only_the_correct_time_window(service):
    rows = [
        {"start_ms": 0, "end_ms": 1000, "text": "工期是1.", "timestamp_precision": "window"},
        {"start_ms": 1000, "end_ms": 2000, "text": "2 小时。", "timestamp_precision": "window"},
        {"start_ms": 2000, "end_ms": 3000, "text": "工期是12小时", "timestamp_precision": "window"},
    ]
    analysis, context = citation("audio", "unused", "工期是1.2小时。")
    context["transcript_corrected"] = rows
    service.validate_analysis_evidence(analysis, context)
    atom = analysis.knowledge_atoms[0].model_dump()
    assert locate_quote(context, atom)["quote"] == "工期是1.2 小时。"
    assert locate_quote(context, {**atom, "quote": "工期是12小时。"}) is None
    timing = audio_timing(rows, 1000, atom["quote"])
    assert (timing["timestamp_start_ms"], timing["timestamp_end_ms"]) == (0, 2000)


@pytest.mark.parametrize("separator", [".", "/"])
def test_excerpt_cannot_start_inside_a_number_split_across_three_segments(separator):
    rows = [
        {"start_ms": i * 3000, "end_ms": i * 3000 + 1000, "text": text}
        for i, text in enumerate(["工期是1", separator, "2小时"])
    ]
    data = {"transcript_corrected": rows}
    assert locate_quote(data, {"timestamp_ms": 6000, "quote": "2小时"}) is None
    full = f"1{separator}2小时"
    assert locate_quote(data, {"timestamp_ms": 0, "quote": full})["quote"] == full


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("text,quote", [("Straße", "Stras"), ("oﬃce", "fice")])
def test_partial_expanded_character_cannot_support_atom_or_reminder(service, kind, text, quote):
    analysis, context = citation(kind, text, quote)
    with pytest.raises(JobStateError):
        service.validate_analysis_evidence(analysis, context)
    cleaned, removed = service.prune_unverified_analysis_evidence(analysis, context)
    assert removed == 1
    assert cleaned.knowledge_atoms == []
    assert cleaned.reminders == []


@pytest.mark.parametrize("kind", ["audio", "audio+ocr", "ocr"])
@pytest.mark.parametrize("text,quote", [("Straße", "Stras"), ("oﬃce", "fice")])
def test_partial_expanded_character_cannot_support_chapter(service, kind, text, quote):
    analysis, context = chapter_citation(kind, text, quote)
    with pytest.raises(JobStateError, match="指定时间戳"):
        service.validate_analysis_evidence(analysis, context)
    cleaned, removed = service.prune_unverified_analysis_evidence(analysis, context)
    assert removed == 2  # The invalid evidence and its now unsupported chapter.
    assert cleaned.chapters == []


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("text,quote", [("Straße", "STRASSE"), ("oﬃce", "OFFICE")])
def test_complete_casefold_equivalent_quote_is_retained_verbatim(service, kind, text, quote):
    analysis, context = citation(kind, text, quote)
    service.validate_analysis_evidence(analysis, context)
    cleaned, removed = service.prune_unverified_analysis_evidence(analysis, context)
    assert removed == 0
    assert cleaned == analysis


@pytest.mark.parametrize("kind", ["audio", "ocr", "image_ocr"])
def test_partial_expansion_does_not_validate_wrong_time_or_image(service, kind):
    analysis, context = citation(kind, "Straße", "Stras", actual_quote_later=True)
    with pytest.raises(JobStateError, match="指定时间戳/图片"):
        service.validate_analysis_evidence(analysis, context)
    cleaned, removed = service.prune_unverified_analysis_evidence(analysis, context)
    if kind == "image_ocr":
        assert removed == 1
        assert cleaned.knowledge_atoms == []
        corrected = AnalysisResult(
            title="引用",
            knowledge_atoms=[
                analysis.knowledge_atoms[0].model_copy(update={"image_index": 2}),
            ],
        )
        service.validate_analysis_evidence(corrected, context)
    else:
        assert removed == 0
        assert len(cleaned.knowledge_atoms) == 1
        assert cleaned.knowledge_atoms[0].timestamp_ms == 10000
        assert cleaned.knowledge_atoms[0].quote == "Stras"


@pytest.mark.parametrize("kind", ["audio", "audio+ocr", "ocr"])
def test_chapter_time_repairs_to_complete_actual_quote(service, kind):
    analysis, context = chapter_citation(kind, "Straße", "Stras", actual_quote_later=True)
    with pytest.raises(JobStateError, match="指定时间戳"):
        service.validate_analysis_evidence(analysis, context)
    cleaned, removed = service.prune_unverified_analysis_evidence(analysis, context)
    assert removed == 0
    assert len(cleaned.chapters) == 1
    assert cleaned.chapters[0].evidence[0].timestamp_ms == 10000
    assert cleaned.chapters[0].evidence[0].quote == "Stras"


@pytest.mark.parametrize("kind", ["audio", "audio+ocr"])
@pytest.mark.parametrize("models", [False, True])
def test_overlapping_matches_skip_partial_expansions_and_keep_real_starts(service, kind, models):
    segments = [
        {"id": 0, "start_ms": 0, "end_ms": 1000, "text": "s"},
        {"id": 1, "start_ms": 1000, "end_ms": 1000, "text": "，_。"},
        {"id": 2, "start_ms": 10000, "end_ms": 11000, "text": "ß"},
        {"id": 3, "start_ms": 20000, "end_ms": 21000, "text": "ß"},
    ]
    context = {
        "metadata": {"source_kind": "video", "duration_seconds": 60},
        "transcript_corrected": (
            [TranscriptSegment(**item) for item in segments] if models else segments
        ),
        "ocr": [],
    }
    analysis, _ = citation(kind, "unused", "SS")
    for timestamp in [10000, 20000]:
        expected = AnalysisResult(
            title="引用",
            knowledge_atoms=[
                analysis.knowledge_atoms[0].model_copy(update={"timestamp_ms": timestamp}),
            ],
        )
        service.validate_analysis_evidence(expected, context)
        cleaned, removed = service.prune_unverified_analysis_evidence(expected, context)
        assert removed == 0
        assert cleaned == expected
    with pytest.raises(JobStateError):
        service.validate_analysis_evidence(analysis, context)
    cleaned, removed = service.prune_unverified_analysis_evidence(analysis, context)
    assert removed == 0
    assert cleaned.knowledge_atoms[0].timestamp_ms == 10000
    partial = AnalysisResult(
        title="引用",
        knowledge_atoms=[
            analysis.knowledge_atoms[0].model_copy(update={"timestamp_ms": 10000, "quote": "S"}),
        ],
    )
    with pytest.raises(JobStateError):
        service.validate_analysis_evidence(partial, context)
    cleaned, removed = service.prune_unverified_analysis_evidence(partial, context)
    assert removed == 0
    assert cleaned.knowledge_atoms[0].timestamp_ms == 0
    assert cleaned.knowledge_atoms[0].quote == "S"


@pytest.mark.parametrize("kind", ["audio", "reminder"])
def test_quote_with_no_retained_text_is_rejected(service, kind):
    analysis, context = citation(kind, "原文", "，_。")
    with pytest.raises(JobStateError):
        service.validate_analysis_evidence(analysis, context)
    cleaned, removed = service.prune_unverified_analysis_evidence(analysis, context)
    assert removed == 1
    assert cleaned.knowledge_atoms == []
    assert cleaned.reminders == []
