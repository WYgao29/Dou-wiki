from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from douyin_wiki.adapters.creator import _collect_post_payload, creator_id_for
from douyin_wiki.adapters.embeddings import EmbeddingService
from douyin_wiki.adapters.share import ResolvedShare, extract_creator_sec_uid
from douyin_wiki.errors import JobStateError
from douyin_wiki.models import (
    CaptureOptions,
    CreatorInventoryResult,
    CreatorInventoryWork,
    CreatorProfile,
    CreatorWorkDecision,
    GatewayContext,
    JobStatus,
    RetentionPolicy,
    SourceKind,
)
from douyin_wiki.service import DouyinWikiService
from tests.conftest import FakeDownloader, FakeMediaProcessor, FakeOCR, FakeTranscriber
from tests.support.gateway import complete_gateway_job


class DirectResolver:
    async def resolve(self, share_text: str) -> ResolvedShare:
        work_id = share_text.rstrip("/").rsplit("/", 1)[-1]
        kind = SourceKind.IMAGE_NOTE if "/note/" in share_text else SourceKind.VIDEO
        route = "note" if kind == SourceKind.IMAGE_NOTE else "video"
        return ResolvedShare(
            original_url=share_text,
            canonical_url=f"https://www.douyin.com/{route}/{work_id}",
            video_id=work_id,
            redirect_chain=(share_text,),
            source_kind=kind,
        )


class FakeCreatorAdapter:
    def __init__(self, inventory: CreatorInventoryResult) -> None:
        self.inventory_result = inventory
        self.calls = 0

    async def inventory(self, source_text: str, target_dir: Path) -> CreatorInventoryResult:
        self.calls += 1
        target_dir.mkdir(parents=True, exist_ok=True)
        updated = []
        for index, work in enumerate(self.inventory_result.works, start=1):
            preview = target_dir / f"{index:03d}-{work.work_id}.jpg"
            preview.write_bytes(b"preview")
            updated.append(work.model_copy(update={"thumbnail_path": str(preview)}))
        return self.inventory_result.model_copy(update={"works": updated})


class CreatorAwareDownloader(FakeDownloader):
    def __init__(self, sec_uid: str) -> None:
        super().__init__()
        self.sec_uid = sec_uid

    async def download(self, url: str, video_id: str, target_dir: Path):
        metadata = await super().download(url, video_id, target_dir)
        return metadata.model_copy(update={"creator_sec_uid": self.sec_uid})


def inventory_result(*work_ids: str, complete: bool = True) -> CreatorInventoryResult:
    sec_uid = "MS4wLjABAAAAFRvCbB_XVtImbxhAlIDbZXm9e297ylWjBNJb4jydJzaZG23JjbtKHz78jLjA0UC-"
    return CreatorInventoryResult(
        profile=CreatorProfile(
            sec_uid=sec_uid,
            canonical_url=f"https://www.douyin.com/user/{sec_uid}",
            original_url="https://v.douyin.com/rrcucI9W-e8/",
            nickname="元气山海FDE学院",
            unique_id="73878956869",
            signature="企业 AI 部署",
            reported_work_count=len(work_ids),
        ),
        works=[
            CreatorInventoryWork(
                work_id=work_id,
                source_kind=SourceKind.VIDEO,
                canonical_url=f"https://www.douyin.com/video/{work_id}",
                original_url=f"https://www.douyin.com/video/{work_id}",
                title=f"作品 {index}",
                published_at=datetime(2026, 8, 23, tzinfo=UTC) - timedelta(days=index),
                duration_seconds=60,
            )
            for index, work_id in enumerate(work_ids, start=1)
        ],
        complete=complete,
        reported_count=len(work_ids),
    )


@pytest.fixture
def creator_service(config, fake_reminders):
    adapter = FakeCreatorAdapter(inventory_result("7676706580084141163", "7676383353574510070"))
    downloader = FakeDownloader()
    service = DouyinWikiService(
        config,
        resolver=DirectResolver(),
        downloader=downloader,
        creator_adapter=adapter,
        media=FakeMediaProcessor(),
        transcriber=FakeTranscriber(),
        ocr=FakeOCR(),
        embeddings=EmbeddingService(config.embeddings),
        reminders=fake_reminders,
    )
    service.initialize(initialize_git=False)
    return service, adapter, downloader


