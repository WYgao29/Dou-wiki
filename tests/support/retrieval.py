"""Fixed, synthetic retrieval benchmark. Run with python -m tests.support.retrieval."""

import argparse
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from douyin_wiki.config import AppConfig, EmbeddingSettings
from douyin_wiki.models import EntryRecord, InspirationInput
from douyin_wiki.service import DouyinWikiService


@dataclass(frozen=True)
class Question:
    group: str
    query: str
    entry: str = ""
    kind: str = ""
    time: int | None = None
    image: int | None = None
    window_end: int | None = None


QUESTIONS = (
    Question("原话", "一手证据", "news", "transcript", 5000),
    Question("原话", "优先阅读公告原文", "news", "transcript", 5000),
    Question("原话", "十五克咖啡粉", "coffee", "transcript", 23000),
    Question("原话", "闷蒸三十秒", "coffee", "transcript", 23000),
    Question("原话", "切断电源以后再拆滤网", "filter", "transcript", 12000),
    Question("改写", "财经消息如何核实一手来源", "news", "transcript", 5000),
    Question("改写", "手冲咖啡粉的用量", "coffee", "transcript", 23000),
    Question("改写", "拆卸滤网之前先断电吗", "filter", "transcript", 12000),
    Question("改写", "显存不足时如何选量化格式", "gpu", "image_ocr", image=2),
    Question("灵感", "冰岛极光路线", "news", "inspiration"),
    Question("灵感", "极光路线", "news", "inspiration"),
    Question("灵感", "家庭相册备份", "coffee", "inspiration"),
    Question("灵感", "合唱团排练计划", "gpu", "inspiration"),
    Question("无答案", "土星环的成分"),
    Question("无答案", "青铜器铭文释义"),
    Question("无答案", "海水淡化设备报价"),
    Question("无答案", "小提琴定弦顺序"),
    Question("无答案", "高铁退票手续费"),
    Question("专题", "十五克咖啡粉"),
    Question("专题", "闷蒸三十秒"),
    Question("专题", "家庭相册备份"),
    Question("专题", "公告原文", "news", "transcript", 5000),
    Question("图文", "显存充足选择FP16", "gpu", "image_ocr", image=1),
    Question("图文", "Q4量化", "gpu", "image_ocr", image=2),
    Question("图文", "峰值内存占用", "gpu", "image_ocr", image=3),
    Question("图文", "测试环境为离线笔记本", "gpu", "post_text"),
    Question("画面", "水温九十二度", "coffee", "ocr", 31000),
    Question("画面", "滤网朝外", "filter", "ocr", 18000),
    Question("窗口", "窗框内沿", "room", "transcript", 60000, window_end=90000),
    Question("窗口", "窗户宽度两米", "room", "transcript", 60000, window_end=90000),
)


