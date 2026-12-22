from __future__ import annotations

import asyncio
import copy
import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from douyin_wiki import mcp_server
from douyin_wiki.adapters.embeddings import EmbeddingService
from douyin_wiki.adapters.share import ResolvedShare
from douyin_wiki.config import EmbeddingSettings
from douyin_wiki.errors import (
    CookieRequiredError,
    ExternalToolError,
    JobStateError,
)
from douyin_wiki.models import (
    AnalysisMode,
    AuthCheckResult,
    GatewayContext,
    InspirationInput,
    JobStatus,
    RetentionPolicy,
    TranscriptCorrection,
)
from douyin_wiki.service import DouyinWikiService
from douyin_wiki.vault import VaultWriter
from douyin_wiki.worker import Worker
from tests.support.gateway import complete_gateway_job

from .conftest import (
    FakeDownloader,
    FakeMediaProcessor,
    FakeOCR,
    FakeResolver,
    FakeTranscriber,
)


def test_vault_writer_load_error_collections_start_empty(tmp_path: Path) -> None:
    vault = VaultWriter(tmp_path)

    assert vault.last_entry_load_errors == []
    assert vault.last_creator_load_errors == []
    assert vault.last_topic_load_errors == []
    assert vault.last_artifact_load_errors == []


class CookieExpiredDownloader:
    async def download(self, url: str, video_id: str, target_dir: Path):
        raise CookieRequiredError("需要更新浏览器 cookie")


class ScopedAuthAdapter:
    def __init__(self, scope: str) -> None:
        self.scope = scope
        self.check_calls: list[dict] = []

    async def check_auth(self, **kwargs) -> AuthCheckResult:
        self.check_calls.append(kwargs)
        return AuthCheckResult(
            scope=self.scope,
            state="ready",
            ok=True,
            server_verified=True,
            cookie_source=f"fake-{self.scope}",
            message=f"{self.scope} ready",
        )


class InspectingAuthGuidanceLauncher:
    def __init__(self, database) -> None:
        self.database = database
        self.calls: list[tuple[str, str, JobStatus, dict]] = []

    def launch(self, *, scope: str, trigger_job_id: str) -> bool:
        persisted = self.database.get_job(trigger_job_id)
        self.calls.append((scope, trigger_job_id, persisted.status, persisted.result))
        return True


class FailingAuthGuidanceLauncher:
    def __init__(self) -> None:
        self.calls = 0

    def launch(self, *, scope: str, trigger_job_id: str) -> bool:
        self.calls += 1
        raise OSError("system dialog unavailable")


class BrokenOCR:
    async def recognize(self, frames):
        raise ExternalToolError("synthetic OCR failure")


def test_work_capture_lock_rejects_unsafe_work_ids(tmp_path: Path) -> None:
    vault = VaultWriter(tmp_path / "vault")

    with pytest.raises(ValueError), vault.work_capture_locked("../../outside"):
        pass

    assert not (tmp_path / "vault" / ".douyin-wiki").exists()


class BlockingDownloader(FakeDownloader):
    def __init__(self) -> None:
        super().__init__()
        self.entered = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def download(self, url: str, video_id: str, target_dir: Path):
        self.entered += 1
        if self.entered == 1:
            self.started.set()
            await self.release.wait()
        return await super().download(url, video_id, target_dir)




class GatedLockContext:
    def __init__(self, inner) -> None:
        self.inner = inner
        self.started = threading.Event()
        self.acquired = threading.Event()
        self.allow_return = threading.Event()
        self.returned = threading.Event()
        self.released = threading.Event()

    def __enter__(self):
        self.started.set()
        result = self.inner.__enter__()
        self.acquired.set()
        self.allow_return.wait(timeout=5)
        self.returned.set()
        return result

    def __exit__(self, *args):
        self.released.set()
        return self.inner.__exit__(*args)


@pytest.mark.asyncio
async def test_gateway_agent_handoff_completes_and_emits_routed_events(service) -> None:
    service.config.analysis_mode = AnalysisMode.GATEWAY
    job = service.capture_douyin(
        "https://v.douyin.com/uvHsRpXIn8s/",
        [InspirationInput(text="建立个人财经信息源筛选标准")],
        gateway_context=GatewayContext(
            gateway="hermes",
            channel="telegram",
            conversation_id="chat-42",
            reply_target="user-7",
        ),
    )

    paused = await Worker(service).run_once()
    assert paused.status == JobStatus.AWAITING_AGENT_ANALYSIS
    assert paused.result["phase"] == "transcript_correction"
    context = service.get_analysis_context(job.id)
    assert context["gateway_context"]["conversation_id"] == "chat-42"
    assert context["inspirations_verbatim"][0]["text"] == "建立个人财经信息源筛选标准"
    assert context["analysis_schema"]["title"] == "AnalysisResultV2"
    assert "chapters" in context["analysis_schema"]["properties"]
    assert "key_moments" not in context["analysis_schema"]["properties"]

    corrected = service.submit_transcript_correction(
        job.id,
        [
            TranscriptCorrection(
                id=item["id"],
                text="离职以后，我取关了很多财经媒体。" if item["id"] == 0 else item["text"],
            )
            for item in paused.artifacts["transcript_raw"]
        ],
        producer="hermes",
        model="gateway-model",
    )
    assert corrected.status == JobStatus.AWAITING_AGENT_ANALYSIS
    assert corrected.result["phase"] == "analysis"
    queued = service.submit_gateway_analysis(
        job.id,
        {
            "title": "离职后如何筛选财经媒体",
            "summary": "优先保留能够提供一手证据的信息源。",
            "core_points": ["信息源质量比数量重要"],
            "tags": ["财经", "信息筛选"],
            "ai_judgment": "值得保存。",
        },
        producer="hermes",
        model="gateway-model",
    )
    assert queued.status == JobStatus.QUEUED

    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    assert completed.status == JobStatus.COMPLETED
    data = service.database.get_entry_data(completed.result["entry_id"])
    assert data["transcript_raw"][0]["text"] == "离职以后我取关了很多财经媒体。"
    assert data["transcript_corrected"][0]["text"] == "离职以后，我取关了很多财经媒体。"
    assert data["provider"] == "agent:hermes"
    assert data["model"] == "gateway-model"

    events = service.list_job_events()
    assert [event.status for event in events] == [JobStatus.COMPLETED]
    assert all(event.gateway_context.gateway == "hermes" for event in events)
    history = service.list_job_events(unacknowledged_only=False)
    assert [event.status for event in history] == [
        JobStatus.AWAITING_AGENT_ANALYSIS,
        JobStatus.AWAITING_AGENT_ANALYSIS,
        JobStatus.COMPLETED,
    ]
    assert history[0].superseded_at is not None
    assert history[1].superseded_at is not None
    acknowledged = service.acknowledge_job_event(events[0].id)
    assert acknowledged.acknowledged_at is not None
    assert service.acknowledge_job_event(events[0].id).acknowledged_at is not None
    assert events[0].id not in {event.id for event in service.list_job_events()}


