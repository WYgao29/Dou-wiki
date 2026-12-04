"""Publish self-contained Markdown without discarding files an editor may still have open."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import shutil
import stat
import sys
import uuid
import zlib
from contextlib import suppress
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .vault import VaultWriter


_RESERVATION_MODE = stat.S_IWUSR | stat.S_IXUSR


class DailyReportUnavailable(FileNotFoundError):
    """A previously published report has been moved or removed."""


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _same_file(first: Path, second: Path) -> bool:
    try:
        return first.samefile(second)
    except FileNotFoundError:
        return False


def _contains_body(path: Path, body: bytes) -> bool:
    try:
        return bool(body) and path.is_file() and path.read_bytes().count(body) == 1
    except FileNotFoundError:
        return False


def _install(source: Path, target: Path, *, reserve=None, prepare_reservation=None) -> None:
    """Move without overwriting. A consumed staging file is proof even after an editor rename."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        result = libc.renamex_np(os.fsencode(source), os.fsencode(target), 4)  # RENAME_EXCL
    elif hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1)
    else:
        result = None
    if result == 0:
        return
    if result is not None:
        code = ctypes.get_errno()
        if code not in {errno.ENOSYS, errno.ENOTSUP, errno.EINVAL}:
            raise OSError(code, os.strerror(code), str(target))
    try:
        os.link(source, target)
    except OSError as exc:
        if exc.errno not in {errno.ENOSYS, errno.ENOTSUP, errno.EPERM, errno.EXDEV}:
            raise
    else:
        source.unlink()
        return
    # The exclusive create reserves the name. O_APPEND is applied by the kernel
    # on the write itself, including if an editor saves after the reservation.
    def append_only(name, flags):
        if prepare_reservation:
            prepare_reservation()
        return os.open(name, flags | os.O_APPEND, _RESERVATION_MODE if reserve else 0o666)

    with open(target, "xb", opener=append_only) as dest, source.open("rb") as src:
        if reserve:
            info = os.fstat(dest.fileno())
            reserve(info)
            if stat.S_IMODE(info.st_mode) == _RESERVATION_MODE:
                os.fchmod(dest.fileno(), stat.S_IMODE(source.stat().st_mode))
        shutil.copyfileobj(src, dest, length=-1)
        dest.flush()
        os.fsync(dest.fileno())
    source.unlink()


def _put_back(saved: Path, target: Path) -> None:
    if not saved.exists():
        return
    candidate = target
    index = 0
    while True:
        try:
            _install(saved, candidate)
            return
        except FileExistsError:
            if _same_file(saved, candidate):
                return
            if candidate.is_file() and not candidate.is_symlink():
                with suppress(FileNotFoundError):
                    if saved.read_bytes() == candidate.read_bytes():
                        return
            index += 1
            candidate = target.with_name(f"{target.stem}（批注备份 {index}）.md")


def _stamp(info) -> list[int]:
    return [info.st_mtime_ns, info.st_size]


def _contains_lines(content: bytes, excerpt: bytes) -> bool:
    lines, excerpt_lines = content.splitlines(keepends=True), excerpt.splitlines(keepends=True)
    return any(
        lines[start:start + len(excerpt_lines)] == excerpt_lines
        for start in range(len(lines) - len(excerpt_lines) + 1)
    )


def _merge_annotation(current: bytes, base: bytes, edited: bytes, *, before: bool) -> bytes | None:
    if base == edited:
        return current
    line_breaks = (b"\n", b"\r")
    if before:
        if not current.endswith(base) or not edited.endswith(base):
            return None
        addition, existing = edited[:len(edited) - len(base)], current[:len(current) - len(base)]
        if _contains_lines(existing, addition):
            return current
        if not existing or addition.endswith(line_breaks) or current.startswith(line_breaks):
            return addition + current
        return None
    if not current.startswith(base) or not edited.startswith(base):
        return None
    addition, existing = edited[len(base):], current[len(base):]
    if _contains_lines(existing, addition):
        return current
    if not existing or addition.startswith(line_breaks) or current.endswith(line_breaks):
        return current + addition
    return None