def seed(service):
    def add(
        key,
        title,
        summary,
        *,
        speech="",
        start=None,
        window=False,
        note="",
        screen=None,
        images=(),
        post="",
    ):
        now = datetime(2026, 1, 1, tzinfo=UTC)
        url = f"https://example.org/{key}"
        entry = EntryRecord(
            id=key,
            video_id=key,
            title=title,
            summary=summary,
            original_url=url,
            canonical_url=url,
            raw_path=f"raw/{key}.md",
            source_path=f"wiki/sources/{key}.md",
            status="active",
            media_status="present",
            retention="keep",
            inspirations=[InspirationInput(text=note)] if note else [],
            created_at=now,
            updated_at=now,
        )
        data = {
            "analysis": {
                "title": title,
                "one_liner": summary,
                "takeaways": [summary],
                "knowledge_atoms": [
                    {
                        "id": "point",
                        "statement": summary,
                        "quote": speech,
                        "provenance": "audio",
                        "timestamp_ms": start,
                    }
                ]
                if speech
                else [],
            },
            "metadata": {"source_kind": "image_note" if images else "video", "post_text": post},
            "transcript_corrected": [
                {
                    "id": 1,
                    "text": speech,
                    "start_ms": start,
                    "end_ms": start + (30000 if window else 8000),
                    "timestamp_precision": "window" if window else "aligned",
                }
            ]
            if speech
            else [],
            "ocr": [{"image_index": i, "text": text} for i, text in enumerate(images, 1)],
        }
        if screen:
            data["ocr"].append({"timestamp_ms": screen[0], "text": screen[1]})
        service.database.upsert_entry(entry, data)
        service.indexer.index_entry(entry, data)

    add(
        "news",
        "财经信息筛选",
        "优先核对可靠的信息源。",
        start=5000,
        speech="核实财经消息要看一手证据，优先阅读公告原文。",
        note="冰岛极光路线",
    )
    add(
        "coffee",
        "手冲咖啡",
        "冲煮时先称重。",
        start=23000,
        speech="手冲用十五克咖啡粉，先闷蒸三十秒。",
        note="家庭相册备份",
        screen=(31000, "水温九十二度"),
    )
    add(
        "filter",
        "空调清洁",
        "清洗前先关机。",
        start=12000,
        speech="切断电源以后再拆滤网。",
        screen=(18000, "滤网朝外"),
    )
    add(
        "room",
        "测量窗户",
        "尺寸从内侧量。",
        start=60000,
        window=True,
        speech="沿窗框内沿测量，窗户宽度两米。",
    )
    add(
        "gpu",
        "本地推理",
        "按硬件选精度。",
        note="合唱团排练计划",
        images=("显存充足选择FP16", "显存不足时改用Q4量化", "记录峰值内存占用"),
        post="测试环境为离线笔记本。",
    )
    service.indexer.record_embedding_signature()
    topic = service.create_topic("核对信息", ["news", "coffee"])["topic"]["id"]
    service.set_topic_sources(
        topic, [{"entry_id": "news"}, {"entry_id": "coffee", "enabled": False}]
    )
    return topic


def evaluate(service, *, verbose=False):
    topic = seed(service)
    total, passed = Counter(), Counter()
    failed = []
    for case in QUESTIONS:
        hits = (
            service.search_topic(topic, case.query, limit=3)
            if case.group == "专题"
            else service.search_knowledge(case.query, limit=3)
        )
        total[case.group] += 1
        if not case.entry:
            ok = not hits
        elif case.kind == "inspiration":
            ok = bool(hits) and all(
                h.entry_id == case.entry and h.match_kind == case.kind for h in hits
            )
        else:
            ok = any(
                h.entry_id == case.entry
                and h.match_kind == case.kind
                and h.timestamp_ms == case.time
                and h.image_index == case.image
                and (
                    case.window_end is None
                    or (
                        h.timestamp_precision == "window"
                        and h.timestamp_start_ms == case.time
                        and h.timestamp_end_ms == case.window_end
                    )
                )
                for h in hits
            )
        if ok:
            passed[case.group] += 1
        else:
            failed.append(case.query)
        if verbose:
            print(
                "OK" if ok else "FAIL",
                case.query,
                [(h.entry_id, h.match_kind, round(h.score, 3)) for h in hits],
            )
    print(
        " ".join(f"{k} {passed[k]}/{n}" for k, n in total.items()),
        f"总计 {sum(passed.values())}/{len(QUESTIONS)}",
    )
    return failed


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", action="store_true", help="Use the locally cached BGE model")
    args = parser.parse_args()
    with TemporaryDirectory() as tmp:
        service = DouyinWikiService(
            AppConfig(
                vault_path=Path(tmp) / "vault",
                embeddings=EmbeddingSettings(
                    provider="sentence-transformers" if args.model else "hash"
                ),
            )
        )
        service.initialize(initialize_git=False)
        print(service.embeddings.signature())
        if args.model and not service.embeddings.provider_name.startswith("sentence-transformers:"):
            raise SystemExit("本机缺少模型")
        raise SystemExit(bool(evaluate(service, verbose=True)))