@pytest.mark.asyncio
async def test_jobs_without_gateway_route_do_not_create_delivery_events(service) -> None:
    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    assert completed.id == job.id
    assert completed.status == JobStatus.COMPLETED
    assert service.list_job_events() == []




@pytest.mark.asyncio
async def test_ocr_failure_is_visible_as_completed_warning(service) -> None:
    service.ocr = BrokenOCR()
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    assert completed.status == JobStatus.COMPLETED_WITH_WARNINGS
    assert "OCR 未完成" in completed.result["warnings"][0]


@pytest.mark.asyncio
async def test_end_to_end_capture_writes_vault_and_searches(service) -> None:
    inspiration = InspirationInput(
        text="建立个人财经信息源筛选标准",
        quote="筛选信息源要看它能否提供一手证据",
        start_ms=5000,
        end_ms=9000,
    )
    job = service.capture_douyin(
        "6.43 复制打开抖音 https://v.douyin.com/uvHsRpXIn8s/",
        [inspiration],
    )
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    assert completed.id == job.id
    assert completed.status == JobStatus.COMPLETED
    entry_id = completed.result["entry_id"]
    entry = service.database.get_entry(entry_id)
    raw = service.config.vault_path / entry.raw_path
    source = service.config.vault_path / entry.source_path
    assert raw.exists() and source.exists()
    assert "建立个人财经信息源筛选标准" in raw.read_text(encoding="utf-8")
    assert "https://v.douyin.com/uvHsRpXIn8s/" in source.read_text(encoding="utf-8")
    assert "author: Nee霓公子" in source.read_text(encoding="utf-8")
    source_text = source.read_text(encoding="utf-8")
    assert "status: 正常" in source_text
    assert "media_status: 已保留" in source_text
    assert "media_retention: 临时保留" in source_text
    assert "cover_image: raw/covers/7672717300746907078.jpg" in source_text
    assert "cover_kind: fallback" in source_text
    assert "analysis_version: 2" in source_text
    assert "machine_data_path: wiki/.data/sources/7672717300746907078.md" in source_text
    assert "![抖音视频封面](../../raw/covers/7672717300746907078.jpg)" in source_text
    assert "## 一句话" in source_text
    assert "## 关键主张" not in source_text
    assert "核验" not in source_text
    assert "外部来源" not in source_text
    assert "verification_status" not in source_text
    assert (service.config.vault_path / "raw" / "covers" / "7672717300746907078.jpg").is_file()
    machine = service.config.vault_path / "wiki" / ".data" / "sources" / "7672717300746907078.md"
    assert machine.is_file()
    assert "knowledge_atoms:" in machine.read_text(encoding="utf-8")
    assert "[00:05]" in raw.read_text(encoding="utf-8")

    evidence = service.search_knowledge("如何筛选财经信息源")
    assert evidence
    assert evidence[0].original_url == "https://v.douyin.com/uvHsRpXIn8s/"
    assert any(item.timestamp_ms == 5000 for item in evidence)


@pytest.mark.asyncio
async def test_video_without_audio_still_extracts_frames_without_transcribing(service) -> None:
    class NoAudioProcessor(FakeMediaProcessor):
        async def extract_audio(self, video_path: Path, audio_path: Path) -> Path:
            raise ExternalToolError("视频没有音轨")

    class UnexpectedTranscriber:
        async def transcribe(self, audio_path: Path, output_dir: Path):
            raise AssertionError("无音轨时不应调用转录")

    service.media = NoAudioProcessor()
    service.transcriber = UnexpectedTranscriber()
    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")

    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)

    assert completed.id == job.id
    assert completed.artifacts["transcript_raw"] == []
    assert completed.artifacts["transcript_skipped"] == "no_audio_available"
    assert completed.artifacts["ocr"]
    assert completed.status == JobStatus.COMPLETED_WITH_WARNINGS, completed.error_message
    assert any("无音轨" in warning for warning in completed.result["warnings"])


@pytest.mark.asyncio
async def test_concurrent_works_capture_their_own_asr_provenance(service) -> None:
    class Resolver:
        async def resolve(self, text):
            return ResolvedShare(
                original_url=text,
                canonical_url=text,
                video_id=text.rsplit("/", 1)[-1],
                redirect_chain=(text,),
            )

    entered = asyncio.Event()
    second_asr = asyncio.Event()
    calls = []

    class Transcriber(FakeTranscriber):
        provenance = {}

        async def transcribe(self, audio_path, output_dir):
            call = len(calls) + 1
            calls.append(call)
            if self.provenance:
                self.provenance["nested"]["clip"] = call
            self.provenance = {
                "provider": "qwen3",
                "language": f"language-{call}",
                "nested": {"clip": call},
            }
            # OCR now precedes ASR, so the second queued work recognizes first
            # while the first work is paused in frame extraction.
            if call == 1:
                second_asr.set()
            return await super().transcribe(audio_path, output_dir)

    class Media(FakeMediaProcessor):
        async def extract_frames(self, *args, **kwargs):
            if not entered.is_set():
                entered.set()
                await asyncio.wait_for(second_asr.wait(), 5)
            return await super().extract_frames(*args, **kwargs)

    service.resolver = Resolver()
    service.transcriber = Transcriber()
    service.media = Media()
    service.media_semaphore = asyncio.Semaphore(2)
    first = service.capture_douyin("https://www.douyin.com/video/7660914966170764223")
    second = service.capture_douyin("https://www.douyin.com/video/7669841546241494310")
    first_run = asyncio.create_task(Worker(service).run_once())
    await asyncio.wait_for(entered.wait(), 5)
    second_run = asyncio.create_task(Worker(service).run_once())
    results = await asyncio.gather(first_run, second_run)
    assert {item.id for item in results} == {first.id, second.id}
    assert all(item.status == JobStatus.AWAITING_AGENT_ANALYSIS for item in results)
    results = [await complete_gateway_job(service, item.id) for item in results]
    assert all(item.status == JobStatus.COMPLETED for item in results)
    provenances = [
        service.database.get_job(item.id).artifacts["media_provenance"]["asr"]
        for item in (first, second)
    ]
    assert [item["language"] for item in provenances] == ["language-2", "language-1"]
    assert [item["nested"]["clip"] for item in provenances] == [2, 1]


