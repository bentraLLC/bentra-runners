"""A sha256-keyed cache of downloaded archives, shared by every runner that mounts the same
directory (one flock per digest).

A cached file is re-hashed on every use and replaced when it doesn't match. Snapshot archives
are cached as Bentra stores them, encrypted: a cached copy is useless without the key Bentra
hands out for a job the runner holds.
"""
import fcntl
import hashlib
import logging
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

ARCHIVE_NAME = "archive"


def copy_hashed(source, target) -> str:
    """Copy a file and return the sha256 of what was written. Checking the copy, not the cached
    file, leaves no moment in which someone could replace it."""
    digest = hashlib.sha256()
    with open(source, "rb") as reader, open(target, "wb") as writer:
        for chunk in iter(lambda: reader.read(1 << 20), b""):
            digest.update(chunk)
            writer.write(chunk)
    return digest.hexdigest()


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def locked(folder: Path, blocking: bool = True):
    """Hold ``folder``'s lock; with ``blocking=False``, yield False instead of waiting."""
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / ".lock", "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def writable_dir(path: str, label: str) -> str | None:
    """``path`` when it can be used, else None (and a warning): caching is optional."""
    try:
        Path(path).mkdir(parents=True, exist_ok=True)
        if os.access(path, os.W_OK):
            return path
    except OSError:
        pass
    logger.warning("%s cache %s isn't writable; caching is off", label, path)
    return None


class ArchiveCache:
    def __init__(self, root: str | None, max_bytes: int):
        self._root = Path(root) if root else None
        self._max_bytes = max_bytes

    def read(self, sha256: str, download: Callable[[Path], None]) -> tuple[bytes, bool]:
        """(the archive's bytes, whether they came from the cache). ``download(path)`` writes
        a verified copy to ``path``; it raises on any failure."""
        if self._root is None:
            with tempfile.TemporaryDirectory() as scratch:
                target = Path(scratch) / ARCHIVE_NAME
                download(target)
                return target.read_bytes(), False
        folder = self._root / sha256
        target = folder / ARCHIVE_NAME
        with locked(folder):
            if target.exists() and sha256_file(target) == sha256:
                os.utime(target)  # most recently used
                return target.read_bytes(), True
            target.unlink(missing_ok=True)
            partial = folder / f"{ARCHIVE_NAME}.partial"
            try:
                download(partial)
                os.replace(partial, target)
            finally:
                partial.unlink(missing_ok=True)
            data = target.read_bytes()
        self.evict(keep=sha256)
        return data, False

    def evict(self, keep: str = "") -> None:
        """Drop least recently used archives until the cache fits ``max_bytes``. An archive
        another runner is using right now is skipped."""
        entries = []
        for folder in self._root.iterdir():
            archive = folder / ARCHIVE_NAME
            if folder.name != keep and archive.is_file():
                stat = archive.stat()
                entries.append((stat.st_mtime, stat.st_size, folder))
        total = sum(size for _, size, _ in entries)
        keep_size = (self._root / keep / ARCHIVE_NAME)
        total += keep_size.stat().st_size if keep and keep_size.is_file() else 0
        for _, size, folder in sorted(entries):
            if total <= self._max_bytes:
                return
            with locked(folder, blocking=False) as held:
                if held:
                    shutil.rmtree(folder, ignore_errors=True)
                    total -= size