def test_extract_creator_identity_from_profile_url() -> None:
    sec_uid = "MS4wLjABAAAAFRvCbB_XVtImbxhAlIDbZXm9e297ylWjBNJb4jydJzaZG23JjbtKHz78jLjA0UC-"
    profile_url = f"https://www.douyin.com/user/{sec_uid}?from_tab_name=main"
    assert extract_creator_sec_uid(profile_url) == sec_uid
    assert creator_id_for(sec_uid).startswith("dyc-")


def test_collect_mixed_creator_post_payload() -> None:
    works, has_more = _collect_post_payload(
        {
            "aweme_list": [
                {
                    "aweme_id": "7676706580084141163",
                    "desc": "企业 AI 部署",
                    "video": {"duration": 87_000, "cover": {"url_list": ["https://x/a"]}},
                },
                {
                    "aweme_id": "7674987897195870714",
                    "desc": "本地模型选择",
                    "images": [{"url_list": ["https://x/b"]}],
                },
                {
                    "aweme_id": "7674987897195870715",
                    "desc": "五秒短视频",
                    "video": {"duration": 5_000},
                },
            ],
            "has_more": 0,
        }
    )
    assert [item.source_kind for item in works] == [
        SourceKind.VIDEO,
        SourceKind.IMAGE_NOTE,
        SourceKind.VIDEO,
    ]
    assert works[0].duration_seconds == 87
    assert works[2].duration_seconds == 5
    assert has_more is False


@pytest.mark.asyncio
async def test_cancelled_creator_parent_updates_stats_when_children_finish(creator_service) -> None:
    service, _, _ = creator_service
    parent = service.capture_douyin_creator("https://www.douyin.com/user/example-sec-uid")
    await service.process_claimed_job(service.database.claim_next_job())
    service.set_creator_work_selection(parent.id, CreatorWorkDecision.SELECTED, ordinals=[1, 2])
    parent = service.confirm_creator_import(parent.id)
    first, second = parent.result["child_job_ids"]
    running = service.database.claim_next_job()
    assert running.id == first
    cancelled = service.cancel_job(parent.id)
    assert cancelled.status == JobStatus.CANCELLED
    assert cancelled.result["child_status_counts"] == {"queued": 1, "cancelled": 1}
    finished = await service.process_claimed_job(running)
    assert finished.status == JobStatus.CANCELLED
    service.delete_job(second)
    persisted = service.database.get_job(parent.id)
    assert persisted.status == JobStatus.CANCELLED
    assert persisted.result["child_status_counts"] == {"cancelled": 2}
    assert persisted.result["finished_count"] == 2
    assert persisted.result["warning_count"] == 2