@pytest.mark.asyncio
async def test_qwen_mid_window_failure_saves_no_partial_raw_and_can_retry(service, monkeypatch):
    import numpy as np

    from douyin_wiki.adapters.asr_segments import RecognitionWindow
    from douyin_wiki.adapters.qwen3_asr import Qwen3Transcriber
    from tests.test_qwen3_asr import FakeRuntime, settings

    class MidFailure(FakeRuntime):
        full_calls = 0

        def recognize(self, audio, *, max_tokens, language=None):
            if max_tokens == 8192:
                self.full_calls += 1
                if self.full_calls == 2:
                    raise RuntimeError("Metal mid-window OOM")
            return super().recognize(audio, max_tokens=max_tokens, language=language)

    monkeypatch.setattr(
        "douyin_wiki.adapters.qwen3_asr.iter_recognition_windows",
        lambda *_args: iter(
            [
                RecognitionWindow(0, np.ones(16000)),
                RecognitionWindow(16000, np.ones(16000)),
            ]
        ),
    )
    runtime = MidFailure()
    service.transcriber = Qwen3Transcriber(settings(), runtime=runtime)
    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    failed = await Worker(service).run_once()
    assert failed.status == JobStatus.FAILED
    assert "transcript_raw" not in failed.artifacts
    assert runtime.cleared == 1
    service.retry_job(job.id)
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    assert completed.status == JobStatus.COMPLETED
    assert len(completed.artifacts["transcript_raw"]) == 2
    assert [item["id"] for item in completed.artifacts["transcript_raw"]] == [0, 1]


@pytest.mark.asyncio
async def test_retry_reuses_raw_transcript_and_keeps_provenance(service, monkeypatch):
    from tests.support.gateway import complete_gateway_job

    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    paused = await Worker(service).run_once()
    raw = paused.artifacts["transcript_raw"]
    provenance = paused.artifacts["media_provenance"]
    service.database.update_job(job.id, status=JobStatus.FAILED, error_message="处理被中断")

    async def forbidden(*_args):
        pytest.fail("已有原稿不应再次转写")

    monkeypatch.setattr(service.transcriber, "transcribe", forbidden)
    service.retry_job(job.id)
    waiting = await Worker(service).run_once()
    assert waiting.status == JobStatus.AWAITING_AGENT_ANALYSIS
    completed = await complete_gateway_job(service, job.id)
    assert completed.artifacts["transcript_raw"] == raw
    assert completed.artifacts["media_provenance"] == provenance


@pytest.mark.asyncio
async def test_video_audio_tool_failure_is_not_mistaken_for_missing_audio(service) -> None:
    class BrokenAudioProcessor(FakeMediaProcessor):
        async def extract_audio(self, video_path: Path, audio_path: Path) -> Path:
            raise ExternalToolError("缺少外部工具：ffmpeg")

    service.media = BrokenAudioProcessor()
    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")

    failed = await Worker(service).run_once()

    assert failed.id == job.id
    assert failed.status == JobStatus.FAILED
    assert failed.error_code == "external_tool_error"


@pytest.mark.asyncio
async def test_asr_prefers_retained_audio_over_video(service) -> None:
    """CDN may keep audio.m4a / audio.mp4; ASR should prefer those over video."""
    extracted: list[Path] = []

    class RetainedAudioDownloader(FakeDownloader):
        async def download(self, url: str, video_id: str, target_dir: Path):
            metadata = await super().download(url, video_id, target_dir)
            # Simulate CDN retaining audio.m4a (before rename) as ASR source.
            (target_dir / "audio.m4a").write_bytes(b"retained-audio")
            return metadata

    class TrackingMedia(FakeMediaProcessor):
        async def extract_audio(self, video_path: Path, audio_path: Path) -> Path:
            extracted.append(video_path)
            return await super().extract_audio(video_path, audio_path)

    service.downloader = RetainedAudioDownloader()
    service.media = TrackingMedia()
    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)

    assert completed.id == job.id
    assert completed.status == JobStatus.COMPLETED
    assert extracted, "extract_audio should have been called"
    assert extracted[0].name == "audio.m4a"
    assert extracted[0].suffix.lower() == ".m4a"
    # Video is only a fallback; must not be the first (or only) source used.
    assert all(path.name != "original.mp4" for path in extracted)


@pytest.mark.asyncio
async def test_asr_prefers_audio_mp4_over_other_audio_extensions(service) -> None:
    extracted: list[Path] = []

    class BothAudioDownloader(FakeDownloader):
        async def download(self, url: str, video_id: str, target_dir: Path):
            metadata = await super().download(url, video_id, target_dir)
            (target_dir / "audio.m4a").write_bytes(b"m4a")
            (target_dir / "audio.mp4").write_bytes(b"mp4")
            return metadata

    class TrackingMedia(FakeMediaProcessor):
        async def extract_audio(self, video_path: Path, audio_path: Path) -> Path:
            extracted.append(video_path)
            return await super().extract_audio(video_path, audio_path)

    service.downloader = BothAudioDownloader()
    service.media = TrackingMedia()
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)

    assert completed.status == JobStatus.COMPLETED
    assert extracted[0].name == "audio.mp4"


@pytest.mark.asyncio
async def test_duplicate_video_appends_inspiration_without_redownload(service) -> None:
    downloader = service.downloader
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/", [InspirationInput(text="灵感一")])
    first = await Worker(service).run_once()
    if first.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        first = await complete_gateway_job(service, first.id)
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/", [InspirationInput(text="灵感二")])
    second = await Worker(service).run_once()
    assert second.result["duplicate"] is True
    assert downloader.calls == 1
    entry = service.database.get_entry(first.result["entry_id"])
    assert [item.text for item in entry.inspirations] == ["灵感一", "灵感二"]


