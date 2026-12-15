from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .errors import (
    FeatureDisabledError,
    JobStateError,
    ReviewConflictError,
    SourceConflictError,
)
from .models import (
    CaptureOptions,
    CaptureRequest,
    EntryRecord,
    InspirationInput,
    ReminderCandidate,
    ResearchTopic,
    RetentionPolicy,
    SourceKind,
    SourceRevision,
    TopicArtifact,
    TopicArtifactKind,
    TopicNoteType,
)
from .time_utils import utc_now
from .topic_changes import SourceRows, compare_sources, fingerprint, quote_fingerprints, revision_id


def _note_payload(note: TopicArtifact) -> dict[str, Any]:
    # The comparison fingerprints belong to storage, not every Agent and list response.
    return note.model_dump(mode="json", exclude={
        "source_revisions": {
            "__all__": {
                "material_hash", "analysis_hash", "actions_hash", "quote_hashes",
                "quote_context_hashes",
            },
        },
    })


def _select_review(
    notes: list[TopicArtifact], baseline_id: str | None = None,
) -> TopicArtifact | None:
    """Select only from this topic's newest-first history. Never persist the selection."""
    for note in notes:
        if (note.user_authored and note.note_type == "review"
                and (baseline_id is None or note.id == baseline_id)):
            return note
    if baseline_id is not None:
        raise ValueError("请选择当前专题中的正式复盘")
    return None