@pytest.mark.asyncio
async def test_creator_inventory_selection_and_isolated_vault(creator_service) -> None:
    service, adapter, downloader = creator_service
    job = service.capture_douyin_creator("8.92 复制打开抖音 https://v.douyin.com/rrcucI9W-e8/")
    claimed = service.database.claim_next_job()
    result = await service.process_claimed_job(claimed)
    assert result.status == JobStatus.NEEDS_SELECTION
    assert adapter.calls == 1
    assert downloader.calls == 0

    inventory = service.get_creator_inventory(job.id)
    assert inventory["total"] == 2
    assert [item["ordinal"] for item in inventory["items"]] == [1, 2]
    empty = service.set_creator_work_selection(job.id, CreatorWorkDecision.SELECTED, ordinals=[])
    assert empty["changed"] == 0
    assert empty["selection"]["pending"] == 2
    with pytest.raises(Exception, match="仍有未决定作品"):
        service.confirm_creator_import(job.id)

    service.set_creator_work_selection(job.id, CreatorWorkDecision.SELECTED, ordinals=[1])
    service.set_creator_work_selection(job.id, CreatorWorkDecision.SKIPPED, ordinals=[2])
    parent = service.confirm_creator_import(job.id)
    assert parent.status == JobStatus.MONITORING
    assert len(parent.result["child_job_ids"]) == 1

    child = service.database.claim_next_job()
    completed = await service.process_claimed_job(child)
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)
    assert completed.status == JobStatus.COMPLETED
    parent = service.get_job(job.id)
    assert parent.status == JobStatus.COMPLETED
    selection = parent.result["selection"]
    assert selection["pending"] == 0
    assert selection["selected"] == 0
    assert selection["skipped"] == 1
    assert selection["imported"] == 1
    assert selection["total"] == 2
    assert selection["not_imported"] == 1

    entry = service.database.get_entry(completed.result["entry_id"])
    assert entry.source_path.startswith("creators/元气山海FDE学院_")
    assert "/sources/" in entry.source_path
    assert "/raw/records/" in entry.raw_path
    assert not list((service.config.vault_path / "wiki" / "sources").glob("*.md"))
    creator = service.list_creators()[0]
    creator_root = service.config.vault_path / creator["folder_path"]
    assert (creator_root / "index.md").is_file()

    assert (creator_root / ".data" / "sources" / f"{entry.video_id}.md").is_file()
    assert list((creator_root / "raw" / "covers").glob("*.jpg"))
    creator_index = (creator_root / "index.md").read_text(encoding="utf-8")
    assert "## 待入库（0）" in creator_index
    assert "## 已入库（1）" in creator_index
    assert "## 未入库（1）" in creator_index
    assert "暂无待入库作品" in creator_index
    assert "北京时间" in creator_index
    assert "+00:00" not in creator_index

    service.database.clear_knowledge_cache(include_creators=True)
    rebuilt = service.rebuild_database_from_vault(apply=True)
    assert rebuilt["creator_count"] == 1
    assert service.database.get_creator(creator["id"]).nickname == "元气山海FDE学院"
    restored = service.database.get_creator_work(creator["id"], entry.video_id)
    assert restored.decision == CreatorWorkDecision.IMPORTED
    assert restored.entry_id == entry.id


@pytest.mark.asyncio
async def test_creator_dispatch_reuses_global_capture_and_records_batch_link(
    creator_service,
) -> None:
    from douyin_wiki.models import CaptureRequest

    service, adapter, _ = creator_service
    work_id = "7676706580084141163"
    adapter.inventory_result = inventory_result(work_id)
    existing = service.database.create_job(
        CaptureRequest(share_text=f"https://www.douyin.com/video/{work_id}")
    )
    parent = service.capture_douyin_creator("https://www.douyin.com/user/example-sec-uid")
    await service.process_creator_import(parent)
    service.set_creator_work_selection(parent.id, CreatorWorkDecision.SELECTED, ordinals=[1])
    result = service.confirm_creator_import(parent.id)
    assert result.result["child_job_ids"] == [existing.id]
    assert service.database.capture_parent_ids(existing.id) == [parent.id]
    assert service.database.get_job(existing.id).artifacts == existing.artifacts


@pytest.mark.asyncio
async def test_rebuild_reports_invalid_creator_sidecar_without_clearing_database(
    creator_service,
) -> None:
    service, _, _ = creator_service
    job = service.capture_douyin_creator("https://v.douyin.com/rrcucI9W-e8/")
    await service.process_claimed_job(service.database.claim_next_job())
    service.set_creator_work_selection(job.id, CreatorWorkDecision.SELECTED, ordinals=[1])
    service.set_creator_work_selection(job.id, CreatorWorkDecision.SKIPPED, ordinals=[2])
    service.confirm_creator_import(job.id)
    child = service.database.claim_next_job()
    completed = await service.process_claimed_job(child)
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)

    creator = service.list_creators()[0]
    creator_path = service.config.vault_path / creator["folder_path"] / ".data" / "creator.md"
    creator_path.write_text(
        "---\ntype: creator-machine-data\n---\n\n"
        "# Machine Data\n\n```yaml\ncreator: invalid\nworks: []\n```\n",
        encoding="utf-8",
    )

    report = service.rebuild_database_from_vault(apply=False)
    relative_path = str(creator_path.relative_to(service.config.vault_path))
    assert any(item["path"] == relative_path for item in report["creator_errors"])
    with pytest.raises(Exception, match="creator_errors"):
        service.rebuild_database_from_vault(apply=True)

    assert (
        service.database.get_entry(completed.result["entry_id"]).id == completed.result["entry_id"]
    )
    assert service.database.get_creator(creator["id"]).id == creator["id"]