@pytest.mark.asyncio
async def test_concurrent_first_capture_serializes_video_pipeline_and_merges_inspirations(
    config, fake_reminders
) -> None:
    downloader = BlockingDownloader()
    service = DouyinWikiService(
        config,
        resolver=FakeResolver(),
        downloader=downloader,
        media=FakeMediaProcessor(),
        transcriber=FakeTranscriber(),
        ocr=FakeOCR(),
        embeddings=EmbeddingService(config.embeddings),
        reminders=fake_reminders,
    )
    service.initialize(initialize_git=False)
    first_job = service.capture_douyin(
        "https://v.douyin.com/uvHsRpXIn8s/", [InspirationInput(text="一")]
    )
    second_job = service.capture_douyin(
        "https://v.douyin.com/uvHsRpXIn8s/", [InspirationInput(text="二")]
    )
    first_claimed = service.database.claim_next_job(worker_id="worker-one")
    second_claimed = service.database.claim_next_job(worker_id="worker-two")
    assert first_claimed and first_claimed.id == first_job.id
    assert second_claimed and second_claimed.id == second_job.id

    first_task = asyncio.create_task(service.process_claimed_job(first_claimed))
    await downloader.started.wait()
    second_task = asyncio.create_task(service.process_claimed_job(second_claimed))
    ticks = 0
    for _ in range(20):
        await asyncio.sleep(0)
        ticks += 1
    assert ticks > 0
    assert downloader.entered == 1
    downloader.release.set()
    first, second = await asyncio.gather(first_task, second_task)
    assert first.status == JobStatus.AWAITING_AGENT_ANALYSIS
    assert second.status == JobStatus.MONITORING
    first = await complete_gateway_job(service, first.id)
    second = service.get_job(second.id)

    assert first.status == JobStatus.COMPLETED
    assert second.status == JobStatus.COMPLETED
    assert downloader.calls == 1
    entry = service.database.get_entry(first.result["entry_id"])
    assert {item.text for item in entry.inspirations} == {"一", "二"}
    assert any(job.result.get("duplicate") for job in (first, second))


@pytest.mark.asyncio
async def test_canceled_work_lock_waiter_does_not_leak_lock(service) -> None:
    work_id = "7672717300746907078"
    factory = service.vault.work_capture_locked
    holder = factory(work_id)
    await asyncio.to_thread(holder.__enter__)
    try:
        gated = GatedLockContext(factory(work_id))
        used = False

        def gated_factory(candidate_work_id: str):
            nonlocal used
            if not used:
                used = True
                return gated
            return factory(candidate_work_id)

        service.vault.work_capture_locked = gated_factory
        waiter_context = service._work_capture_locked(work_id)
        waiter = asyncio.create_task(waiter_context.__aenter__())
        assert await asyncio.to_thread(gated.started.wait, 1)
        ticks = 0
        for _ in range(20):
            await asyncio.sleep(0)
            ticks += 1
        assert ticks == 20
        assert not waiter.done()

        waiter.cancel()
        await asyncio.to_thread(holder.__exit__, None, None, None)
        assert await asyncio.to_thread(gated.acquired.wait, 1)
        gated.allow_return.set()
        assert await asyncio.to_thread(gated.returned.wait, 1)
        with pytest.raises(asyncio.CancelledError):
            await waiter

        third_context = service._work_capture_locked(work_id)
        third = asyncio.create_task(third_context.__aenter__())
        done, _ = await asyncio.wait({third}, timeout=1)
        third_acquired = third in done
        if not third_acquired and not gated.released.is_set():
            await asyncio.to_thread(gated.inner.__exit__, None, None, None)
            await third
        assert third_acquired
        await third_context.__aexit__(None, None, None)
    finally:
        if not waiter.done():
            waiter.cancel()


