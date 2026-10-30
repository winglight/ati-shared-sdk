"""Utilities for reading and filtering application log files."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any, Iterable

from ati_shared_sdk.common.log_files import LogFileTool
from ati_shared_sdk.common.retained_logs import RetainedLogBudget

__all__ = [
    "LogEntry",
    "LogQuery",
    "LogPage",
    "LogReader",
    "LogStream",
    "AggregateLogPage",
    "AggregateLogReader",
    "AggregateLogStream",
    "discover_log_files",
]


_DATETIME_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S,%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%fZ",
    "%Y-%m-%dT%H:%M:%S.%f%z",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S",
)


def _log_timezone() -> tzinfo:
    tz = datetime.now().astimezone().tzinfo
    return tz or timezone.utc


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    tz = _log_timezone()
    for fmt in _DATETIME_FORMATS:
        try:
            parsed = datetime.strptime(value, fmt)
            if parsed.tzinfo is not None:
                return parsed.astimezone(timezone.utc)
            return parsed.replace(tzinfo=tz).astimezone(timezone.utc)
        except ValueError:
            continue
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc)
    return parsed.replace(tzinfo=tz).astimezone(timezone.utc)


def _normalize_level(level: str | None) -> str | None:
    if not level:
        return None
    return level.strip().upper() or None


@dataclass(slots=True, frozen=True)
class LogEntry:
    """Represents a single log entry extracted from a log file."""

    timestamp: datetime | None
    level: str | None
    message: str
    logger: str | None
    request_id: str | None
    context: dict[str, Any]
    raw: str
    sequence: int
    retained: bool = False
    source_module: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "timestamp": self.timestamp.replace(tzinfo=timezone.utc).isoformat()
            if self.timestamp
            else None,
            "level": self.level,
            "message": self.message,
            "logger": self.logger,
            "request_id": self.request_id,
            "sequence": self.sequence,
        }
        if self.context:
            payload["context"] = self.context
        if not self.context:
            payload["raw"] = self.raw
        return payload


@dataclass(slots=True, frozen=True)
class LogQuery:
    """Filtering options applied when reading logs."""

    page: int = 1
    page_size: int = 100
    levels: tuple[str, ...] = ()
    start: datetime | None = None
    end: datetime | None = None
    search: str | None = None


@dataclass(slots=True, frozen=True)
class LogPage:
    """Paginated collection of log entries."""

    entries: tuple[LogEntry, ...]
    total: int
    page: int
    page_size: int
    available_levels: tuple[str, ...]
    has_next: bool
    generated_at: datetime
    source_path: Path
    source_updated_at: datetime | None


@dataclass(slots=True, frozen=True)
class LogStream:
    """Incremental batch of log entries for realtime streaming."""

    entries: tuple[LogEntry, ...]
    latest_sequence: int | None
    has_more: bool
    generated_at: datetime
    source_path: Path
    source_updated_at: datetime | None
    available_levels: tuple[str, ...]


class LogReader:
    """Read and filter log entries from a log file."""

    def __init__(self, log_path: Path, *, retained_root: Path | None = None, retained_budget: RetainedLogBudget | None = None) -> None:
        self._retained_root = retained_root
        self._retained_budget = retained_budget
        self._path = log_path
        self._tool = LogFileTool(log_path)

    @property
    def path(self) -> Path:
        return self._path

    def iter_entries(self) -> Iterable[LogEntry]:
        if self._retained_root is not None:
            from ati_shared_sdk.common.retained_logs import iter_retained_lines
            archives = []
            for retained, index, line in iter_retained_lines(self._path, self._retained_root, budget=self._retained_budget):
                entry = self._parse_line(line, index)
                if entry is not None and not self._should_skip(entry):
                    if retained:
                        archives.append(entry)
                    else:
                        yield entry
            # Negative identities keep the active-file SSE cursor unchanged.
            # Repeated real records remain distinct; do not deduplicate text.
            archives.sort(key=lambda entry: (entry.timestamp.timestamp() if entry.timestamp else float("-inf"), entry.sequence))
            for index, entry in enumerate(archives):
                yield replace(entry, sequence=index - len(archives), retained=True)
            return
        for index, line in enumerate(self._tool.iter_lines()):
            entry = self._parse_line(line, index)
            if entry is not None and not self._should_skip(entry):
                yield entry

    def iter_entries_reverse(self) -> Iterable[LogEntry]:
        for reverse_index, line in enumerate(self._tool.iter_lines_reverse()):
            entry = self._parse_line(line, -reverse_index)
            if entry is not None and not self._should_skip(entry):
                yield entry

    def _load_entries(self) -> tuple[LogEntry, ...]:
        return tuple(self.iter_entries())

    @staticmethod
    def _should_skip(entry: LogEntry) -> bool:
        if entry.logger and entry.logger.lower() == "httpx" and entry.message.startswith(
            "HTTP Request"
        ):
            return True
        return False

    def _parse_line(self, line: str, sequence: int) -> LogEntry | None:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            payload = None

        if isinstance(payload, dict):
            timestamp = _parse_timestamp(str(payload.get("timestamp")))
            raw_level = payload.get("level")
            if isinstance(raw_level, str):
                level = _normalize_level(raw_level)
            elif raw_level is None:
                level = None
            else:
                level = _normalize_level(str(raw_level))
            logger = payload.get("logger")
            request_id = payload.get("request_id")
            message = payload.get("message")
            message_text = message if isinstance(message, str) else json.dumps(message, ensure_ascii=False)
            context = {
                key: value
                for key, value in payload.items()
                if key
                not in {"timestamp", "level", "logger", "message", "request_id"}
            }
            return LogEntry(
                timestamp=timestamp,
                level=level,
                message=message_text,
                logger=str(logger) if logger is not None else None,
                request_id=str(request_id) if request_id is not None else None,
                context=context,
                raw=line,
                sequence=sequence,
            )

        parts = line.split(" - ", 4)
        timestamp: datetime | None = None
        level: str | None = None
        logger: str | None = None
        request_id: str | None = None
        message = line

        if len(parts) >= 4:
            timestamp = _parse_timestamp(parts[0])
            logger = parts[1] or None
            level = _normalize_level(parts[2])
            request_id = parts[3] or None
            message = parts[4] if len(parts) >= 5 else ""
        return LogEntry(
            timestamp=timestamp,
            level=level,
            message=message,
            logger=logger,
            request_id=request_id,
            context={},
            raw=line,
            sequence=sequence,
        )

    def fetch(self, query: LogQuery) -> LogPage:
        entries = list(self._load_entries())
        available_levels = {
            entry.level for entry in entries if entry.level
        }
        filtered = self._apply_filters(entries, query)

        page = max(query.page, 1)
        page_size = max(min(query.page_size, 500), 1)
        offset = (page - 1) * page_size
        paginated = tuple(filtered[offset : offset + page_size])
        total = len(filtered)
        has_next = offset + len(paginated) < total

        generated_at = datetime.now(timezone.utc)
        updated_at = None
        if self._path.exists():
            updated_at = datetime.fromtimestamp(
                self._path.stat().st_mtime,
                tz=timezone.utc,
            )

        return LogPage(
            entries=paginated,
            total=total,
            page=page,
            page_size=page_size,
            available_levels=tuple(sorted(available_levels)),
            has_next=has_next,
            generated_at=generated_at,
            source_path=self._path,
            source_updated_at=updated_at,
        )

    @staticmethod
    def _normalize_query_datetime(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=_log_timezone()).astimezone(timezone.utc)
        return value.astimezone(timezone.utc)

    def tail(
        self,
        query: LogQuery,
        after_sequence: int | None = None,
        after_timestamp: datetime | None = None,
        limit: int = 100,
    ) -> LogStream:
        entries = list(self._load_entries())
        available_levels = {
            entry.level for entry in entries if entry.level
        }

        filtered = self._apply_filters(entries, query)
        after_timestamp = self._normalize_query_datetime(after_timestamp)

        incremental: list[LogEntry] = []
        for entry in filtered:
            if after_sequence is not None and entry.sequence <= after_sequence:
                continue
            if after_timestamp is not None:
                if entry.timestamp is None:
                    continue
                if entry.timestamp <= after_timestamp:
                    continue
            incremental.append(entry)

        max_limit = max(min(limit, 500), 1)
        limited = incremental[:max_limit]
        has_more = len(incremental) > len(limited)

        generated_at = datetime.now(timezone.utc)
        updated_at = None
        if self._path.exists():
            updated_at = datetime.fromtimestamp(
                self._path.stat().st_mtime,
                tz=timezone.utc,
            )

        latest_sequence = limited[0].sequence if limited else after_sequence

        return LogStream(
            entries=tuple(limited),
            latest_sequence=latest_sequence,
            has_more=has_more,
            generated_at=generated_at,
            source_path=self._path,
            source_updated_at=updated_at,
            available_levels=tuple(sorted(available_levels)),
        )

    def _apply_filters(
        self,
        entries: Iterable[LogEntry],
        query: LogQuery,
    ) -> list[LogEntry]:
        levels = {level.upper() for level in query.levels if level}
        start = self._normalize_query_datetime(query.start)
        end = self._normalize_query_datetime(query.end)
        search = query.search.strip().lower() if query.search else None

        filtered: list[LogEntry] = []
        for entry in entries:
            if levels and (entry.level or "").upper() not in levels:
                continue
            if start is not None and entry.timestamp is not None and entry.timestamp < start:
                continue
            if end is not None and entry.timestamp is not None and entry.timestamp > end:
                continue
            if search:
                haystacks: Iterable[str] = (
                    entry.message,
                    entry.logger or "",
                    entry.request_id or "",
                    json.dumps(entry.context, ensure_ascii=False) if entry.context else "",
                )
                combined = " ".join(haystacks).lower()
                if search not in combined:
                    continue
            filtered.append(entry)

        filtered.sort(
            key=lambda entry: (
                (
                    (
                        entry.timestamp
                        if entry.timestamp.tzinfo is not None
                        else entry.timestamp.replace(tzinfo=timezone.utc)
                    ).timestamp()
                    if entry.timestamp is not None
                    else float("-inf")
                ),
                entry.sequence,
            ),
            reverse=True,
        )
        return filtered


def discover_log_files(base_directory: Path) -> dict[str, Path]:
    """Return a mapping of module names to log file paths within ``base_directory``."""

    discovered: dict[str, Path] = {}
    if not base_directory.exists():
        return discovered

    for child in sorted(base_directory.iterdir()):
        if child.is_dir():
            module = child.name
            candidate = child / f"{module}.log"
            if candidate.exists():
                discovered[module] = candidate
                continue
            alternatives = LogFileTool.find_logs_in_directory(child)
            if alternatives:
                discovered[module] = alternatives[0]
        elif child.is_file() and child.suffix == ".log":
            discovered[child.stem] = child
    return discovered


class AggregateLogReader:
    """Aggregate log entries from multiple :class:`LogReader` sources."""

    def __init__(self, readers: Iterable[tuple[str, LogReader]]) -> None:
        self._sources: tuple[tuple[str, LogReader], ...] = tuple(
            sorted(((name, reader) for name, reader in readers), key=lambda item: item[0])
        )

    def _collect_entries(self, query: LogQuery) -> tuple[list[LogEntry], set[str], list[Path], list[datetime]]:
        aggregated: list[LogEntry] = []
        available_levels: set[str] = set()
        paths: list[Path] = []
        updated_at_values: list[datetime] = []

        for index, (module, reader) in enumerate(self._sources):
            entries = list(reader._load_entries())
            for entry in entries:
                if entry.level:
                    available_levels.add(entry.level.upper())
            filtered = reader._apply_filters(entries, query)
            offset = index * _SEQUENCE_OFFSET
            for entry in filtered:
                aggregated.append(replace(entry, sequence=offset + entry.sequence, source_module=module))
            paths.append(reader.path)
            if reader.path.exists():
                updated_at = datetime.fromtimestamp(
                    reader.path.stat().st_mtime,
                    tz=timezone.utc,
                )
                updated_at_values.append(updated_at)

        aggregated.sort(
            key=lambda entry: (
                (
                    (
                        entry.timestamp
                        if entry.timestamp.tzinfo is not None
                        else entry.timestamp.replace(tzinfo=timezone.utc)
                    ).timestamp()
                    if entry.timestamp is not None
                    else float("-inf")
                ),
                entry.sequence,
            ),
            reverse=True,
        )
        return aggregated, available_levels, paths, updated_at_values

    def fetch(self, query: LogQuery) -> AggregateLogPage:
        aggregated, levels, paths, updated_at_values = self._collect_entries(query)

        page = max(query.page, 1)
        page_size = max(min(query.page_size, 500), 1)
        offset = (page - 1) * page_size
        paginated = tuple(aggregated[offset : offset + page_size])
        total = len(aggregated)
        has_next = offset + len(paginated) < total

        generated_at = datetime.now(timezone.utc)
        source_updated_at = max(updated_at_values) if updated_at_values else None

        return AggregateLogPage(
            entries=paginated,
            total=total,
            page=page,
            page_size=page_size,
            available_levels=tuple(sorted(levels)),
            has_next=has_next,
            generated_at=generated_at,
            source_paths=tuple(paths),
            source_updated_at=source_updated_at,
        )

    def tail(
        self,
        query: LogQuery,
        after_sequence: int | None = None,
        after_timestamp: datetime | None = None,
        limit: int = 100,
    ) -> AggregateLogStream:
        aggregated, levels, paths, updated_at_values = self._collect_entries(query)
        after_timestamp = LogReader._normalize_query_datetime(after_timestamp)

        filtered: list[LogEntry] = []
        for entry in aggregated:
            if after_sequence is not None and entry.sequence <= after_sequence:
                continue
            if after_timestamp is not None:
                if entry.timestamp is None:
                    continue
                if entry.timestamp <= after_timestamp:
                    continue
            filtered.append(entry)

        max_limit = max(min(limit, 500), 1)
        limited = tuple(filtered[:max_limit])
        has_more = len(filtered) > len(limited)

        generated_at = datetime.now(timezone.utc)
        source_updated_at = max(updated_at_values) if updated_at_values else None

        latest_sequence = limited[0].sequence if limited else after_sequence

        return AggregateLogStream(
            entries=limited,
            latest_sequence=latest_sequence,
            has_more=has_more,
            generated_at=generated_at,
            source_paths=tuple(paths),
            source_updated_at=source_updated_at,
            available_levels=tuple(sorted(levels)),
        )
_SEQUENCE_OFFSET = 1_000_000_000


@dataclass(slots=True, frozen=True)
class AggregateLogPage:
    """Paginated log entries aggregated from multiple sources."""

    entries: tuple[LogEntry, ...]
    total: int
    page: int
    page_size: int
    available_levels: tuple[str, ...]
    has_next: bool
    generated_at: datetime
    source_paths: tuple[Path, ...]
    source_updated_at: datetime | None


@dataclass(slots=True, frozen=True)
class AggregateLogStream:
    """Incremental log entries aggregated from multiple sources."""

    entries: tuple[LogEntry, ...]
    latest_sequence: int | None
    has_more: bool
    generated_at: datetime
    source_paths: tuple[Path, ...]
    source_updated_at: datetime | None
    available_levels: tuple[str, ...]