@pytest.mark.asyncio
async def test_creator_inventory_returns_all_works_by_default(creator_service) -> None:
    service, adapter, _ = creator_service
    work_ids = [str(7_677_000_000_000_000_000 + index) for index in range(12)]
    adapter.inventory_result = inventory_result(*work_ids)
    job = service.capture_douyin_creator("https://www.douyin.com/user/example-sec-uid")
    await service.process_claimed_job(service.database.claim_next_job())

    inventory = service.get_creator_inventory(job.id)
    assert inventory["display_mode"] == "all"
    assert len(inventory["items"]) == 12
    assert inventory["has_more"] is False

    page = service.get_creator_inventory(job.id, page=2, limit=5)
    assert page["display_mode"] == "paginated"
    assert len(page["items"]) == 5
    assert page["has_more"] is True


@pytest.mark.asyncio
async def test_manual_sync_only_lists_new_works(creator_service) -> None:
    service, adapter, _ = creator_service
    initial = service.capture_douyin_creator("https://www.douyin.com/user/example-sec-uid")
    result = await service.process_claimed_job(service.database.claim_next_job())
    service.set_creator_work_selection(initial.id, CreatorWorkDecision.SKIPPED, ordinals=[1, 2])
    service.confirm_creator_import(initial.id)
    creator_id = result.result["creator_id"]

    adapter.inventory_result = inventory_result(
        "7676706580084141163", "7676383353574510070", "7677077378468957668"
    )
    sync = service.sync_creator(creator_id)
    assert adapter.calls == 1
    sync_result = await service.process_claimed_job(service.database.claim_next_job())
    assert adapter.calls == 2
    assert sync_result.status == JobStatus.NEEDS_SELECTION
    inventory = service.get_creator_inventory(sync.id)
    assert inventory["total"] == 1
    assert inventory["items"][0]["work"]["work_id"] == "7677077378468957668"


@pytest.mark.parametrize("already_imported", [False, True])
async def test_creator_without_children_emits_completion_once(creator_service, already_imported):
    from douyin_wiki.errors import JobStateError

    service, adapter, _ = creator_service
    adapter.inventory_result = inventory_result("7676706580084141163")
    if already_imported:
        child = service.capture_douyin(adapter.inventory_result.works[0].canonical_url)
        await service.process_claimed_job(service.database.claim_next_job())
        await complete_gateway_job(service, child.id)
    context = GatewayContext(gateway="test", conversation_id="creator-finish")
    parent = service.capture_douyin_creator(
        "https://www.douyin.com/user/example-sec-uid", gateway_context=context
    )
    await service.process_claimed_job(service.database.claim_next_job())
    if not already_imported:
        service.set_creator_work_selection(parent.id, CreatorWorkDecision.SKIPPED)

    completed = service.confirm_creator_import(parent.id)

    assert completed.status == JobStatus.COMPLETED
    assert completed.result["child_job_ids"] == []
    events = service.database.list_job_timeline(parent.id)
    assert [event.status for event in events] == [JobStatus.NEEDS_SELECTION, JobStatus.COMPLETED]
    assert events[0].superseded_at is not None
    assert events[-1].result == completed.result
    assert events[-1].result["selection"]["imported"] == int(already_imported)
    assert events[-1].gateway_context == context
    assert service.list_job_events() == [events[-1]]
    with pytest.raises(JobStateError, match="待选择作品"):
        service.confirm_creator_import(parent.id)
    service.get_job(parent.id)
    assert len(service.database.list_job_timeline(parent.id)) == 2


