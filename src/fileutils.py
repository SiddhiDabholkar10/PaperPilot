"""
Small, crash-safe file helpers shared by the artifact snapshots (scripts/artifacts.py)
and the ingestion corpus (plan 1.4-1.5).

- write_text_atomic(): write to a unique temporary file, then swap it in, so a reader
  sees either the old file or the new one, never half of one.
- write_text_new(): the same, but fails if the file already exists (reports that must
  never overwrite one another).
- exclusive_lock(): an OS-level, non-blocking lock. The OS releases it when the
  process exits, even after a crash, so it can never go stale.
"""
import os
import uuid
from contextlib import contextmanager
from pathlib import Path


class LockHeld(OSError):
    """Another process holds the lock."""


def unique_partial(path: Path) -> Path:
    return path.with_name(f".{path.name}.{os.getpid()}-{uuid.uuid4().hex}.partial")


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = unique_partial(path)
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def write_text_new(path: Path, text: str) -> None:
    """
    Publish a new file atomically, never replacing one: write a temporary file, then
    hard-link it to `path`. The link fails with FileExistsError if `path` exists, even if
    it appeared a moment ago (unlike a check followed by os.replace), and readers never see
    half a file. The temporary name is removed either way.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = unique_partial(path)
    try:
        tmp.write_text(text, encoding="utf-8")
        os.link(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


@contextmanager
def atomic_output(path: Path):
    """
    Yield a temporary path beside `path` to write a file of any kind (binary, SQLite...).
    If the block finishes, the file replaces `path` in one rename; if it raises, the
    temporary file is removed and `path` is left as it was (or still absent).
    The block must close the file before it ends (Windows can't rename an open file).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = unique_partial(path)
    try:
        yield tmp
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


@contextmanager
def exclusive_lock(path: Path):
    """Hold an exclusive lock on `path` (created if needed). Raises LockHeld if taken."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    locked = False
    try:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            raise LockHeld(f"lock is held by another process: {path}") from None
        yield
    finally:
        if locked:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