@pytest.mark.asyncio
async def test_favorite_keeps_media_and_unfavorite_restarts_retention_window(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry_id = completed.result["entry_id"]

    favorited = service.set_entry_favorite(entry_id, True)

    assert favorited["restore_job"] is None
    assert favorited["entry"].favorite is True
    assert favorited["entry"].retention == RetentionPolicy.KEEP
    assert favorited["entry"].media_expires_at is None
    assert service.database.entries_with_expired_media() == []
    source = service.config.vault_path / favorited["entry"].source_path
    assert "favorite: true" in source.read_text(encoding="utf-8")

    before = datetime.now(UTC) + timedelta(days=29, hours=23)
    unfavorited = service.set_entry_favorite(entry_id, False)

    assert unfavorited["restore_job"] is None
    assert unfavorited["entry"].favorite is False
    assert unfavorited["entry"].retention == RetentionPolicy.TEMPORARY
    assert unfavorited["entry"].media_expires_at is not None
    assert unfavorited["entry"].media_expires_at > before
    assert "favorite: false" in source.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_favorite_restores_removed_media_without_reanalysis(service, monkeypatch) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry_id = completed.result["entry_id"]
    entry = service.database.get_entry(entry_id)
    original_analysis = copy.deepcopy(service.database.get_entry_data(entry_id)["analysis"])
    assets = service.config.vault_path / "raw" / "assets" / entry.video_id
    shutil.rmtree(assets)
    service.database.mark_media_removed(entry_id)

    async def unexpected_transcription(*_args, **_kwargs):
        raise AssertionError("media restoration must not transcribe or analyze")

    monkeypatch.setattr(service.transcriber, "transcribe", unexpected_transcription)

    favorited = service.set_entry_favorite(entry_id, True)

    assert favorited["entry"].favorite is True
    assert favorited["entry"].retention == RetentionPolicy.KEEP
    assert favorited["restore_job"].kind == "media_restore"
    restored = await Worker(service).run_once()
    if restored.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        restored = await complete_gateway_job(service, restored.id)

    assert restored.status == JobStatus.COMPLETED
    assert restored.result == {"entry_id": entry_id, "media_restored": True}
    refreshed = service.database.get_entry(entry_id)
    assert refreshed.favorite is True
    assert refreshed.media_status == "present"
    assert refreshed.retention == RetentionPolicy.KEEP
    assert (assets / "original.mp4").is_file()
    assert service.downloader.calls == 2
    assert service.database.get_entry_data(entry_id)["analysis"] == original_analysis


@pytest.mark.asyncio
async def test_repeated_favorite_reuses_pending_media_restore_job(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry_id = completed.result["entry_id"]
    service.database.mark_media_removed(entry_id)

    first = service.set_entry_favorite(entry_id, True)
    second = service.set_entry_favorite(entry_id, True)

    assert second["restore_job"].id == first["restore_job"].id
    assert [job.kind for job in service.list_jobs() if job.kind == "media_restore"] == [
        "media_restore"
    ]


@pytest.mark.asyncio
async def test_unfavorite_skips_queued_media_restore(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry_id = completed.result["entry_id"]
    service.database.mark_media_removed(entry_id)
    service.set_entry_favorite(entry_id, True)

    service.set_entry_favorite(entry_id, False)
    skipped = await Worker(service).run_once()

    assert skipped.result["skipped"] is True
    assert service.downloader.calls == 1
    entry = service.database.get_entry(entry_id)
    assert entry.favorite is False
    assert entry.retention == RetentionPolicy.TEMPORARY


@pytest.mark.asyncio
async def test_media_restore_auth_failure_keeps_favorite_and_can_retry(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry_id = completed.result["entry_id"]
    service.database.mark_media_removed(entry_id)
    service.downloader = CookieExpiredDownloader()
    favorited = service.set_entry_favorite(entry_id, True)

    paused = await Worker(service).run_once()

    assert paused.id == favorited["restore_job"].id
    assert paused.status == JobStatus.NEEDS_AUTH
    assert paused.result["auth_scope"] == "video"
    entry = service.database.get_entry(entry_id)
    assert entry.favorite is True
    assert entry.retention == RetentionPolicy.KEEP
    assert service.retry_job(paused.id).status == JobStatus.QUEUED


@pytest.mark.asyncio
async def test_image_note_favorite_is_organizational_and_does_not_queue_video_restore(
    service,
) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry = service.database.get_entry(completed.result["entry_id"]).model_copy(
        update={"media_status": "removed"}
    )
    data = service.database.get_entry_data(entry.id)
    data["metadata"]["source_kind"] = "image_note"
    service.database.upsert_entry(entry, data)

    favorited = service.set_entry_favorite(entry.id, True)
    assert favorited["entry"].favorite is True
    assert favorited["entry"].retention == RetentionPolicy.KEEP
    assert favorited["restore_job"] is None

    unfavorited = service.set_entry_favorite(entry.id, False)
    assert unfavorited["entry"].favorite is False
    assert unfavorited["entry"].retention == RetentionPolicy.KEEP
    assert unfavorited["entry"].media_expires_at is None


@pytest.mark.asyncio
async def test_database_rebuild_preserves_favorite_state(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry_id = completed.result["entry_id"]
    favorited = service.set_entry_favorite(entry_id, True)["entry"]
    source = service.config.vault_path / favorited.source_path
    source.write_text(
        source.read_text(encoding="utf-8").replace(
            "media_retention: 永久保留", "media_retention: 临时保留"
        ),
        encoding="utf-8",
    )

    service.rebuild_database_from_vault(apply=True)

    rebuilt = service.database.get_entry(entry_id)
    assert rebuilt.favorite is True
    assert rebuilt.retention == RetentionPolicy.KEEP
    assert rebuilt.media_expires_at is None


@pytest.mark.asyncio
async def test_backfill_video_cover_for_legacy_entry(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry = service.database.get_entry(completed.result["entry_id"])
    data = service.database.get_entry_data(entry.id)
    cover = service.config.vault_path / data.pop("cover_path")
    cover.unlink()
    service.database.upsert_entry(entry, data)
    service.vault.refresh_source(entry, data)

    report = service.backfill_video_covers()
    assert report["updated_entries"] == [entry.id]
    migrated = service.database.get_entry_data(entry.id)
    assert migrated["cover_path"] == f"raw/covers/{entry.video_id}.jpg"
    assert (service.config.vault_path / migrated["cover_path"]).is_file()
    source = (service.config.vault_path / entry.source_path).read_text(encoding="utf-8")
    assert "![抖音视频封面]" in source




@pytest.mark.asyncio
async def test_low_confidence_does_not_pause_model_correction(service) -> None:
    service.transcriber = FakeTranscriber(low_confidence=True)
    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    assert completed.status == JobStatus.COMPLETED
    assert completed.result["warnings"] == []
    assert service.database.get_review_issues(job.id) == []
    assert completed.artifacts["correction_notes"][0]["id"] == "asr-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("duration", [31 * 60, 121 * 60])
async def test_selected_long_video_continues_without_confirmation(service, duration) -> None:
    service.downloader = FakeDownloader(duration=duration)
    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")

    processed = await Worker(service).run_once()

    expected = JobStatus.AWAITING_AGENT_ANALYSIS
    assert processed.id == job.id
    assert processed.status == expected
    assert processed.artifacts["metadata"]["duration_seconds"] == duration
    assert processed.artifacts["transcript_raw"]
    assert processed.artifacts["ocr"]
    assert service.downloader.calls == 1




@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_result", [False, True])
async def test_video_cookie_failure_enters_needs_auth_and_can_retry(
    service, monkeypatch, legacy_result,
) -> None:
    launcher = InspectingAuthGuidanceLauncher(service.database)
    service.auth_guidance_launcher = launcher
    service.downloader = CookieExpiredDownloader()
    job = service.capture_douyin(
        "https://v.douyin.com/uvHsRpXIn8s/",
        gateway_context=GatewayContext(gateway="test-agent", conversation_id="thread-1"),
    )
    paused = await Worker(service).run_once()
    assert paused.status == JobStatus.NEEDS_AUTH
    assert paused.error_code == "cookie_required"
    assert paused.result["auth_scope"] == "video"
    assert paused.result["next_command"] == "douyin-wiki auth video"
    assert paused.result["retry_tool"] == "retry_job"
    assert paused.result["retry_arguments"] == {"job_id": job.id}
    assert launcher.calls == [("video", job.id, JobStatus.NEEDS_AUTH, paused.result)]
    if legacy_result:
        legacy = {**paused.result, "retry_command": f"douyin-wiki jobs retry {job.id}"}
        del legacy["retry_arguments"], legacy["retry_tool"]
        service.database.update_job(
            job.id, status=JobStatus.NEEDS_AUTH, result=legacy, emit_event=True,
        )

    monkeypatch.setattr(mcp_server, "_SERVICE", service)
    for protocol in (1, 2):
        response = await mcp_server.mcp.call_tool(
            "get_job", {"job_id": job.id, "gateway_protocol": protocol},
        )
        result = response.structured_content["result"]
        assert result["next_command"] == "douyin-wiki auth video"
        assert result["retry_tool"] == "retry_job"
        assert result["retry_arguments"] == {"job_id": job.id}
        assert "retry_command" not in result
    assert service.list_jobs(JobStatus.NEEDS_AUTH)[0].result == paused.result
    event, = service.list_job_events()
    assert event.result == paused.result
    assert service.acknowledge_job_event(event.id).result == event.result
    service.downloader = FakeDownloader()
    retried = await mcp_server.mcp.call_tool(result["retry_tool"], result["retry_arguments"])
    assert retried.structured_content["status"] == JobStatus.QUEUED
    assert "retry_tool" not in retried.structured_content["result"]


@pytest.mark.asyncio
async def test_auth_guidance_launch_failure_preserves_paused_job(service) -> None:
    launcher = FailingAuthGuidanceLauncher()
    service.auth_guidance_launcher = launcher
    service.downloader = CookieExpiredDownloader()
    job = service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")

    paused = await Worker(service).run_once()

    assert paused.status == JobStatus.NEEDS_AUTH
    assert paused.error_code == "cookie_required"
    assert paused.result["auth_scope"] == "video"
    assert paused.result["next_command"] == "douyin-wiki auth video"
    assert launcher.calls == 1
    with service.database.connect() as connection:
        row = connection.execute(
            "SELECT locked_at, lock_owner FROM jobs_v17 WHERE id=?", (job.id,)
        ).fetchone()
    assert row["locked_at"] is None
    assert row["lock_owner"] is None


@pytest.mark.asyncio
async def test_check_auth_scope_video_does_not_probe_other_adapters(service) -> None:
    video = ScopedAuthAdapter("video")
    image_note = ScopedAuthAdapter("image_note")
    creator = ScopedAuthAdapter("creator")
    service.downloader = video
    service.image_note_downloader = image_note
    service.creator_adapter = creator
    video_url = "https://www.douyin.com/video/7659645255277039717"

    result = await service.check_auth_scope("video", video_url=video_url)

    assert result.scope == "video"
    assert result.server_verified is True
    assert video.check_calls == [{"video_url": video_url}]
    assert image_note.check_calls == []
    assert creator.check_calls == []


@pytest.mark.asyncio
async def test_check_auth_scope_image_note_does_not_probe_other_adapters(service) -> None:
    video = ScopedAuthAdapter("video")
    image_note = ScopedAuthAdapter("image_note")
    creator = ScopedAuthAdapter("creator")
    service.downloader = video
    service.image_note_downloader = image_note
    service.creator_adapter = creator

    result = await service.check_auth_scope("image_note")

    assert result.scope == "image_note"
    assert image_note.check_calls == [{}]
    assert video.check_calls == []
    assert creator.check_calls == []


@pytest.mark.asyncio
async def test_duplicate_reacquires_removed_media_and_keeps_stable_page(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/", [InspirationInput(text="初始灵感")])
    first = await Worker(service).run_once()
    if first.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        first = await complete_gateway_job(service, first.id)
    entry = service.database.get_entry(first.result["entry_id"])
    service.database.mark_media_removed(entry.id)

    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/", [InspirationInput(text="追加灵感")])
    second = await Worker(service).run_once()
    second = await complete_gateway_job(service, second.id)
    updated = service.database.get_entry(entry.id)
    assert second.result["reacquired"] is True
    assert service.downloader.calls == 2
    assert updated.media_status == "present"
    assert updated.raw_path == entry.raw_path
    assert updated.source_path == entry.source_path
    source = (service.config.vault_path / updated.source_path).read_text(encoding="utf-8")
    assert "初始灵感" in source and "追加灵感" in source


@pytest.mark.asyncio
async def test_agent_can_submit_reanalysis_with_provenance(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry_id = completed.result["entry_id"]
    data = service.database.get_entry_data(entry_id)
    analysis = data["analysis"]
    analysis["summary"] = "Agent 补充后的摘要。"
    analysis["title"] = "Agent 重分析标题"
    entry = service.submit_analysis(entry_id, analysis, producer="codex", model="agent-model")
    updated = service.database.get_entry_data(entry_id)
    assert entry.summary == "Agent 补充后的摘要。"
    assert updated["provider"] == "agent:codex"
    assert updated["model"] == "agent-model"
    source = (service.config.vault_path / entry.source_path).read_text(encoding="utf-8")
    assert "Agent 补充后的摘要" in source


@pytest.mark.asyncio
async def test_contradiction_keeps_both_sources_and_creates_relation(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry_id = completed.result["entry_id"]
    entry = service.database.get_entry(entry_id)
    data = service.database.get_entry_data(entry_id)

    target = entry.model_copy(
        update={
            "id": "dy-prior-video",
            "video_id": "prior-video",
            "title": "既有相反观点",
            "original_url": "https://www.douyin.com/video/prior-video",
            "canonical_url": "https://www.douyin.com/video/prior-video",
            "raw_path": "raw/prior.md",
            "source_path": "wiki/sources/prior.md",
        }
    )
    target_data = copy.deepcopy(data)
    target_data["analysis"]["title"] = target.title
    target_data["analysis"]["claims"][0]["id"] = "prior-claim"
    target_data["analysis"]["claims"][0]["text"] = "高质量信息源不需要提供一手证据"
    service.database.upsert_entry(target, target_data)
    service.indexer.index_entry(target, target_data)

    analysis = copy.deepcopy(data["analysis"])
    analysis["contradictions"] = [
        {
            "id": "conflict-1",
            "claim_id": "claim-1",
            "conflicts_with_entry_id": target.id,
            "conflicts_with_claim_id": "prior-claim",
            "reason": "两条主张对一手证据的必要性结论相反",
            "confidence": 0.96,
            "status": "open",
        }
    ]
    service.submit_analysis(entry.id, analysis, producer="codex")
    relations = service.database.get_relations(entry.id)
    assert any(item["relation_type"] == "contradiction" for item in relations)
    machine = (
        service.config.vault_path / "wiki" / ".data" / "sources" / f"{entry.video_id}.md"
    ).read_text(encoding="utf-8")
    assert "contradictions:" in machine
    assert "既有相反观点" in machine
    assert "两条主张对一手证据的必要性结论相反" in machine


@pytest.mark.asyncio
async def test_maintenance_marks_expired_claim_stale(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry = service.database.get_entry(completed.result["entry_id"])
    data = service.database.get_entry_data(entry.id)
    data["analysis"]["claims"][0]["valid_until"] = "2020-01-01T00:00:00+00:00"
    service.database.upsert_entry(entry, data)
    service.indexer.index_entry(entry, data)
    report = service.run_maintenance(apply=True)
    assert report["stale_chunks"] == 1
    updated = service.database.get_entry_data(entry.id)
    assert updated["analysis"]["claims"][0]["stale"] is True
    machine = (
        service.config.vault_path / "wiki" / ".data" / "sources" / f"{entry.video_id}.md"
    ).read_text(encoding="utf-8")
    assert "stale: true" in machine


@pytest.mark.asyncio
async def test_maintenance_honors_review_after_without_double_counting(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry = service.database.get_entry(completed.result["entry_id"])
    data = service.database.get_entry_data(entry.id)
    for field in ("claims", "knowledge_atoms"):
        data["analysis"][field][0]["review_after"] = "2020-01-01T00:00:00+00:00"
    service.database.upsert_entry(entry, data)
    report = service.run_maintenance(apply=True)
    assert report["stale_chunks"] == 1
    updated = service.database.get_entry_data(entry.id)["analysis"]
    assert updated["claims"][0]["stale"] is True
    assert updated["knowledge_atoms"][0]["stale"] is True


@pytest.mark.asyncio
async def test_confirm_reminder_requires_absolute_time(service, fake_reminders) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry_id = completed.result["entry_id"]
    with pytest.raises(JobStateError, match="confirmed=true"):
        service.confirm_reminder(
            entry_id,
            "reminder-1",
            due_at="2026-09-01T09:00:00+08:00",
        )
    result = service.confirm_reminder(
        entry_id,
        "reminder-1",
        due_at="2026-09-01T09:00:00+08:00",
        confirmed=True,
    )
    assert result["system_id"] == "system-reminder-1"
    assert fake_reminders.created
    repeated = service.confirm_reminder(entry_id, "reminder-1", confirmed=True)
    assert repeated["system_id"] == "system-reminder-1"
    assert repeated["candidate"]["due_at"] == "2026-09-01T09:00:00+08:00"
    assert len(fake_reminders.created) == 1
    service.rebuild_database_from_vault(apply=True)
    rebuilt = service.confirm_reminder(entry_id, "reminder-1", confirmed=True)
    assert rebuilt["system_id"] == "system-reminder-1"
    assert len(fake_reminders.created) == 1


@pytest.mark.asyncio
async def test_two_character_chinese_search_uses_lexical_index(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry = service.database.get_entry(completed.result["entry_id"])
    data = service.database.get_entry_data(entry.id)
    data["analysis"]["one_liner"] = "今天教你苹果手机拍照技巧"
    service.database.upsert_entry(entry, data)
    service.indexer.index_entry(entry, data)

    assert service.search_knowledge("苹果")[0].entry_id == entry.id
    assert service.search_knowledge("拍照")[0].entry_id == entry.id
    assert service.search_knowledge("手机技巧")[0].entry_id == entry.id

    substring_rows = service.database.fts_search('("不匹配")', raw_query="手机拍照")
    assert substring_rows[0]["match_kind"] == "exact_substring"
    assert substring_rows[0]["rank"] is None
    assert substring_rows[0]["match_quality"] < 1


@pytest.mark.asyncio
async def test_rebuild_reports_bad_entry_without_clearing_database(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry_id = completed.result["entry_id"]
    entry = service.database.get_entry(entry_id)
    machine = service.config.vault_path / "wiki" / ".data" / "sources" / f"{entry.video_id}.md"
    machine.write_text("---\ntype: broken\n---\n", encoding="utf-8")

    report = service.rebuild_database_from_vault(apply=False)
    assert report["entry_errors"]
    with pytest.raises(JobStateError, match="entry_errors"):
        service.rebuild_database_from_vault(apply=True)
    assert service.database.get_entry(entry_id).id == entry_id


@pytest.mark.asyncio
async def test_rebuild_rejects_entry_machine_source_path_mismatch(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry = service.database.get_entry(completed.result["entry_id"])
    machine = service.config.vault_path / "wiki" / ".data" / "sources" / f"{entry.video_id}.md"
    source = service.config.vault_path / entry.source_path
    duplicate = service.config.vault_path / "wiki" / "sources" / "copied-source.md"
    duplicate.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    machine.write_text(
        machine.read_text(encoding="utf-8").replace(
            f"source_page: {entry.source_path}", "source_page: wiki/sources/copied-source.md"
        ),
        encoding="utf-8",
    )

    report = service.rebuild_database_from_vault(apply=False)

    assert any(
        item["path"] == str(machine.relative_to(service.config.vault_path))
        for item in report["entry_errors"]
    )


@pytest.mark.asyncio
async def test_embedding_signature_change_rebuilds_all_cached_vectors(service) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    assert completed.status == JobStatus.COMPLETED
    replacement = EmbeddingService(EmbeddingSettings(provider="hash", fallback_dimensions=32))
    service.embeddings = replacement
    service.indexer.embeddings = replacement
    service.searcher.embeddings = replacement
    assert service.search_knowledge("一手证据")
    rows = service.database.fetch_chunks(include_stale=True)
    assert rows
    assert {len(json.loads(row["embedding_json"])) for row in rows} == {32}
    assert service.database.get_index_metadata("embedding_signature").endswith("dim=32")


@pytest.mark.parametrize("legacy_marker", [False, True], ids=["current", "pre-upgrade"])
def test_interrupted_index_rebuild_cannot_mix_models_on_the_next_search(
    service, monkeypatch, legacy_marker,
):
    from tests.test_topics import _add_entry

    for n in (1, 2):
        _add_entry(service, f"dy-{n}", f"证据{n}", "搜索证据")
    service.indexer.record_embedding_signature()
    previous = service.embeddings
    replacement = EmbeddingService(EmbeddingSettings(provider="hash", fallback_dimensions=256))
    other = DouyinWikiService(service.config, embeddings=replacement)
    read = other.database.get_entry_data
    processed = []

    def interrupt(entry_id):
        if processed:
            raise RuntimeError("第二篇开始前中断")
        processed.append(entry_id)
        return read(entry_id)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(other.database, "get_entry_data", interrupt)
        with pytest.raises(RuntimeError, match="第二篇开始前中断"):
            other.search_knowledge("搜索证据")

    if legacy_marker:
        service.database.set_index_metadata("embedding_signature", "v1:char-ngram-fallback:dim=128")
    for instance, model in ((service, previous), (other, replacement)):
        assert instance.search_knowledge("搜索证据")
        rows = instance.database.fetch_chunks(include_stale=True)
        assert {row["entry_id"] for row in rows} == {"dy-1", "dy-2"}
        assert {len(json.loads(row["embedding_json"])) for row in rows} == {
            model.settings.fallback_dimensions
        }
        assert instance.database.get_index_metadata("embedding_signature") == model.signature()


async def test_search_rebuild_serializes_with_inspiration_update(service, monkeypatch) -> None:
    job = service.capture_douyin("https://www.douyin.com/video/7672717300746907078")
    await Worker(service).run_once()
    complete = await complete_gateway_job(service, job.id)
    entry_id = complete.result["entry_id"]
    service.database.set_index_metadata("embedding_signature", "previous-model")
    inspiration = InspirationInput(text="重建期间保存的灵感")
    paused, release = threading.Event(), threading.Event()
    index_entry = service.indexer.index_entry

    def pause_rebuild(entry, data, *, persist=True):
        if persist and not paused.is_set():
            paused.set()
            assert release.wait(5)
        return index_entry(entry, data, persist=persist)

    monkeypatch.setattr(service.indexer, "index_entry", pause_rebuild)
    with ThreadPoolExecutor(max_workers=2) as pool:
        search = pool.submit(service.search_knowledge, inspiration.text)
        try:
            assert paused.wait(5)
            with service.vault.entry_operations_locked(blocking=False) as acquired:
                assert not acquired
            edit = pool.submit(service.add_inspiration, entry_id, inspiration)
        finally:
            release.set()
        search.result(timeout=5)
        edit.result(timeout=5)

    assert service.database.get_entry(entry_id).inspirations == [inspiration]
    assert any(
        chunk["kind"] == "inspiration" and chunk["text"] == inspiration.text
        for chunk in service.database.fetch_chunks(entry_ids=[entry_id])
    )


@pytest.mark.asyncio
async def test_maintenance_moves_expired_media_recoverably(service, monkeypatch, tmp_path) -> None:
    service.capture_douyin("https://v.douyin.com/uvHsRpXIn8s/")
    completed = await Worker(service).run_once()
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    entry = service.database.get_entry(completed.result["entry_id"])
    expired = entry.model_copy(update={"media_expires_at": datetime.now(UTC) - timedelta(days=1)})
    data = service.database.get_entry_data(entry.id)
    service.database.upsert_entry(expired, data)
    trash = tmp_path / "trash"
    trash.mkdir()

    def fake_send2trash(value: str) -> None:
        shutil.move(value, trash / Path(value).name)

    monkeypatch.setattr("douyin_wiki.service_maintenance.send2trash", fake_send2trash)
    report = service.run_maintenance(apply=True)
    assert entry.id in report["media_removed"]
    assert service.database.get_entry(entry.id).media_status == "removed"
    assert (trash / entry.video_id).exists()
    assert (service.config.vault_path / "raw" / "covers" / f"{entry.video_id}.jpg").is_file()


def test_worker_catches_up_missed_weekly_maintenance(service) -> None:
    worker = Worker(service)
    now = datetime(2026, 8, 18, 10, tzinfo=UTC)
    first = worker.run_due_maintenance(now)
    second = worker.run_due_maintenance(now)
    assert first is not None and first["dry_run"] is False
    assert second is None


def test_worker_detects_source_change_before_claiming_new_jobs(service) -> None:
    worker = Worker(
        service,
        loaded_signature="loaded-code",
        signature_provider=lambda: "updated-code",
    )
    assert worker.source_changed() is True


@pytest.mark.asyncio
async def test_worker_continues_when_catch_up_maintenance_fails(
    service, monkeypatch, capsys
) -> None:
    worker = Worker(
        service,
        loaded_signature="loaded-code",
        signature_provider=lambda: "updated-code",
    )

    def fail_maintenance():
        raise ValueError("broken maintenance")

    monkeypatch.setattr(worker, "run_due_maintenance", fail_maintenance)
    await worker.run_forever()

    captured = capsys.readouterr()
    assert "Worker 将继续处理采集任务" in captured.err


def test_embedding_model_failure_uses_deterministic_fallback(monkeypatch) -> None:
    class BrokenSentenceTransformer:
        def __init__(self, _: str, *, local_files_only: bool = False) -> None:
            assert local_files_only
            raise ValueError("broken model cache")

    monkeypatch.setattr(
        "sentence_transformers.SentenceTransformer",
        BrokenSentenceTransformer,
    )
    embeddings = EmbeddingService(
        EmbeddingSettings(provider="sentence-transformers", fallback_dimensions=32)
    )

    first = embeddings.embed(["本地检索"])[0]
    second = embeddings.embed(["本地检索"])[0]

    assert first == second
    assert len(first) == 32
    assert embeddings.provider_name == "char-ngram-fallback"
    assert embeddings.last_error == "ValueError: broken model cache"


def test_loaded_embedding_model_failure_never_persists_fallback_vectors() -> None:
    class FlakyModel:
        calls = 0

        def get_sentence_embedding_dimension(self) -> int:
            return 3

        def encode(self, texts, **_):
            self.calls += 1
            if self.calls == 1:
                return [[1.0, 0.0, 0.0] for _ in texts]
            raise RuntimeError("temporary model failure")

    embeddings = EmbeddingService(EmbeddingSettings(provider="sentence-transformers"))
    embeddings._model = FlakyModel()
    embeddings._load_attempted = True
    embeddings._dimensions = 3
    embeddings.provider_name = "sentence-transformers:test"

    assert embeddings.embed(["first"], persistent=True) == [[1.0, 0.0, 0.0]]
    with pytest.raises(ExternalToolError, match="未写入不兼容向量"):
        embeddings.embed(["second"], persistent=True)
    assert embeddings.provider_name == "sentence-transformers:test"
    assert embeddings.embed(["query"]) == [[0.0, 0.0, 0.0]]










































































def test_vault_rejects_internal_symlinks_on_write_and_scan(tmp_path: Path) -> None:
    vault_root = tmp_path / "vault"
    vault_root.mkdir()
    writer = VaultWriter(vault_root)
    writer.initialize(initialize_git=False)

    sources = vault_root / "wiki" / ".data" / "sources"
    sources.mkdir(parents=True, exist_ok=True)
    real = sources / "111111111111.md"
    real.write_text("---\ntype: source\n---\n", encoding="utf-8")
    link = sources / "222222222222.md"
    link.symlink_to(real)

    with pytest.raises(ValueError, match="符号链接"):
        writer._atomic_write(link, "hijack\n")

    with pytest.raises(ValueError, match="符号链接"):
        writer._safe_relative_path("wiki/.data/sources/222222222222.md", field="source_page")

    loaded = writer.load_entries()
    assert loaded == []
    assert any("符号链接" in item["error"] for item in writer.last_entry_load_errors)