async def test_creator_completion_event_failure_rolls_back_confirmation(creator_service):
    import sqlite3

    service, _, _ = creator_service
    parent = service.capture_douyin_creator(
        "https://www.douyin.com/user/example-sec-uid",
        gateway_context=GatewayContext(gateway="test"),
    )
    await service.process_claimed_job(service.database.claim_next_job())
    service.set_creator_work_selection(parent.id, CreatorWorkDecision.SKIPPED)
    pending = service.list_job_events()
    with service.database.connect() as conn:
        conn.execute(
            """CREATE TRIGGER fail_completion_event BEFORE INSERT ON job_events_v17
               WHEN NEW.status='completed' BEGIN
                 SELECT RAISE(ABORT, 'event insert failed');
               END"""
        )

    with pytest.raises(sqlite3.IntegrityError, match="event insert failed"):
        service.confirm_creator_import(parent.id)

    assert service.get_job(parent.id).status == JobStatus.NEEDS_SELECTION
    assert service.list_job_events() == pending


@pytest.mark.asyncio
async def test_manual_sync_marks_missing_twice_and_restores_work(creator_service) -> None:
    service, adapter, _ = creator_service
    initial = service.capture_douyin_creator("https://www.douyin.com/user/example-sec-uid")
    inventoried = await service.process_claimed_job(service.database.claim_next_job())
    service.set_creator_work_selection(initial.id, CreatorWorkDecision.SKIPPED, ordinals=[1, 2])
    service.confirm_creator_import(initial.id)
    creator_id = inventoried.result["creator_id"]
    missing_id = "7676383353574510070"

    adapter.inventory_result = inventory_result("7676706580084141163")
    for expected in ("possibly_unavailable", "source_unavailable"):
        service.sync_creator(creator_id)
        await service.process_claimed_job(service.database.claim_next_job())
        assert (
            service.database.get_creator_work(creator_id, missing_id).availability.value == expected
        )

    adapter.inventory_result = inventory_result("7676706580084141163", missing_id)
    service.sync_creator(creator_id)
    await service.process_claimed_job(service.database.claim_next_job())
    restored = service.database.get_creator_work(creator_id, missing_id)
    assert restored.availability.value == "available"
    assert restored.missing_sync_count == 0


@pytest.mark.asyncio
async def test_partial_inventory_requires_explicit_acceptance(creator_service) -> None:
    service, adapter, _ = creator_service
    adapter.inventory_result = inventory_result("7676706580084141163", complete=False)
    job = service.capture_douyin_creator("https://www.douyin.com/user/example-sec-uid")
    await service.process_claimed_job(service.database.claim_next_job())
    service.set_creator_work_selection(job.id, CreatorWorkDecision.SKIPPED, ordinals=[1])
    with pytest.raises(Exception, match="清单不完整"):
        service.confirm_creator_import(job.id)
    completed = service.confirm_creator_import(job.id, accept_partial=True)
    assert completed.status == JobStatus.COMPLETED


@pytest.mark.asyncio
async def test_empty_partial_inventory_does_not_claim_no_new_works(creator_service) -> None:
    service, adapter, _ = creator_service
    adapter.inventory_result = inventory_result(complete=False)
    job = service.capture_douyin_creator("https://www.douyin.com/user/example-sec-uid")
    result = await service.process_claimed_job(service.database.claim_next_job())
    assert result.status == JobStatus.NEEDS_SELECTION
    with pytest.raises(Exception, match="清单不完整"):
        service.confirm_creator_import(job.id)
    assert service.confirm_creator_import(job.id, accept_partial=True).status == JobStatus.COMPLETED


