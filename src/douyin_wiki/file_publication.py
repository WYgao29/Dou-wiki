"""Recover file changes interrupted before or after their SQLite commit."""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import shutil
import uuid
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field
from send2trash import send2trash

from .daily_report_file import _install as install_exclusive
from .source_document import transfer_annotations

if TYPE_CHECKING:
    from .vault import VaultWriter

PublicationKind = Literal["media_restore", "topic_note", "entry"]
logger = logging.getLogger(__name__)


class _FileChange(BaseModel):
    original: str | None
    check_contents: bool = True
    source: bool = False
    replacements: list[str | None] = Field(default_factory=list)


class _Intent(BaseModel):
    kind: PublicationKind
    record_id: str
    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    files: dict[str, _FileChange | bool] = Field(default_factory=dict)
    removals: list[str] = Field(default_factory=list)


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _copy(source: Path, target: Path, *, link: bool) -> None:
    if link:
        try:
            os.link(source, target)
        except OSError as exc:
            if exc.errno not in {errno.EXDEV, errno.ENOTSUP, errno.EPERM, errno.EMLINK}:
                raise
        else:
            return
    shutil.copy2(source, target)
    with target.open("rb") as handle:
        os.fsync(handle.fileno())


def _file_version(path: Path, *, check_contents: bool) -> str | None:
    try:
        if check_contents:
            with path.open("rb") as handle:
                return hashlib.file_digest(handle, "sha256").hexdigest()
        info = path.stat()
        return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"
    except (FileNotFoundError, NotADirectoryError):
        return None