class EntriesMixin:
    def add_inspiration(self, entry_id: str, inspiration: InspirationInput) -> EntryRecord:
        with self.vault.entry_operations_locked():
            return self.add_inspiration_locked(entry_id, inspiration)

    def add_inspiration_locked(self, entry_id: str, inspiration: InspirationInput) -> EntryRecord:
        entry = self.database.get_entry(entry_id)
        if inspiration in entry.inspirations:
            return entry
        entry = entry.model_copy(
            update={
                "inspirations": [*entry.inspirations, inspiration],
                "updated_at": utc_now(),
            }
        )
        data = self.database.get_entry_data(entry_id)
        data.pop("purposes", None)
        data["inspirations"] = [item.model_dump(mode="json") for item in entry.inspirations]
        chunks, relations, reminders = self.prepare_entry_bundle(entry, data)
        self.persist_entry_documents_and_bundle(
            entry,
            data,
            chunks,
            relations,
            reminders,
            action="inspiration",
            log_summary=inspiration.text,
            commit_message=f"inspiration: {entry.video_id} {entry.title}",
        )
        return self.database.get_entry(entry_id)

    def add_purpose(self, entry_id: str, purpose: InspirationInput) -> EntryRecord:
        """Deprecated compatibility alias; use add_inspiration."""
        return self.add_inspiration(entry_id, purpose)

    def set_entry_favorite(self, entry_id: str, favorite: bool) -> dict[str, Any]:
        with self.vault.entry_operations_locked():
            entry = self.database.get_entry(entry_id)
            data = self.database.get_entry_data(entry_id)
            source_kind = data.get("metadata", {}).get("source_kind", SourceKind.VIDEO.value)
            now = utc_now()
            if favorite or source_kind == SourceKind.IMAGE_NOTE.value:
                retention = RetentionPolicy.KEEP
                expires_at = None
            else:
                retention = RetentionPolicy.TEMPORARY
                expires_at = now + timedelta(days=self.config.media.retention_days)
            updated = entry.model_copy(
                update={
                    "favorite": favorite,
                    "retention": retention,
                    "media_expires_at": expires_at,
                    "updated_at": now,
                }
            )
            changed: list[Path] = []

            def publish() -> None:
                changed.extend(
                    self.write_entry_documents(
                        updated,
                        data,
                        action="favorite",
                        log_summary="收藏资料" if favorite else "取消收藏",
                        commit_message=None,
                    ) or []
                )

            with self.vault.entry_publication() as publication_id:
                persisted = self.database.upsert_entry(
                    updated, data, publish_documents=publish, publication_id=publication_id,
                )
            self.commit_vault(
                changed,
                f"favorite: {entry.video_id} {entry.title}"
                if favorite else f"unfavorite: {entry.video_id} {entry.title}",
            )
            restore_job = None
            if (
                favorite
                and source_kind == SourceKind.VIDEO.value
                and persisted.media_status == "removed"
            ):
                restore_job = self.database.get_or_create_active_job(
                    CaptureRequest(
                        share_text=persisted.original_url,
                        options=CaptureOptions(retention=RetentionPolicy.KEEP),
                    ),
                    kind="media_restore",
                    artifacts={"entry_id": persisted.id},
                    match_artifact="entry_id",
                )
            return {"entry": persisted, "restore_job": restore_job}

    def search_knowledge(
        self,
        query: str,
        *,
        include_stale: bool = False,
        limit: int = 10,
        entry_ids: list[str] | None = None,
        scope_cosine_floor: bool = True,
    ):
        return self.searcher.search(
            query,
            include_stale=include_stale,
            limit=limit,
            entry_ids=entry_ids,
            scope_cosine_floor=scope_cosine_floor,
        )

    def topic_revision(
        self, entries: list[tuple[EntryRecord, bool]],
    ) -> tuple[str, list[SourceRevision]]:
        rows, revisions = self._topic_material([e.id for e, enabled in entries if enabled])
        by_id = {r.entry_id: r for r in revisions}
        return revision_id(revisions, rows), [
            by_id[e.id] if enabled else SourceRevision(
                entry_id=e.id, updated_at=e.updated_at, enabled=False,
            )
            for e, enabled in entries
        ]

    def _topic_material(self, ids: list[str]) -> tuple[SourceRows, list[SourceRevision]]:
        with self.database.connect() as conn:
            rows = self.database.search_entries(conn, ids)
        return rows, [fingerprint(*rows[entry_id]) for entry_id in ids]

    def refresh_topic(self, topic_id: str) -> ResearchTopic:
        with self.vault.entry_operations_locked():
            return self._topic_snapshot_locked(topic_id)[0]

    def _topic_snapshot_locked(
        self, topic_id: str,
    ) -> tuple[ResearchTopic, SourceRows, list[SourceRevision]]:
        topic = self.database.get_topic(topic_id)
        rows, revisions = self._topic_material([s.entry_id for s in topic.sources if s.enabled])
        revision = revision_id(revisions, rows)
        if revision != topic.source_revision:
            with self._topic_source_publication_locked(topic_id) as conn:
                topic = self.database.update_topic_revision(
                    topic_id, source_revision=revision,
                    source_versions={r.entry_id: r.updated_at.isoformat() for r in revisions},
                    conn=conn,
                )
        return topic, rows, revisions

    @contextmanager
    def _topic_source_publication_locked(self, topic_id: str) -> Iterator[sqlite3.Connection]:
        """Publish the selection and both indexes before committing its SQLite receipt."""
        with self.vault.locked():
            with (
                self.vault.entry_publication() as receipt,
                self.database.topic_publication(receipt) as conn,
            ):
                yield conn
                changed = self._write_topic_locked(topic_id, conn=conn)
            self.commit_vault(changed, f"docs: update topic {topic_id}")

    def persist_topic(
        self, topic: ResearchTopic, *, artifact: TopicArtifact | None = None
    ) -> list[Path]:
        with self.vault.entry_operations_locked(), self.vault.locked():
            changed = self._write_topic_locked(topic.id, artifact=artifact)
            self.commit_vault(changed, f"docs: update topic {topic.id}")
        return changed

    def _write_topic_locked(
        self, topic_id: str, *, artifact: TopicArtifact | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> list[Path]:
        topic = self.database.get_topic(topic_id, conn=conn)
        entries = {
            source.entry_id: self.database.get_entry(source.entry_id)
            for source in topic.sources
        }
        topics = self.database.list_topics(conn=conn)
        changed: list[Path] = []

        def publish_documents(artifacts: list[TopicArtifact]) -> list[TopicArtifact]:
            preserved = {
                note.id for note in artifacts
                if note.user_authored and (artifact is None or note.id != artifact.id)
            }
            # Only newly created files receive a digest. Existing files retain
            # their original request digest even after a handwritten edit.
            request_hashes = {
                note.id: hashlib.sha256(note.content_markdown.encode()).hexdigest()
                for note in artifacts
                if note.user_authored and re.fullmatch(r"note-[0-9a-f]{32}", note.id)
            }
            changed.extend(self.vault.write_topic(
                topic, artifacts, entries, request_hashes=request_hashes,
                preserve_note_ids=preserved,
            ))
            changed.append(self.vault.write_topics_index(topics))
            # Read the editor's version after publishing the managed files.
            edits = []
            for note in artifacts:
                if note.id in preserved:
                    content, _ = self.vault.read_topic_note(note)
                    if content != note.content_markdown:
                        edits.append(note.model_copy(update={"content_markdown": content}))
            return edits

        if artifact is None:
            notes = self.database.list_topic_artifacts(topic_id, conn=conn)
            for edited in publish_documents(notes):
                self.database.save_topic_artifact(edited, conn=conn)
        else:
            with self.vault.recoverable_writes("topic_note", artifact.id):
                self.database.save_topic_artifact(artifact, publish_documents=publish_documents)
        return changed

    def create_topic(
        self,
        title: str,
        entry_ids: list[str],
        *,
        goal: str = "",
        instructions: str = "",
        report_date: date | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        with self.vault.entry_operations_locked():
            topic_id = f"topic-{uuid.uuid4().hex[:12]}"
            digest = None
            if request_id is not None:
                if not request_id.strip() or len(request_id) > 200:
                    raise ValueError("创建专题的 request_id 须为 1 至 200 个字符")
                topic_id = "topic-" + hashlib.sha256(request_id.encode()).hexdigest()[:32]
                payload = json.dumps([
                    title, entry_ids, goal, instructions,
                    report_date.isoformat() if report_date else None,
                ])
                digest = hashlib.sha256(payload.encode()).hexdigest()
                try:
                    saved = self.database.get_topic(topic_id)
                except KeyError:
                    if any(item["topic_id"] == topic_id for item in self.list_trashed_topics()):
                        raise ValueError("该请求创建的专题已移入废纸篓，请先恢复专题") from None
                else:
                    if saved.creation_digest != digest:
                        raise ValueError("此 request_id 已用于不同的创建专题请求")
                    # A retry must not replay an old selection over newer edits.
                    return self.get_topic(topic_id)
            if report_date is not None:
                self.daily_reports.validate_topic_selection(report_date, entry_ids)
            return self._create_topic_locked(
                title, entry_ids, goal=goal, instructions=instructions,
                topic_id=topic_id, creation_digest=digest,
            )

    def _create_topic_locked(
        self,
        title: str,
        entry_ids: list[str],
        *,
        goal: str,
        instructions: str,
        topic_id: str,
        creation_digest: str | None,
    ) -> dict[str, Any]:
        normalized_title = title.strip()
        if not normalized_title:
            raise ValueError("专题标题不能为空")
        unique_ids = list(dict.fromkeys(value.strip() for value in entry_ids if value.strip()))
        if not unique_ids:
            raise ValueError("请至少选择一篇文章作为专题来源")
        entries = [self.database.get_entry(entry_id) for entry_id in unique_ids]
        revision, _ = self.topic_revision([(entry, True) for entry in entries])
        with self._topic_source_publication_locked(topic_id) as conn:
            self.database.create_topic(
                topic_id=topic_id,
                creation_digest=creation_digest,
                title=normalized_title[:200],
                goal=goal.strip()[:4000],
                instructions=instructions.strip()[:8000],
                source_revision=revision,
                conn=conn,
            )
            self.database.set_topic_sources(
                topic_id,
                [(entry.id, True, entry.updated_at.isoformat()) for entry in entries],
                source_revision=revision,
                conn=conn,
            )
        return self.get_topic(topic_id)

    def get_topic(self, topic_id: str, *, baseline_id: str | None = None) -> dict[str, Any]:
        return self._topic_payload(topic_id, include_changes=True, baseline_id=baseline_id)

    def _topic_payload(
        self, topic_id: str, *, include_changes: bool, baseline_id: str | None = None,
    ) -> dict[str, Any]:
        with self.vault.entry_operations_locked():
            topic, rows, revisions = self._topic_snapshot_locked(topic_id)
            artifacts = self.database.list_topic_artifacts(topic_id)
        result = {
            "topic": topic.model_dump(mode="json", exclude={"creation_digest"}),
            "artifacts": [_note_payload(artifact) for artifact in artifacts],
        }
        if include_changes:
            note = _select_review(artifacts, baseline_id)
            result["changes"] = compare_sources(rows, revisions, note)
        return result

    def list_topics(self) -> list[dict[str, Any]]:
        return [
            self._topic_payload(topic.id, include_changes=False)
            for topic in self.database.list_topics()
        ]

    def set_topic_sources(
        self,
        topic_id: str,
        sources: list[dict[str, Any]],
        *,
        report_date: date | None = None,
    ) -> dict[str, Any]:
        with self.vault.entry_operations_locked():
            if report_date is not None:
                ids = list(dict.fromkeys(str(s.get("entry_id") or "") for s in sources))
                self.daily_reports.validate_topic_selection(report_date, ids)
                topic = self.database.get_topic(topic_id)
                current = topic.sources
                known = {s.entry_id: s.enabled for s in current}
                if any(not s.get("enabled", True) for s in sources) or any(
                    not known.get(entry_id, True) for entry_id in ids
                ):
                    raise ValueError("日报只能追加来源。请在专题中手动启用已停用的作品")
                additions = [{"entry_id": i} for i in ids if i not in known]
                if not additions:
                    if not self.vault.topic_sources_match(topic):
                        # Repair an old, already committed selection without changing its version.
                        with self._topic_source_publication_locked(topic_id):
                            pass
                    return self.get_topic(topic_id)
                sources = [s.model_dump() for s in current] + additions
            return self._set_topic_sources_locked(topic_id, sources)

    def _set_topic_sources_locked(
        self,
        topic_id: str,
        sources: list[dict[str, Any]],
    ) -> dict[str, Any]:
        ordered: list[tuple[EntryRecord, bool]] = []
        seen: set[str] = set()
        for source in sources:
            entry_id = str(source.get("entry_id") or "").strip()
            if not entry_id or entry_id in seen:
                if entry_id in seen:
                    raise ValueError("专题来源不能重复")
                raise ValueError("专题来源缺少文章 ID")
            seen.add(entry_id)
            ordered.append((self.database.get_entry(entry_id), bool(source.get("enabled", True))))
        if not ordered:
            raise ValueError("专题必须保留至少一篇来源")
        revision, _ = self.topic_revision(ordered)
        with self._topic_source_publication_locked(topic_id) as conn:
            self.database.set_topic_sources(
                topic_id,
                [(entry.id, enabled, entry.updated_at.isoformat()) for entry, enabled in ordered],
                source_revision=revision,
                conn=conn,
            )
        return self.get_topic(topic_id)

    def search_topic(
        self,
        topic_id: str,
        query: str,
        *,
        include_stale: bool = False,
        limit: int = 10,
    ):
        self.refresh_topic(topic_id)
        return self.searcher.search(
            query, topic_id=topic_id, include_stale=include_stale, limit=limit,
        )


    async def generate_topic_artifact(
        self, topic_id: str, kind: TopicArtifactKind, *, provider: Any | None = None,
    ) -> dict[str, Any]:
        raise FeatureDisabledError("专题自动生成已停用")

    def save_topic_note(
        self,
        topic_id: str,
        content: str,
        *,
        title: str = "专题笔记",
        confirmed: bool = False,
        request_id: str | None = None,
        expected_revision: str | None = None,
        note_type: TopicNoteType = "review",
        open_questions: list[str] | None = None,
        expected_review_id: str | None = None,
    ) -> dict[str, Any]:
        if not confirmed:
            raise ValueError("保存专题笔记前需要用户明确确认")
        if not content.strip():
            raise ValueError("专题笔记不能为空")
        if note_type not in ("review", "memo"):
            raise ValueError("专题笔记类型须为 review 或 memo")
        if note_type != "review" and expected_review_id is not None:
            raise ValueError("只有正式复盘可以校验上次复盘编号")
        if open_questions is not None:
            if note_type != "review":
                raise ValueError("只有正式复盘可以更新待查问题")
            if not isinstance(open_questions, list) or not all(
                isinstance(question, str) and question.strip() for question in open_questions
            ):
                raise ValueError("待查问题须为非空文字列表，传空列表可清空")
            open_questions = [question.strip() for question in open_questions]
        title = title.strip()[:200] or "专题笔记"
        if request_id is not None:
            if not request_id.strip() or len(request_id) > 200:
                raise ValueError("专题笔记的 request_id 须为 1 至 200 个字符")
            payload = json.dumps([topic_id, request_id], ensure_ascii=False).encode()
            note_id = f"note-{hashlib.sha256(payload).hexdigest()[:32]}"
        else:
            note_id = f"note-{uuid.uuid4().hex[:12]}"
        with self.vault.entry_operations_locked():
            if request_id is not None:
                try:
                    saved = self.database.get_topic_artifact(note_id)
                except KeyError:
                    pass
                else:
                    _, digest = self.vault.read_topic_note(saved)
                    matches = (hashlib.sha256(content.encode()).hexdigest() == digest
                               if digest else saved.content_markdown == content)
                    if (saved.title != title or not matches or saved.note_type != note_type
                            or (open_questions is not None
                                and saved.open_questions != open_questions)):
                        raise ValueError("此 request_id 已用于不同的专题笔记")
                    return _note_payload(saved)
            return self._save_topic_note_locked(
                topic_id, content, title, note_id, expected_revision, note_type, open_questions,
                expected_review_id,
            )

    def _save_topic_note_locked(
        self, topic_id: str, literal: str, title: str, note_id: str, expected_revision: str | None,
        note_type: TopicNoteType, open_questions: list[str] | None,
        expected_review_id: str | None,
    ) -> dict[str, Any]:
        topic, rows, revisions = self._topic_snapshot_locked(topic_id)
        if expected_revision is not None and topic.source_revision != expected_revision:
            raise ValueError("专题来源已变化，请重新核对后再保存")
        if note_type == "review":
            if not revisions:
                raise ValueError("当前专题没有启用的来源")
            previous = _select_review(self.database.list_topic_artifacts(topic_id))
            latest_id = previous.id if previous else ""
            questions = previous.open_questions if previous else []
            if expected_review_id is not None and expected_review_id != latest_id:
                raise ReviewConflictError(latest_id, questions)
            if open_questions is None:
                open_questions = questions
            for item in revisions:
                item.quote_hashes, item.quote_context_hashes = quote_fingerprints(
                    rows[item.entry_id][1]
                )
        now = utc_now()
        artifact = TopicArtifact(
            id=note_id,
            topic_id=topic_id,
            kind="note",
            note_type=note_type,
            open_questions=open_questions or [],
            title=title,
            content_markdown=literal,
            source_revision=topic.source_revision,
            source_revisions=revisions,
            prompt_version="user-note-v1",
            user_authored=True,
            created_at=now,
            updated_at=now,
        )
        self.persist_topic(topic, artifact=artifact)
        return _note_payload(artifact)

    def get_entry(self, entry_id: str, *, include_documents: bool = False) -> dict[str, Any]:
        if include_documents:
            with self.vault.entry_operations_locked():
                return self._read_entry(entry_id, include_documents=True)
        return self._read_entry(entry_id, include_documents=False)

    def _read_entry(self, entry_id: str, *, include_documents: bool) -> dict[str, Any]:
        entry = self.database.get_entry(entry_id)
        entry_data = self.database.get_entry_data(entry_id)
        result: dict[str, Any] = {
            "entry": entry.model_dump(mode="json"),
            "data": entry_data,
            "relations": self.database.get_relations(entry_id),
        }
        if include_documents:
            raw_path = self.config.vault_path / entry.raw_path
            source_path = self.config.vault_path / entry.source_path
            result["raw_markdown"] = (
                raw_path.read_text(encoding="utf-8") if raw_path.exists() else None
            )
            result["source_markdown"] = (
                source_path.read_text(encoding="utf-8") if source_path.exists() else None
            )
            creator_folder = str(entry_data.get("creator", {}).get("folder_path") or "")
            machine_path = self.config.vault_path / (
                Path(creator_folder) / ".data" / "sources" / f"{entry.video_id}.md"
                if creator_folder
                else Path("wiki") / ".data" / "sources" / f"{entry.video_id}.md"
            )
            result["machine_markdown"] = (
                machine_path.read_text(encoding="utf-8") if machine_path.exists() else None
            )
        return result

    def migrate_inspiration_vocabulary(self) -> dict[str, Any]:
        migrated_entries = self.database.migrate_inspiration_vocabulary()
        changed_paths: list[Path] = []
        with self.vault.locked():
            changed_paths.extend(self.vault.migrate_inspiration_vocabulary())
            for entry in self.database.list_entries():
                data = self.database.get_entry_data(entry.id)
                self.indexer.index_entry(entry, data)
                changed_paths.append(self.vault.refresh_source(entry, data))
            changed_paths = list(dict.fromkeys(changed_paths))
            if changed_paths:
                log = self.vault.append_log(
                    "vocabulary",
                    "用途更名为灵感",
                    "更新用户可见字段名，保留原始内容和旧接口兼容",
                    changed_paths,
                )
                changed_paths.append(log)
                self.vault.commit(changed_paths, "schema: rename purpose to inspiration")
        return {
            "status": "migrated",
            "entries": migrated_entries,
            "changed_files": [
                str(path.relative_to(self.config.vault_path)) for path in changed_paths
            ],
        }

    def remove_external_validation(self) -> dict[str, Any]:
        report = self.database.remove_external_validation()
        changed_paths: list[Path] = []
        with self.vault.locked():
            changed_paths.extend(self.vault.remove_external_validation_labels())
            for entry in self.database.list_entries():
                data = self.database.get_entry_data(entry.id)
                changed_paths.append(self.vault.refresh_source(entry, data))
            changed_paths = list(dict.fromkeys(changed_paths))
            if changed_paths:
                log = self.vault.append_log(
                    "schema",
                    "移除第三方核验流程",
                    "保留关键主张、视频原话和时间戳；移除核验状态与外部来源",
                    changed_paths,
                )
                changed_paths.append(log)
                self.vault.commit(changed_paths, "schema: remove external validation")
        return {
            "status": "removed",
            **report,
            "changed_files": [
                str(path.relative_to(self.config.vault_path)) for path in changed_paths
            ],
        }

    def confirm_reminder(
        self,
        entry_id: str,
        reminder_id: str,
        *,
        due_at: str | None = None,
        title: str | None = None,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        if not confirmed:
            raise JobStateError("创建系统提醒前必须传入 confirmed=true，表示用户已明确确认")
        with self.vault.entry_operations_locked(blocking=False) as acquired:
            if acquired:
                return self._confirm_reminder_locked(
                    entry_id, reminder_id, due_at=due_at, title=title
                )
            candidate, status, system_id = self.database.get_reminder(entry_id, reminder_id)
            if status == "creating":
                return {
                    "status": status,
                    "system_id": system_id,
                    "candidate": candidate.model_dump(mode="json"),
                }
        with self.vault.entry_operations_locked():
            return self._confirm_reminder_locked(
                entry_id, reminder_id, due_at=due_at, title=title
            )

    def _confirm_reminder_locked(
        self,
        entry_id: str,
        reminder_id: str,
        *,
        due_at: str | None,
        title: str | None,
    ) -> dict[str, Any]:
        entry = self.database.get_entry(entry_id)
        candidate, status, system_id = self.database.get_reminder(entry_id, reminder_id)
        if status == "created":
            warning = self._sync_reminder_documents(entry_id)
            return {
                "status": status,
                "system_id": system_id,
                "candidate": candidate.model_dump(mode="json"),
                **({"warning": warning} if warning else {}),
            }
        candidate_data = candidate.model_dump(mode="python")
        if due_at:
            candidate_data["due_at"] = due_at
            candidate_data["needs_clarification"] = False
        if title:
            candidate_data["title"] = title
        candidate = ReminderCandidate.model_validate(candidate_data)
        if not self.database.claim_reminder_creation(entry_id, reminder_id, candidate):
            candidate, status, system_id = self.database.get_reminder(entry_id, reminder_id)
            return {
                "status": status,
                "system_id": system_id,
                "candidate": candidate.model_dump(mode="json"),
            }
        try:
            created_id = self.reminders.create(
                candidate,
                source_url=entry.original_url,
                idempotency_key=f"{entry_id}:{candidate.id}",
            )
        except Exception:
            self.database.release_reminder_creation(entry_id, reminder_id)
            raise
        self.database.mark_reminder_created(entry_id, reminder_id, created_id)
        warning = self._sync_reminder_documents(entry_id)
        return {
            "status": "created",
            "system_id": created_id,
            "candidate": candidate.model_dump(mode="json"),
            **({"warning": warning} if warning else {}),
        }

    def _sync_reminder_documents(self, entry_id: str) -> str | None:
        with self.vault.entry_operations_locked(), self.vault.locked():
            entry = self.database.get_entry(entry_id)
            data = self.database.get_entry_data(entry_id)
            try:
                written = self.vault.write_entry(entry, data)
            except SourceConflictError as exc:
                return f"提醒已创建，但资料页未更新。{exc}"
            commit_failed = (
                bool(written.changed_paths)
                and (self.config.vault_path / ".git").exists()
                and not self.vault.commit(
                    written.changed_paths, f"reminder: record state for {entry.video_id}"
                )
            )
            if commit_failed:
                return "提醒已创建并保存，但 Git 提交失败；后续维护会再次提交"
        return None
