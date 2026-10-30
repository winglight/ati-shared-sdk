"""Bounded reads of the current file and native TimedRotatingFileHandler backups.

No caller-supplied file names, compressed files, or arbitrary prefix matches.
Directory descriptors keep path validation effective during concurrent rotation.
"""
from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path

MAX_FILES = 32
MAX_QUERY_FILES = 256
MAX_SCAN_BYTES = 32 * 1024 * 1024
MAX_RECORD_BYTES = 1024 * 1024
MAX_DIRECTORY_ENTRIES = 4096
_SUFFIX_FORMATS = ("%Y-%m-%d", "%Y-%m-%d_%H", "%Y-%m-%d_%H-%M", "%Y-%m-%d_%H-%M-%S")


class RetainedLogError(ValueError):
    """A safe, explicit error; never return an apparently complete partial query."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass
class RetainedLogBudget:
    """A request-local cap shared across explicitly selected modules."""

    files: int = MAX_QUERY_FILES
    bytes: int = MAX_SCAN_BYTES
    directory_entries: int = MAX_DIRECTORY_ENTRIES

    def consume(self, *, files=0, size=0, directory_entries=0):
        self.files -= files
        self.bytes -= size
        self.directory_entries -= directory_entries
        if min(self.files, self.bytes, self.directory_entries) < 0:
            raise RetainedLogError("scan_limit")


def _is_backup(name: str, base: str) -> bool:
    if not name.startswith(base + "."):
        return False
    suffix = name[len(base) + 1:]
    for fmt in _SUFFIX_FORMATS:
        try:
            if datetime.strptime(suffix, fmt).strftime(fmt) == suffix:
                return True
        except ValueError:
            pass
    return False


@contextmanager
def _directory(path: Path, root: Path):
    """Open every component below the trusted root without following symlinks."""
    path, root = Path(os.path.abspath(path)), Path(os.path.abspath(root))
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        raise RetainedLogError("unsafe_path") from None
    if not parts or any(part in (".", "..") for part in parts):
        raise RetainedLogError("unsafe_path")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fds = []
    try:
        fds.append(os.open(root, flags))
        for part in parts[:-1]:
            fds.append(os.open(part, flags, dir_fd=fds[-1]))
        yield fds[-1], parts[-1]
    except FileNotFoundError:
        raise RetainedLogError("source_unavailable") from None
    except OSError:
        raise RetainedLogError("unsafe_path") from None
    finally:
        for fd in reversed(fds):
            os.close(fd)


def iter_retained_lines(path: Path, root: Path, *, max_files: int = MAX_FILES,
                        max_bytes: int = MAX_SCAN_BYTES, max_record_bytes: int = MAX_RECORD_BYTES,
                        budget: RetainedLogBudget | None = None):
    """Yield (is_backup, line_index, line), preserving repeated real log records.

    Physical files are deduplicated by inode, not message text. Each call owns a
    bounded set of descriptors; a rename during reading cannot redirect a read.
    Current file first, backups newest first. A missing current file between
    rotations is allowed when retained files exist.
    """
    with _directory(path, root) as (directory_fd, base):
        names = []
        with os.scandir(directory_fd) as entries:
            for index, entry in enumerate(entries):
                if budget is not None:
                    budget.consume(directory_entries=1)
                if index >= MAX_DIRECTORY_ENTRIES:
                    raise RetainedLogError("scan_limit")
                if entry.name == base or _is_backup(entry.name, base):
                    names.append(entry.name)
                    if len(names) > max_files:
                        raise RetainedLogError("scan_limit")
        names.sort(key=lambda name: (name == base, name), reverse=True)
        opened, seen = [], set()
        total = 0
        try:
            for name in names:
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
                except FileNotFoundError:  # Renamed before opening; next request sees it.
                    raise RetainedLogError("source_changed") from None
                except OSError:
                    raise RetainedLogError("unsafe_path") from None
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    os.close(fd)
                    raise RetainedLogError("unsafe_path")
                identity = (info.st_dev, info.st_ino)
                if identity in seen:
                    os.close(fd)
                    continue
                seen.add(identity)
                opened.append((name, fd, info.st_size))
                total += info.st_size
                if budget is not None:
                    budget.consume(files=1, size=info.st_size)
                if total > max_bytes:
                    raise RetainedLogError("scan_limit")
            for name, fd, size in opened:
                # Read the frozen byte size, not an endlessly appended stream.
                with os.fdopen(os.dup(fd), "rb") as handle:
                    remaining = size
                    index = 0
                    while remaining:
                        raw = handle.readline(min(remaining, max_record_bytes + 1))
                        if not raw:
                            raise RetainedLogError("source_changed")
                        remaining -= len(raw)
                        if len(raw) > max_record_bytes:
                            raise RetainedLogError("record_too_large")
                        if remaining and not raw.endswith(b"\n"):
                            raise RetainedLogError("record_too_large")
                        line = raw.decode("utf-8", errors="ignore").strip()
                        if line:
                            yield name != base, index, line
                            index += 1
        finally:
            for _, fd, _ in opened:
                os.close(fd)