async def test_retry_manual_import_after_document_failure_has_one_parent(
    creator_service, monkeypatch,
):
    service, adapter, _ = creator_service
    inventory = service.capture_douyin_creator(adapter.inventory_result.profile.canonical_url)
    ready = await service.process_claimed_job(service.database.claim_next_job())
    creator_id = ready.result["creator_id"]
    work_id = adapter.inventory_result.works[0].work_id
    service.set_creator_work_selection(inventory.id, CreatorWorkDecision.SKIPPED)
    service.confirm_creator_import(inventory.id)
    directory = service.config.vault_path / service.database.get_creator(creator_id).folder_path
    original = {path: path.read_bytes() for path in directory.rglob("*.md")}
    before = {job.id for job in service.database.list_jobs()}
    write = service.vault.write_creator

    def fail_after_write(*args, **kwargs):
        write(*args, **kwargs)
        raise OSError("博主文档写入中断")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(service.vault, "write_creator", fail_after_write)
        with pytest.raises(OSError, match="博主文档写入中断"):
            service.import_creator_works(creator_id, [work_id])
    after_failure = {path: path.read_bytes() for path in directory.rglob("*.md")}
    retried = service.import_creator_works(creator_id, [work_id])
    new_jobs = [job for job in service.database.list_jobs() if job.id not in before]
    assert [job.id for job in new_jobs if job.kind == "creator_import"] == [retried.id]
    [child] = [job for job in new_jobs if job.kind == "capture"]
    assert retried.result["child_job_ids"] == [child.id]
    assert child.artifacts["creator_context"]["parent_job_id"] == retried.id
    assert after_failure == original
    _, works = service.vault.load_creators()[0]
    assert next(work for work in works if work.work_id == work_id).last_job_id == child.id


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicting_job", [False, True])
async def test_manual_creator_import_failure_leaves_no_parent_or_selection(
    creator_service, conflicting_job,
) -> None:
    service, adapter, _ = creator_service
    inventory = service.capture_douyin_creator(adapter.inventory_result.profile.canonical_url)
    ready = await service.process_claimed_job(service.database.claim_next_job())
    creator_id = ready.result["creator_id"]
    work_ids = [work.work_id for work in adapter.inventory_result.works]
    service.set_creator_work_selection(inventory.id, CreatorWorkDecision.SKIPPED, work_ids=work_ids)
    service.confirm_creator_import(inventory.id)

    selected_ids = [work_ids[0], "missing-work"]
    expected_error = "creator work not found"
    retention = RetentionPolicy.TEMPORARY
    if conflicting_job:
        retention = RetentionPolicy.KEEP
        work = adapter.inventory_result.works[-1]
        service.capture_douyin(work.canonical_url, options=CaptureOptions(retention=retention))
        selected_ids = work_ids
        expected_error = "已有不同处理选项的活动任务"
    before = service.database.list_jobs()

    with pytest.raises(JobStateError, match=expected_error):
        service.import_creator_works(creator_id, selected_ids)

    assert service.database.list_jobs() == before
    assert {work.decision for work in service.database.list_creator_works(creator_id)} == {
        CreatorWorkDecision.SKIPPED,
    }
    imported = service.import_creator_works(
        creator_id, [*work_ids, work_ids[0]], retention=retention,
    )
    assert imported.status == JobStatus.MONITORING
    assert imported.result["selection"]["total"] == len(work_ids)
    assert len(imported.result["child_job_ids"]) == len(work_ids)


@pytest.mark.asyncio
async def test_direct_capture_of_known_creator_uses_creator_folder(creator_service) -> None:
    service, _, _ = creator_service
    initial = service.capture_douyin_creator("https://www.douyin.com/user/example-sec-uid")
    inventoried = await service.process_claimed_job(service.database.claim_next_job())
    service.set_creator_work_selection(initial.id, CreatorWorkDecision.SKIPPED, ordinals=[1, 2])
    service.confirm_creator_import(initial.id)
    creator = service.database.get_creator(inventoried.result["creator_id"])

    service.downloader = CreatorAwareDownloader(creator.sec_uid)
    work_id = "7677999999999999999"
    service.capture_douyin(f"https://www.douyin.com/video/{work_id}")
    completed = await service.process_claimed_job(service.database.claim_next_job())
    if completed.status == JobStatus.AWAITING_AGENT_ANALYSIS:
        completed = await complete_gateway_job(service, completed.id)

    assert completed.status == JobStatus.COMPLETED
    entry = service.database.get_entry(completed.result["entry_id"])
    assert entry.source_path.startswith(f"{creator.folder_path}/sources/")
    assert not (service.config.vault_path / "raw" / "assets" / work_id).exists()
    work = service.database.get_creator_work(creator.id, work_id)
    assert work.decision == CreatorWorkDecision.IMPORTED


