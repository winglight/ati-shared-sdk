"""Shared helpers for reading rotated log files safely."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

__all__ = ["LogFileTool"]


class LogFileTool:
    """Low-level helpers for reading plain text and JSONL log files."""

    def __init__(self, log_path: Path, *, reverse_block_size: int = 1024 * 1024) -> None:
        self._path = log_path
        self._reverse_block_size = max(int(reverse_block_size), 4096)

    @property
    def path(self) -> Path:
        return self._path

    @staticmethod
    def find_logs_in_directory(directory: Path) -> list[Path]:
        if not directory.exists():
            return []
        return sorted(
            [path for path in directory.glob("*.log") if path.is_file()],
            key=lambda path: path.name,
        )

    def iter_rotated_files(self) -> list[Path]:
        if not self._path.parent.exists():
            return []
        candidates = [
            path for path in self._path.parent.glob(f"{self._path.name}*") if path.is_file()
        ]
        return sorted(candidates, key=lambda path: path.stat().st_mtime, reverse=True)

    def iter_lines(self) -> Iterable[str]:
        if not self._path.exists():
            return

        with self._path.open("r", encoding="utf-8", errors="ignore") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if line:
                    yield line

    def iter_lines_reverse(self) -> Iterable[str]:
        if not self._path.exists():
            return

        with self._path.open("rb") as handle:
            handle.seek(0, 2)
            position = handle.tell()
            buffer = b""

            while position > 0:
                read_size = min(self._reverse_block_size, position)
                position -= read_size
                handle.seek(position)
                chunk = handle.read(read_size)
                if not chunk:
                    continue
                buffer = chunk + buffer
                lines = buffer.splitlines()
                if position > 0:
                    buffer = lines[0] if lines else buffer
                    lines = lines[1:]
                else:
                    buffer = b""
                for raw_line in reversed(lines):
                    line = raw_line.strip()
                    if line:
                        yield line.decode("utf-8", errors="ignore")

            tail = buffer.strip()
            if tail:
                yield tail.decode("utf-8", errors="ignore")

    def iter_json_lines(self) -> Iterable[dict[str, Any]]:
        for line in self.iter_lines():
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                yield payload
