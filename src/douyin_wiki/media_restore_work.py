"""Temporary downloads owned by a single media restoration attempt."""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
from tempfile import mkdtemp
from threading import Lock

from .errors import JobCancelledError

ATTEMPT_PREFIX = "media-restore-attempt-"


@contextmanager
def _lock_directory(path: Path, *, blocking: bool) -> Iterator[int | None]:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield None
        else:
            yield descriptor
    finally:
        os.close(descriptor)


def discard_stopped_attempts(directories: Iterable[Path]) -> None:
    for attempt in directories:
        if attempt.parent.is_symlink() or attempt.is_symlink() or not attempt.is_dir():
            continue
        with suppress(OSError), _lock_directory(attempt, blocking=False) as descriptor:
            if descriptor is not None:
                shutil.rmtree(attempt, ignore_errors=True)


def discard_legacy_download(directory: Path) -> None:
    # Old downloaders did not inherit a lock. Check the output path in their
    # arguments as well as open files (a downloader can pause between writes).
    if directory.parent.is_symlink() or directory.is_symlink() or not directory.is_dir():
        return
    with suppress(OSError, subprocess.TimeoutExpired):
        for command in (
            ["pgrep", "-f", re.escape(str(directory)) + r"(/|$)"],
            ["lsof", "-nP", "-t", "+D", str(directory)],
        ):
            result = subprocess.run(command, capture_output=True, timeout=5, check=False)
            if result.returncode != 1 or result.stdout or result.stderr:
                return
        discard_stopped_attempts([directory])


class _Attempt:
    def __init__(self, descriptor: int) -> None:
        self.descriptor: int | None = descriptor
        self.lock = Lock()

    def duplicate(self) -> int:
        with self.lock:
            if self.descriptor is None:
                raise JobCancelledError("媒体恢复的下载尝试已结束")
            return os.dup(self.descriptor)

    def retire(self) -> None:
        with self.lock:
            self.descriptor = None


_current_attempt: ContextVar[_Attempt | None] = ContextVar("media_restore_attempt", default=None)


@contextmanager
def download_child_fds() -> Iterator[tuple[int, ...]]:
    """Let a downloader retain the directory lock if its Worker exits."""
    attempt = _current_attempt.get()
    if attempt is None:
        yield ()
        return
    descriptor = attempt.duplicate()
    try:
        yield (descriptor,)
    finally:
        os.close(descriptor)


@contextmanager
def download_attempt(
    job_dir: Path, entry_lock: Callable[[], AbstractContextManager[bool]]
) -> Iterator[Path]:
    with ExitStack() as lifetime:
        # A sweep under the same lock cannot see a new directory before it is locked.
        with entry_lock():
            job_dir.mkdir(parents=True, exist_ok=True)
            discard_stopped_attempts(job_dir.glob(f"{ATTEMPT_PREFIX}*"))
            attempt = Path(mkdtemp(prefix=ATTEMPT_PREFIX, dir=job_dir))
            # Close the Worker's descriptor before checking for a surviving child.
            lifetime.callback(discard_stopped_attempts, [attempt])
            descriptor = lifetime.enter_context(_lock_directory(attempt, blocking=True))
            assert descriptor is not None
        owner = _Attempt(descriptor)
        token = _current_attempt.set(owner)
        try:
            yield attempt
        finally:
            owner.retire()
            _current_attempt.reset(token)