class DailyReportPublication:
    def __init__(self, vault: VaultWriter, day: date):
        self.vault = vault
        self.day = day
        root = vault.vault_path / ".douyin-wiki"
        self.directory = root / "daily-publications" / day.isoformat()
        self.revisions = root / "daily-revisions" / day.isoformat()
        for directory in (self.directory, self.revisions):
            vault._reject_vault_symlinks(directory, field="daily_report")
        self.intent = self.directory / "intent.json"
        self.prior = self.directory / "prior"
        self.output = self.directory / "output"
        self.checksums = self.directory / "checksums"
        self.installed = self.directory / "installed"
        self.held = self.directory / "rollback"
        self.staged = self.directory / "staged"
        self.baseline = self.directory / "baseline"
        self.reservation = self.directory / "reserving"
        self.edition = self.directory / "edition"

    def target(self, index: int) -> Path:
        path = self.vault.vault_path / self.vault.creator_daily_report_path(self.day, index)
        self.vault._reject_vault_symlinks(path, field="daily_report")
        return path

    def _record_identity(self, destination: Path, stat) -> None:
        self.vault._atomic_write_bytes(destination, json.dumps([stat.st_dev, stat.st_ino]).encode())

    def _owned(self, path: Path) -> bool:
        if _same_file(self.output, path):  # Also reads journals from the previous release.
            return True
        receipt = self.staged
        try:
            if self.installed.is_file() and self.installed.stat().st_size:
                receipt = self.installed
            identity = json.loads(receipt.read_bytes())
            stat = path.stat()
            return identity == [stat.st_dev, stat.st_ino]
        except (FileNotFoundError, IsADirectoryError):
            return False

    def _old_body(self, index: int, raw: bytes, expected: bytes) -> bytes | None:
        if expected and raw.count(expected) == 1:
            return expected
        for body_file in (self.revisions / str(index)).glob("*/body"):
            body = zlib.decompress(body_file.read_bytes())
            if body and raw.count(body) == 1:
                return body
        return None

    def _portable_note(self, index: int, path: Path, raw: bytes) -> bytes:
        # An editor may have saved its whole cached edition to the reserved inode
        # before our append. Reconcile that edition through the normal journal.
        receipt = self.revisions / str(index) / "portable-append"
        try:
            stat = path.stat()
            header, appended = zlib.decompress(receipt.read_bytes()).split(b"\n", 1)
            identity, old, body = json.loads(header)
        except FileNotFoundError:
            return raw
        if identity != [stat.st_dev, stat.st_ino]:
            return raw
        old, body = old.encode(), body.encode()
        prefix, found, suffix = raw.rpartition(appended)
        if not found or not prefix:
            return raw
        managed = self._old_body(index, prefix, old)
        if not managed:
            return raw
        left, _, right = prefix.partition(managed)
        base_left, _, base_right = appended.partition(body)
        if not left.endswith(base_left):
            left += base_left
        if not right.startswith(base_right):
            right = base_right + right
        return left + body + right + suffix

    def _record_revision(self, index: int, body: bytes, content: bytes, stamp: list[int]) -> Path:
        record = self.revisions / str(index) / uuid.uuid4().hex
        self.vault._atomic_write_bytes(record / "body", zlib.compress(body))
        self.vault._atomic_write_bytes(record / "before", zlib.compress(content))
        self.vault._atomic_write_bytes(record / "stamp", json.dumps(stamp).encode())
        return record

    def _stamps(self, index: int) -> tuple[Path, dict[str, list[int]]]:
        path = self.revisions / str(index) / "stamps.json"
        try:
            return path, json.loads(path.read_bytes())
        except FileNotFoundError:
            return path, {}

    def _archive_revision(self, index: int, saved: Path, record: Path) -> None:
        note = record / "note"
        self.vault._reject_vault_symlinks(note, field="daily_report")
        saved.replace(note)
        path, stamps = self._stamps(index)
        stamps[record.name] = json.loads((record / "stamp").read_bytes())
        self.vault._atomic_write_bytes(path, json.dumps(stamps).encode())

    def _save_conflict(self, index: int, actual: bytes, directory: Path) -> None:
        target = self.target(index)
        backup = target.with_name(f"{target.stem}（批注备份 {_digest(actual)[:12]}）.md")
        if not backup.is_symlink() and backup.is_file() and backup.read_bytes() == actual:
            return
        copy = directory / "conflict"
        self.vault._atomic_write_bytes(copy, actual)
        _put_back(copy, backup)
        copy.unlink(missing_ok=True)

    def _preserve_annotations(
        self, index: int, saved: bytes, saved_body: bytes, visible: bytes, visible_body: bytes,
    ) -> None:
        if saved == visible:
            return
        if saved_body and saved.count(saved_body) == 1:
            left, _, right = saved.partition(saved_body)
            current_left, _, current_right = visible.partition(visible_body)
            if _contains_lines(current_left, left) and _contains_lines(current_right, right):
                return
        self._save_conflict(index, saved, self.directory)

    def _preserve_competing_save(self, index: int, path: Path, old: bytes, body: bytes) -> None:
        if self.prior.is_file() and path.is_file():
            prior = self.prior.read_bytes()
            visible = path.read_bytes()
            previous = self._old_body(index, prior, old)
            current = self._old_body(index, visible, body)
            if previous and current:
                self._preserve_annotations(index, prior, previous, visible, current)
            elif previous and prior != previous:
                self._save_conflict(index, prior, self.directory)

    def _preserve_last_edition(self, index: int, raw: bytes, managed: bytes, old: bytes) -> None:
        try:
            published = zlib.decompress((self.revisions / str(index) / "published").read_bytes())
        except FileNotFoundError:
            return
        if old and published.count(old) == 1:
            self._preserve_annotations(index, published, old, raw, managed)

    def _with_late_edits(self, index: int, raw: bytes, body: bytes, *, acknowledge: bool) -> bytes:
        """Merge additions to retired inodes. Keep independent conflicting edits verbatim."""
        prefix, _, suffix = raw.partition(body)
        stamps_file, stamps = self._stamps(index)
        changed_stamps = False
        for saved in sorted((self.revisions / str(index)).glob("*/note")):
            record = saved.parent
            stamp = _stamp(saved.stat())
            recorded = stamps.get(record.name)
            if recorded is None and acknowledge:
                recorded = stamps[record.name] = json.loads((record / "stamp").read_bytes())
                changed_stamps = True
            if recorded == stamp:
                continue
            if not acknowledge:
                # The caller will take the publication lock before inspecting or acknowledging it.
                return b""
            original = zlib.decompress((record / "before").read_bytes())
            version = zlib.decompress((record / "body").read_bytes())
            actual = saved.read_bytes()
            left, _, right = original.partition(version)
            edited_left, _, edited_right = actual.partition(version)
            if actual != original:
                merged_left = _merge_annotation(prefix, left, edited_left, before=True)
                merged_right = _merge_annotation(suffix, right, edited_right, before=False)
                if (original.count(version) != 1 or actual.count(version) != 1
                        or merged_left is None or merged_right is None):
                    self._save_conflict(index, actual, record)
                elif (merged_left, merged_right) != (prefix, suffix):
                    prefix, suffix = merged_left, merged_right
                    # Acknowledge only after the public note already contains the additions.
                    continue
            self.vault._atomic_write_bytes(record / "before", zlib.compress(actual))
            self.vault._atomic_write_bytes(record / "stamp", json.dumps(stamp).encode())
            stamps[record.name] = stamp
            changed_stamps = True
        if changed_stamps:
            self.vault._atomic_write_bytes(stamps_file, json.dumps(stamps).encode())
        return prefix + body + suffix

    def needs_repair(self, index: int, markdown: str, *, acknowledge: bool = False) -> bool:
        path = self.target(index)
        try:
            raw = path.read_bytes()
        except (FileNotFoundError, IsADirectoryError):
            return False
        if raw != markdown.encode() and self._portable_note(index, path, raw) != raw:
            return True
        body = self._old_body(index, raw, markdown.encode())
        if body is None:
            return False
        return body != markdown.encode() or self._with_late_edits(
            index, raw, body, acknowledge=acknowledge
        ) != raw

    def write(self, markdown: str, previous: str, index: int) -> tuple[Path, int]:
        body, old = markdown.encode(), previous.encode()
        collisions = 0
        while collisions < 5:
            path = self.target(index)
            path.parent.mkdir(parents=True, exist_ok=True)
            existing = path.exists()
            if old and not existing:
                raise DailyReportUnavailable(str(path))
            if existing:
                try:
                    managed = path.is_file() and old and self._old_body(
                        index, self._portable_note(index, path, path.read_bytes()), old,
                    )
                except FileNotFoundError as exc:
                    raise DailyReportUnavailable(str(path)) from exc
                if not managed:
                    if old and not path.exists():
                        raise DailyReportUnavailable(str(path))
                    index += 1
                    old = b""
                    continue
            intent = json.dumps([index, markdown, old.decode()], ensure_ascii=False)
            self.vault._atomic_write_bytes(self.intent, intent.encode())
            content = body
            prior = b""
            if existing:
                try:
                    path.rename(self.prior)
                except FileNotFoundError as exc:
                    self.finish()
                    raise DailyReportUnavailable(str(path)) from exc
                stamp = _stamp(self.prior.stat())
                prior = self.prior.read_bytes()
                normalized = self._portable_note(index, self.prior, prior)
                managed = self._old_body(index, normalized, old)
                if managed is None:
                    _put_back(self.prior, path)
                    self.finish()
                    index += 1
                    old = b""
                    continue
                if managed != old:
                    self._preserve_last_edition(index, normalized, managed, old)
                revision = self._record_revision(index, managed, prior, stamp)
                self.vault._atomic_write_bytes(self.baseline, revision.name.encode())
                content = self._with_late_edits(
                    index, normalized, managed, acknowledge=True
                ).replace(managed, body, 1)
            self.vault._atomic_write_bytes(self.output, content)
            self.vault._atomic_write_bytes(self.edition, zlib.compress(content))
            self.vault._atomic_write_bytes(
                self.checksums, json.dumps([_digest(prior), _digest(content)]).encode()
            )
            self._record_identity(self.staged, self.output.stat())
            try:
                self._install_output(path)
            except FileExistsError:
                self._preserve_competing_save(index, path, old, body)
                self.finish()
                collisions += 1
                continue
            self.installed.touch()
            if _contains_body(path, body) or (
                self.installed.stat().st_size and path.is_file()
                and self._portable_note(index, path, path.read_bytes()).count(body) == 1
            ):
                return path, index
            self._preserve_competing_save(index, path, old, body)
            self.finish()
            collisions += 1
        raise OSError("编辑器正在保存博主日报，稍后重新合并。")

    def _record_reservation(self, info) -> None:
        self._record_identity(self.installed, info)
        index, body, previous = json.loads(self.intent.read_bytes())
        header = json.dumps([[info.st_dev, info.st_ino], previous or body, body]).encode()
        self.vault._atomic_write_bytes(
            self.revisions / str(index) / "portable-append",
            zlib.compress(header + b"\n" + self.output.read_bytes()),
        )

    def _install_output(self, path: Path) -> None:
        _install(
            self.output, path, reserve=self._record_reservation,
            prepare_reservation=lambda: self.vault._atomic_write_bytes(self.reservation, b""),
        )

    def _recover_reservation(self, path: Path) -> None:
        if not self.reservation.exists() or not self.output.exists():
            return
        try:
            reserved_at = self.reservation.stat().st_mtime_ns
            info = path.lstat()
        except FileNotFoundError:
            return
        # The exclusive create applies this mode before the file is visible. A normal empty
        # note at the same name does not prove ownership if the inode receipt was never saved.
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != _RESERVATION_MODE
                or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_size != 0
                or info.st_ctime_ns < reserved_at):
            return
        if self.installed.exists() and not self._owned(path):
            return
        with suppress(FileNotFoundError), os.fdopen(
            os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW), "ab"
        ) as handle:
            current = os.fstat(handle.fileno())
            if (current.st_dev, current.st_ino, current.st_ctime_ns) != (
                info.st_dev, info.st_ino, info.st_ctime_ns
            ):
                return
            self._record_reservation(current)
            os.fchmod(handle.fileno(), stat.S_IMODE(self.output.stat().st_mode))

    def _remember_edition(self, index: int) -> None:
        if self.edition.is_file():
            target = self.revisions / str(index) / "published"
            self.vault._reject_vault_symlinks(target, field="daily_report")
            target.parent.mkdir(parents=True, exist_ok=True)
            self.edition.replace(target)

    def recover(self) -> tuple[int, str] | None:
        if not self.intent.exists():
            self.finish()
            return None
        index, body, previous = json.loads(self.intent.read_bytes())
        path = self.target(index)
        if self.held.exists():
            self._restore_held(path)
        self._recover_reservation(path)
        consumed = self.staged.exists() and not self.output.exists()
        if consumed or self.installed.exists() or self._owned(path):
            if self._reserved_copy() and self._owned(path):
                # Complete a partial copy through the same reserved file, without truncating or
                # replacing any bytes a concurrent editor may have added.
                identity = json.loads(self.installed.read_bytes())
                expected = self.output.read_bytes()
                with os.fdopen(os.open(path, os.O_RDWR | os.O_APPEND), "r+b") as handle:
                    stat = os.fstat(handle.fileno())
                    current = handle.read()
                    if identity == [stat.st_dev, stat.st_ino] and expected.startswith(current):
                        handle.write(expected[len(current):])
                        handle.flush()
                        os.fsync(handle.fileno())
            if _contains_body(path, body.encode()):
                self._remember_edition(index)
                return index, body
            if self._owned(path) and path.is_file():
                normalized = self._portable_note(index, path, path.read_bytes())
                if normalized.count(body.encode()) == 1:
                    self._remember_edition(index)
                    return index, body
            self._preserve_competing_save(index, path, previous.encode(), body.encode())
            return index, previous
        _put_back(self.prior, path)
        self.finish()
        return None

    def _reserved_copy(self) -> bool:
        return (self.output.exists() and self.installed.is_file()
                and self.installed.stat().st_size > 0)

    def rollback(self) -> None:
        if not self.intent.exists() or self._reserved_copy():
            return
        index, _, _ = json.loads(self.intent.read_bytes())
        path = self.target(index)
        if self._owned(path):
            with suppress(FileNotFoundError):
                path.rename(self.held)
            if self.held.exists():
                self._restore_held(path)
        if self.installed.exists():
            return
        _put_back(self.prior, path)
        self.finish()

    def _restore_held(self, path: Path) -> None:
        index, body, _ = json.loads(self.intent.read_bytes())
        _, expected = json.loads(self.checksums.read_bytes())
        stamp = _stamp(self.held.stat())
        content = self.held.read_bytes()
        if self._owned(self.held) and _digest(content) == expected:
            record = self._record_revision(index, body.encode(), content, stamp)
            self._archive_revision(index, self.held, record)
            self.installed.unlink(missing_ok=True)
            _put_back(self.prior, path)
        else:
            _put_back(self.held, path)
            if self.held.exists():
                record = self._record_revision(index, body.encode(), content, stamp)
                self._archive_revision(index, self.held, record)

    def finish(self, *, accepted: bool = False) -> None:
        if not self.directory.exists():
            return
        if self.prior.exists() and self.baseline.exists() and self.intent.exists():
            index, _, _ = json.loads(self.intent.read_bytes())
            name = uuid.UUID(hex=self.baseline.read_text()).hex
            revision = self.revisions / str(index) / name
            self._archive_revision(index, self.prior, revision)
        elif self.prior.exists() and self.checksums.exists() and self.intent.exists():
            # Migrate an interrupted journal that predates revision tracking.
            index, _, previous = json.loads(self.intent.read_bytes())
            before, _ = json.loads(self.checksums.read_bytes())
            stamp = _stamp(self.prior.stat())
            content = self.prior.read_bytes()
            if previous and content.count(previous.encode()) == 1:
                if _digest(content) != before:
                    stamp, content = [-1, -1], previous.encode()
                record = self._record_revision(index, previous.encode(), content, stamp)
                self._archive_revision(index, self.prior, record)
            else:
                _put_back(self.prior, self.target(index))
        if accepted and self.intent.is_file():
            index, _, _ = json.loads(self.intent.read_bytes())
            self._remember_edition(index)
        self.intent.unlink(missing_ok=True)
        for path in (self.prior, self.output, self.checksums, self.installed, self.held,
                     self.baseline, self.staged, self.edition, self.reservation,
                     self.directory / "conflict"):
            path.unlink(missing_ok=True)
        for path in self.directory.glob(".*.*"):
            if path.name.startswith((".intent.json.", ".output.", ".checksums.", ".baseline.",
                                     ".staged.", ".installed.", ".edition.", ".reserving.",
                                     ".conflict.")):
                path.unlink()
        self.directory.rmdir()