@pytest.mark.asyncio
async def test_late_creator_selection_keeps_confirmed_child_jobs(
    creator_service, monkeypatch
) -> None:
    """A selection that overlaps confirmation must not erase the parent's child jobs."""
    from douyin_wiki.web_operation import WebOperationService
    from douyin_wiki.webapp.app import create_app
    from tests.support.web import local_client

    service, _, _ = creator_service
    parent = service.capture_douyin_creator("https://www.douyin.com/user/example-sec-uid")
    await service.process_claimed_job(service.database.claim_next_job())
    service.set_creator_work_selection(parent.id, CreatorWorkDecision.SELECTED, ordinals=[1, 2])
    second_id = service.get_creator_inventory(parent.id)["items"][1]["work"]["work_id"]

    entered = threading.Event()
    release = threading.Event()
    original_update = service.database.update_job
    selection_thread = {}

    def update_job(job_id, **kwargs):
        result = kwargs.get("result")
        if (
            threading.current_thread() is selection_thread.get("thread")
            and isinstance(result, dict)
            and "selection" in result
            and "child_job_ids" not in result
        ):
            entered.set()
            assert release.wait(20), "确认没有在选择写回前完成"
        return original_update(job_id, **kwargs)

    monkeypatch.setattr(service.database, "update_job", update_job)
    outcome: dict[str, object] = {}

    def select() -> None:
        try:
            outcome["selection"] = service.set_creator_work_selection(
                parent.id, CreatorWorkDecision.SKIPPED, ordinals=[2]
            )
        except JobStateError as exc:
            outcome["error"] = exc

    worker = threading.Thread(target=select, name="creator-selection")
    selection_thread["thread"] = worker
    worker.start()
    paused = entered.wait(2)
    if paused:
        confirmed = service.confirm_creator_import(parent.id)
        release.set()
    else:
        worker.join(20)
        confirmed = service.confirm_creator_import(parent.id)
    worker.join(20)
    assert not worker.is_alive()
    if "error" in outcome:
        assert isinstance(outcome["error"], JobStateError)

    confirmed_ids = list(confirmed.result["child_job_ids"])
    assert confirmed_ids
    final = service.database.get_job(parent.id)
    assert list(final.result.get("child_job_ids") or []) == confirmed_ids
    with service.database.connect() as conn:
        linked = [
            row[0]
            for row in conn.execute(
                "SELECT child_job_id FROM creator_run_items "
                "WHERE job_id=? AND child_job_id IS NOT NULL",
                (parent.id,),
            )
        ]
    assert set(linked) == set(confirmed_ids)
    service.refresh_creator_parent(parent.id)
    refreshed = service.database.get_job(parent.id)
    assert refreshed.status == JobStatus.MONITORING
    assert list(refreshed.result.get("child_job_ids") or []) == confirmed_ids
    detail = WebOperationService(service).get_job(parent.id)
    assert [child["id"] for child in detail["children"]] == confirmed_ids

    app = create_app(
        service.config,
        config_path=service.config.vault_path / "unused-config.toml",
        service=service,
        start_watcher=False,
    )
    with local_client(app) as client:
        denied = client.post(
            f"/api/creator-imports/{parent.id}/selection",
            json={"decision": "skipped", "work_ids": [second_id]},
        )
        assert denied.status_code == 409
        listed = client.get(f"/api/jobs/{parent.id}").json()
    assert [child["id"] for child in listed["children"]] == confirmed_ids