class FilePublication:
    """One publication per Vault, serialized by its entry operation lock."""

    def __init__(self, vault: VaultWriter) -> None:
        self.vault = vault
        self.directory = vault.vault_path / ".douyin-wiki" / "file-publication"
        self.manifest = self.directory / "intent.json"
        self._expected_sources: dict[Path, str | None] = {}
        self._trash = send2trash

    def pending(self) -> bool:
        return self.directory.exists() or self.directory.is_symlink()

    def begin(self, kind: PublicationKind, record_id: str) -> None:
        self.vault._reject_vault_symlinks(self.manifest, field="file_publication")
        if self.manifest.exists():
            raise RuntimeError("知识库有尚未恢复的文件写入")
        self.directory.mkdir(parents=True, exist_ok=True)
        self.intent = _Intent(kind=kind, record_id=record_id)
        self._write_intent()
        _sync_directory(self.directory.parent)

    def _write_intent(self) -> None:
        temporary = self.manifest.with_suffix(".tmp")
        self.vault._reject_vault_symlinks(temporary, field="file_publication")
        with temporary.open("wb") as handle:
            handle.write(self.intent.model_dump_json().encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(self.manifest)
        _sync_directory(self.directory)

    def _paths(self, intent: _Intent, relative: str) -> tuple[Path, Path, Path]:
        path = Path(relative)
        if (
            not path.parts or path.is_absolute() or ".." in path.parts
            or path.parts[0].casefold() == ".douyin-wiki" or "\\" in relative or "\x00" in relative
        ):
            raise ValueError("文件恢复路径须指向知识库文件")
        target = self.vault.vault_path / path
        key = hashlib.sha256(os.fsencode(path)).hexdigest()
        backup = self.directory / key
        staged = target.with_name(f".dw-publish-{intent.id.hex}-{key[:12]}")
        self.vault._reject_vault_symlinks(backup, field="file_publication")
        return target, backup, staged

    def _relative(self, path: Path) -> str:
        return path.absolute().relative_to(self.vault.vault_path.absolute()).as_posix()

    def expect_source(self, path: Path, original: bytes | None) -> None:
        self._expected_sources[path] = (
            hashlib.sha256(original).hexdigest() if original is not None else None
        )

    def remember(self, path: Path, *, media: bool = False) -> Path:
        relative = self._relative(path)
        target, backup, staged = self._paths(self.intent, relative)
        self.vault._reject_vault_symlinks(target, field="file_publication")
        self.vault._reject_vault_symlinks(staged, field="file_publication")
        if relative not in self.intent.files:
            original = None
            if target.exists():
                if not target.is_file():
                    raise IsADirectoryError(f"目标路径是目录：{target}")
                _copy(target, backup, link=media)
                # Media can be large. The stat of its original inode survives our hard link.
                original = _file_version(target if media else backup, check_contents=not media)
            self.intent.files[relative] = _FileChange(original=original, check_contents=not media)
            self._write_intent()
        return staged

    def replace(self, target: Path, staged: Path | None) -> None:
        """Record a fully prepared file before it is installed at the live path."""
        relative = self._relative(target)
        change = self.intent.files[relative]
        assert isinstance(change, _FileChange)
        replacement = None
        if staged is not None:
            replacement = _file_version(staged, check_contents=change.check_contents)
            if replacement is None:
                raise FileNotFoundError(staged)
        held = None
        if target in self._expected_sources:
            assert staged is not None
            if change.original != self._expected_sources[target]:
                raise FileExistsError(target)
            _, backup, _ = self._paths(self.intent, relative)
            output = backup.with_suffix(".output")
            held = backup.with_suffix(".held")
            for path in (output, held):
                self.vault._reject_vault_symlinks(path, field="source_publication")
            _copy(staged, output, link=False)
            change.source = True
        if replacement not in change.replacements:
            change.replacements.append(replacement)
            self._write_intent()
        if staged is None:
            target.unlink()
        elif held is not None:
            # Keep the actual displaced file. An editor can save after the initial
            # read, or recreate the name between this move and the exclusive install.
            if change.original is not None:
                target.rename(held)
                if _file_version(held, check_contents=True) != change.original:
                    raise FileExistsError(target)
            try:
                install_exclusive(staged, target)
            except FileExistsError:
                # The editor recreated this name. We have not installed anything.
                change.replacements.clear()
                change.source = False
                self._write_intent()
                raise
        else:
            staged.replace(target)
        _sync_directory(target.parent)

    def install_media(self, source: Path, target: Path) -> None:
        self.vault._reject_vault_symlinks(source, field="media_restore")
        target.parent.mkdir(parents=True, exist_ok=True)
        staged = self.remember(target, media=True)
        # The old file stays visible until the prepared replacement is renamed.
        shutil.move(str(source), str(staged))
        with staged.open("rb") as handle:
            os.fsync(handle.fileno())
        self.replace(target, staged)

    def _removal_paths(self, intent: _Intent, relative: str) -> tuple[Path, Path]:
        target, backup, _ = self._paths(intent, relative)
        held = backup.with_suffix(".retired") / target.name
        self.vault._reject_vault_symlinks(target, field="expired_media")
        self.vault._reject_vault_symlinks(held, field="expired_media")
        return target, held

    def retire_media(self, path: Path, trash: Callable[[str], None]) -> None:
        """Keep expired media recoverable until the updated entry has committed."""
        relative = self._relative(path)
        target, held = self._removal_paths(self.intent, relative)
        self._trash = trash
        self.intent.removals.append(relative)
        held.parent.mkdir()
        self._write_intent()
        target.rename(held)
        _sync_directory(held.parent)
        _sync_directory(target.parent)

    def _recover_media(self, intent: _Intent, relative: str, *, committed: bool) -> None:
        target, held = self._removal_paths(intent, relative)
        if not held.exists():
            return
        if committed:
            try:
                self._trash(str(held))
                if not held.exists():
                    return
            except OSError:
                logger.exception("过期媒体未能移入系统废纸篓：%s", relative)
        elif not target.exists():
            held.rename(target)
            _sync_directory(target.parent)
            return
        # Never let journal cleanup delete media that could not be moved back or trashed.
        saved = (
            self.directory.parent / "file-publication-conflicts"
            / intent.id.hex / "media" / relative
        )
        self.vault._reject_vault_symlinks(saved, field="expired_media")
        saved.parent.mkdir(parents=True, exist_ok=True)
        held.rename(saved)
        _sync_directory(saved.parent)
        logger.warning("保留待处理的过期媒体：%s", saved)

    def _preserve_conflict(
        self, intent: _Intent, relative: str, source: Path, *, category: str
    ) -> None:
        version = _file_version(source, check_contents=True)
        if version is None:
            return
        saved = (
            self.directory.parent / "file-publication-conflicts"
            / intent.id.hex / category / version / relative
        )
        self.vault._reject_vault_symlinks(saved, field="file_publication_conflict")
        if not saved.exists():
            saved.parent.mkdir(parents=True, exist_ok=True)
            temporary = saved.parent / ".copying"
            self.vault._reject_vault_symlinks(temporary, field="file_publication_conflict")
            _copy(source, temporary, link=False)
            temporary.replace(saved)
            _sync_directory(saved.parent)
        logger.warning("文件恢复保留了冲突副本：%s", saved)

    def _recover_source(
        self, intent: _Intent, relative: str, change: _FileChange, *, keep_files: bool
    ) -> None:
        target, backup, staged = self._paths(intent, relative)
        output, held = backup.with_suffix(".output"), backup.with_suffix(".held")
        for path in (output, held):
            self.vault._reject_vault_symlinks(path, field="source_publication")
        if change.original is not None and not held.exists():
            return  # Publication did not move the visible file.
        original = backup.read_bytes() if change.original is not None else None
        prior = held.read_bytes() if held.exists() else None
        proposed = output.read_bytes()
        current = target.read_bytes() if target.exists() else None
        wanted, base = (proposed, original) if keep_files else (prior, proposed)
        if keep_files and prior != original:
            # An editor with an open descriptor can still be writing to the old inode.
            merged = None
            if original is not None and prior is not None and current == proposed:
                with suppress(UnicodeDecodeError):
                    merged = transfer_annotations(
                        proposed.decode(), original.decode(), prior.decode()
                    )
            if merged is None:
                self._preserve_conflict(intent, relative, held, category="edits")
            else:
                wanted, base = merged.encode(), proposed
        if current == wanted:
            return
        if current is not None and current != base:
            merged = None
            if base is not None and wanted is not None:
                with suppress(UnicodeDecodeError):
                    merged = transfer_annotations(wanted.decode(), base.decode(), current.decode())
            if merged is not None:
                wanted = merged.encode()
            elif keep_files:
                # Leave later edits in place. Save the committed copy for comparison.
                if not current.startswith(proposed):
                    self._preserve_conflict(intent, relative, output, category="committed")
                return
            elif prior is not None and current.startswith(prior):
                return
            else:
                self._preserve_conflict(intent, relative, target, category="edits")
        if wanted is None:
            target.unlink(missing_ok=True)
        else:
            with staged.open("xb") as handle:
                handle.write(wanted)
                handle.flush()
                os.fsync(handle.fileno())
            staged.replace(target)
        _sync_directory(target.parent)

    def _recover_file(
        self, intent: _Intent, relative: str, change: _FileChange | bool, *, keep_files: bool
    ) -> None:
        target, backup, staged = self._paths(intent, relative)
        existed = change if isinstance(change, bool) else change.original is not None
        try:
            self.vault._reject_vault_symlinks(target, field="file_publication")
            self.vault._reject_vault_symlinks(staged, field="file_publication")
            writable_path = (
                target.parent.is_dir()
                and (not target.exists() or target.is_file())
                and (not staged.exists() or staged.is_file())
            )
        except ValueError:
            writable_path = False
        if not writable_path:
            if existed and not keep_files:
                self._preserve_conflict(intent, relative, backup, category="originals")
            return
        with suppress(NotADirectoryError):
            if staged.is_file():
                staged.unlink(missing_ok=True)
        if isinstance(change, _FileChange) and change.source:
            self._recover_source(intent, relative, change, keep_files=keep_files)
            return
        if keep_files or (isinstance(change, _FileChange) and not change.replacements):
            return

        if isinstance(change, bool):
            original = _file_version(backup, check_contents=True) if existed else None
            current = _file_version(target, check_contents=True)
            replacements: list[str | None] = []
        else:
            original = change.original
            current = _file_version(target, check_contents=change.check_contents)
            replacements = change.replacements
        if current == original:
            return
        if current is not None and backup.is_file() and backup.samefile(target):
            return
        if current is not None and current not in replacements:
            self._preserve_conflict(intent, relative, target, category="edits")
        if existed:
            # Keep the backup until every file has been restored, so recovery can retry.
            _copy(backup, staged, link=True)
            staged.replace(target)
        else:
            target.unlink(missing_ok=True)
        _sync_directory(target.parent)

    def recover(self, committed: Callable[[PublicationKind, str], bool]) -> None:
        self.vault._reject_vault_symlinks(self.manifest, field="file_publication")
        try:
            intent = _Intent.model_validate_json(self.manifest.read_bytes())
        except FileNotFoundError:
            shutil.rmtree(self.directory, ignore_errors=True)
            return
        keep_files = committed(intent.kind, intent.record_id)
        for relative in reversed(intent.removals):
            self._recover_media(intent, relative, committed=keep_files)
        for relative, change in reversed(intent.files.items()):
            self._recover_file(intent, relative, change, keep_files=keep_files)
        # Retire the intent before removing backups so a second interruption is safe.
        self.manifest.unlink()
        _sync_directory(self.directory)
        shutil.rmtree(self.directory, ignore_errors=True)
