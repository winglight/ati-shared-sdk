"""Local market data storage utilities for indexing and backfill coordination."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Mapping, Sequence
from uuid import uuid4

try:  # pragma: no cover - import guard mirrors ``parquet_io`` helpers
    import pyarrow as pa  # type: ignore[import-untyped]
    import pyarrow.parquet as pq  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - optional dependency
    pa = None  # type: ignore[assignment]
    pq = None  # type: ignore[assignment]

if TYPE_CHECKING:  # pragma: no cover - typing helpers
    import pyarrow as pa  # type: ignore[no-redef]
    import pyarrow.parquet as pq  # type: ignore[no-redef]

try:  # pragma: no cover - optional queue manager dependency
    from ati_shared_sdk.queue_manager.queue import TaskQueue
except ModuleNotFoundError:  # pragma: no cover - fallback when running inside repo
    from ati_shared_sdk.queue_manager.queue import TaskQueue  # type: ignore[no-redef]

from ati_shared_sdk.common.market_data import aggregate_records

LOGGER = logging.getLogger(__name__)

__all__ = [
    "HistoricalBar",
    "HistoricalDataProvider",
    "IndexedFile",
    "LocalDataIndexer",
    "BackfillRequest",
    "BackfillScheduler",
    "DataUnavailableError",
]


@dataclass(slots=True, frozen=True)
class HistoricalBar:
    """Represents a single 1-second bar used for historical aggregation."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    def to_record(self, symbol: str) -> dict[str, object]:
        """Convert the bar to a serialisable dictionary."""

        timestamp = _ensure_utc(self.timestamp)
        return {
            "symbol": symbol,
            "timestamp": timestamp,
            "open": float(self.open),
            "high": float(self.high),
            "low": float(self.low),
            "close": float(self.close),
            "volume": float(self.volume),
        }


class DataUnavailableError(LookupError):
    """Raised when cached market data cannot be located on disk."""

    def __init__(self, message: str, *, reason: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.hint = hint


class HistoricalDataProvider:
    """Persist and query bar data stored on disk as Parquet files."""

    def __init__(
        self,
        base_path: str | Path = Path("data/market-data"),
        *,
        schema: "pa.Schema | None" = None,
        indexer: "LocalDataIndexer | None" = None,
    ) -> None:
        pa_module, _ = _require_pyarrow()
        self._base_path = Path(base_path)
        self._base_path.mkdir(parents=True, exist_ok=True)
        self._schema = schema or _default_schema(pa_module)
        self._indexer = indexer
        self._write_lock = asyncio.Lock()

    async def cache_bars(
        self,
        symbol: str,
        bars: Iterable[HistoricalBar | Mapping[str, object]],
        *,
        timeframe: str = "bar_1s",
    ) -> Path:
        """Persist ``bars`` for ``symbol`` and return the written file path."""

        records = _normalise_bars(symbol, bars)
        if not records:
            raise ValueError("bars must contain at least one entry")

        data_type = _normalise_timeframe(timeframe)
        dataset_dir = self._resolve_dataset_dir(data_type, symbol)
        dataset_dir.mkdir(parents=True, exist_ok=True)

        grouped: dict[datetime, list[dict[str, object]]] = {}
        for record in records:
            timestamp = _ensure_utc(record["timestamp"])
            grouped.setdefault(_month_start(timestamp), []).append(record)

        pa_module, pq_module = _require_pyarrow()
        latest_path: Path | None = None
        async with self._write_lock:
            for month_start, month_records in grouped.items():
                month_records.sort(key=lambda item: item["timestamp"])
                file_path = dataset_dir / _build_monthly_filename(
                    symbol, data_type, month_start
                )
                merged = {record["timestamp"]: record for record in month_records}
                if file_path.exists():
                    try:
                        existing = await asyncio.to_thread(
                            _read_filtered_records, file_path, None, None
                        )
                        for record in existing:
                            merged.setdefault(record["timestamp"], record)
                    except Exception:
                        LOGGER.debug(
                            "Failed to read existing bars for %s; overwriting",
                            file_path,
                            exc_info=True,
                        )

                table = pa_module.Table.from_pylist(
                    list(merged.values()),
                    schema=self._schema,
                )
                # ``pyarrow.Table.from_pylist`` may dictionary-encode string columns when
                # ingesting Python ``dict`` objects. This breaks subsequent writes
                # because ``self._schema`` expects a plain ``string`` field for
                # ``symbol``. Casting normalises the table back to the declared schema
                # and avoids ``ArrowTypeError: ... string vs dictionary`` when writing
                # multiple batches for the same symbol.
                if table.schema != self._schema:
                    table = table.cast(self._schema)
                await asyncio.to_thread(pq_module.write_table, table, file_path)
                latest_path = file_path

                for legacy_file in dataset_dir.glob("*.parquet"):
                    if legacy_file == file_path:
                        continue
                    legacy_start, legacy_end = _parse_time_range(legacy_file.stem)
                    if legacy_start is None or legacy_end is None:
                        continue
                    if _month_start(legacy_start) != month_start:
                        continue
                    if _month_start(legacy_end) != month_start:
                        continue
                    with contextlib.suppress(OSError):
                        legacy_file.unlink()

        if self._indexer is not None:
            await self._indexer.invalidate(data_type, symbol=symbol)

        if latest_path is None:  # pragma: no cover - defensive
            raise RuntimeError("Failed to persist monthly bars")
        return latest_path

    async def fetch_bars(
        self,
        symbol: str,
        timeframe: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[dict[str, object]]:
        """Return cached bars for ``symbol`` within ``start``/``end`` (inclusive)."""

        data_type = _normalise_timeframe(timeframe)
        start_utc = _ensure_utc(start) if start is not None else None
        end_utc = _ensure_utc(end) if end is not None else None

        entries = []
        if self._indexer is not None:
            # Use index data when available and avoid synchronous full-dataset
            # scans on the request path.
            entries = await self._indexer.get_ranges(symbol, data_type, refresh=False)
        else:
            entries = await _scan_symbol_directory(self._base_path, data_type, symbol)

        if not entries:
            dataset_dir = self._resolve_dataset_dir(data_type, symbol)
            hint = (
                "Expected cached parquet files under "
                f"{dataset_dir} (timeframe/<symbol>/<YYYY>/<MM>/<DD>). "
                "Run the backfill or live capture service to populate data."
            )
            if not dataset_dir.exists():
                raise DataUnavailableError(
                    (
                        f"No cached data for symbol '{symbol}' using timeframe "
                        f"'{data_type}' (directory {dataset_dir} is missing)."
                    ),
                    reason="dataset_missing",
                    hint=hint,
                )

            parquet_files = list(dataset_dir.rglob("*.parquet"))
            if not parquet_files:
                raise DataUnavailableError(
                    (
                        f"No cached data for symbol '{symbol}' using timeframe "
                        f"'{data_type}' (directory {dataset_dir} contains no parquet files)."
                    ),
                    reason="dataset_empty",
                    hint=hint,
                )

            raise DataUnavailableError(
                (
                    f"No cached data for symbol '{symbol}' using timeframe "
                    f"'{data_type}' (index contains no files but {len(parquet_files)} parquet"
                    " file(s) exist)."
                ),
                reason="index_out_of_date",
                hint=(
                    "Refresh the availability index or restart the market data service "
                    "so it rescans the dataset directory."
                ),
            )

        records: list[dict[str, object]] = []
        for entry in entries:
            if start_utc and entry.end and entry.end < start_utc:
                continue
            if end_utc and entry.start and entry.start > end_utc:
                continue
            batch = await asyncio.to_thread(
                _read_filtered_records,
                entry.path,
                start_utc,
                end_utc,
            )
            records.extend(batch)

        if start_utc or end_utc:
            records = [
                record
                for record in records
                if (start_utc is None or record["timestamp"] >= start_utc)
                and (end_utc is None or record["timestamp"] <= end_utc)
            ]

        if not records:
            window_message = "requested window"
            if start_utc and end_utc:
                window_message = (
                    f"range {start_utc.isoformat()} - {end_utc.isoformat()}"
                )
            elif start_utc:
                window_message = f"start {start_utc.isoformat()}"
            elif end_utc:
                window_message = f"end {end_utc.isoformat()}"

            raise DataUnavailableError(
                (
                    f"No cached bars for symbol '{symbol}' using timeframe '{data_type}' "
                    f"within the {window_message}."
                ),
                reason="window_empty",
                hint="Call /market/availability to inspect the cached time ranges and adjust the query window.",
            )

        records.sort(key=lambda item: item["timestamp"])
        deduped: dict[datetime, dict[str, object]] = {}
        for record in records:
            timestamp = _ensure_utc(record["timestamp"])
            deduped[timestamp] = record
        ordered = [deduped[key] for key in sorted(deduped.keys())]
        return ordered

    async def aggregate_bars(
        self,
        symbol: str,
        interval: timedelta,
        duration: timedelta,
        *,
        timeframe: str = "bar_1s",
        end: datetime | None = None,
    ) -> list[dict[str, object]]:
        """Aggregate cached bars into ``interval`` buckets covering ``duration``."""

        if interval.total_seconds() <= 0:
            raise ValueError("interval must be greater than zero seconds")
        if duration.total_seconds() <= 0:
            raise ValueError("duration must be greater than zero seconds")

        end_utc = _ensure_utc(end) if end is not None else datetime.now(UTC)
        start_utc = end_utc - duration

        source = await self.fetch_bars(symbol, timeframe, start=start_utc, end=end_utc)
        if not source:
            return []

        aggregated_buckets = aggregate_records(
            source,
            symbol=symbol,
            interval=interval,
            timestamp_getter=lambda record: _ensure_utc(record["timestamp"]),
            start=start_utc,
            end=end_utc,
        )
        duration_seconds = interval.total_seconds()
        result: list[dict[str, object]] = []
        for bucket in aggregated_buckets:
            start_value = bucket.get("start")
            if not isinstance(start_value, datetime):
                continue
            timestamp_value = _ensure_utc(start_value)
            result.append(
                {
                    "symbol": symbol,
                    "timestamp": timestamp_value,
                    "open": float(bucket.get("open", 0.0)),
                    "high": float(bucket.get("high", 0.0)),
                    "low": float(bucket.get("low", 0.0)),
                    "close": float(bucket.get("close", 0.0)),
                    "volume": float(bucket.get("volume", 0.0)),
                    "duration_seconds": duration_seconds,
                }
            )

        return result

    def _resolve_dataset_dir(self, data_type: str, symbol: str) -> Path:
        normalised_symbol = _normalise_symbol_component(symbol)
        base = self._base_path / data_type
        preferred = base / normalised_symbol
        legacy = base / f"symbol={normalised_symbol}"
        if preferred.exists():
            return preferred
        if legacy.exists():
            return legacy
        return preferred


@dataclass(slots=True)
class IndexedFile:
    """Represents a cached Parquet file along with inferred time range metadata."""

    symbol: str
    data_type: str
    start: datetime | None
    end: datetime | None
    path: Path
    size_bytes: int
    updated_at: datetime


class LocalDataIndexer:
    """Scan ``data/market-data`` and expose file availability information."""

    def __init__(self, base_path: str | Path = Path("data/market-data")) -> None:
        self._base_path = Path(base_path)
        self._base_path.mkdir(parents=True, exist_ok=True)
        self._index: dict[str, dict[str, list[IndexedFile]]] = {}
        self._lock = asyncio.Lock()
        self._loaded: set[str] = set()

    @property
    def base_path(self) -> Path:
        return self._base_path

    async def scan_directory(self, data_type: str) -> dict[str, list[IndexedFile]]:
        """Force refresh for ``data_type`` and return the indexed mapping."""

        await self._refresh(data_type)
        async with self._lock:
            return {symbol: list(entries) for symbol, entries in self._index.get(data_type, {}).items()}

    async def get_ranges(
        self,
        symbol: str,
        data_type: str,
        *,
        refresh: bool = False,
    ) -> list[IndexedFile]:
        """Return indexed files for ``symbol`` and ``data_type``."""

        normalised_symbol = _normalise_symbol_component(symbol)
        if refresh:
            await self._refresh(data_type)
        elif data_type not in self._loaded:
            async with self._lock:
                symbol_map = self._index.get(data_type, {})
                cached = symbol_map.get(normalised_symbol)
                if cached is not None:
                    return list(cached)

            entries = await asyncio.to_thread(
                self._scan_symbol_entries,
                data_type,
                normalised_symbol,
            )
            async with self._lock:
                symbol_map = self._index.setdefault(data_type, {})
                symbol_map[normalised_symbol] = entries
            return list(entries)

        async with self._lock:
            symbol_map = self._index.get(data_type, {})
            return list(symbol_map.get(normalised_symbol, []))

    async def query_availability(
        self,
        symbol: str,
        data_type: str,
        *,
        refresh: bool = False,
    ) -> dict[str, object]:
        """Summarise overall availability for ``symbol``."""

        normalised_type = _normalise_timeframe(data_type)
        entries = await self.get_ranges(symbol, normalised_type, refresh=refresh)
        base_payload: dict[str, object] = {
            "symbol": symbol,
            "data_type": normalised_type,
            "file_count": len(entries),
            "total_size": 0,
            "start": None,
            "end": None,
            "status": "missing",
            "suggested_start": None,
            "suggested_end": None,
            "pending_backfill": False,
            "backfill_job_id": None,
        }

        if not entries:
            window = _suggest_backfill_window(normalised_type)
            now = datetime.now(UTC)
            suggested_start = now - window
            base_payload.update(
                {
                    "suggested_start": suggested_start.isoformat(),
                    "suggested_end": now.isoformat(),
                }
            )
            return base_payload

        starts = [entry.start for entry in entries if entry.start is not None]
        ends = [entry.end for entry in entries if entry.end is not None]
        total_size = sum(entry.size_bytes for entry in entries)

        base_payload.update(
            {
                "total_size": total_size,
                "start": min(starts).isoformat() if starts else None,
                "end": max(ends).isoformat() if ends else None,
                "status": "ready",
            }
        )
        return base_payload

    async def invalidate(self, data_type: str, *, symbol: str | None = None) -> None:
        """Invalidate cached metadata for ``data_type``."""

        async with self._lock:
            if symbol is None:
                self._index.pop(data_type, None)
                self._loaded.discard(data_type)
            else:
                normalised_symbol = _normalise_symbol_component(symbol)
                symbol_map = self._index.get(data_type)
                if symbol_map is not None:
                    symbol_map.pop(normalised_symbol, None)

    async def _refresh(self, data_type: str) -> None:
        mapping = await asyncio.to_thread(self._scan_data_type, data_type)
        async with self._lock:
            self._index[data_type] = mapping
            self._loaded.add(data_type)

    def _scan_symbol_entries(
        self,
        data_type: str,
        normalised_symbol: str,
    ) -> list[IndexedFile]:
        base = self._base_path / data_type
        candidates = (
            base / normalised_symbol,
            base / f"symbol={normalised_symbol}",
        )
        entries: list[IndexedFile] = []

        for symbol_dir in candidates:
            if not symbol_dir.exists() or not symbol_dir.is_dir():
                continue

            symbol = _extract_symbol(symbol_dir.name)
            for file_path in symbol_dir.rglob("*.parquet"):
                start, end = _parse_time_range(file_path.stem)
                if start is None or end is None:
                    start, end = _infer_parquet_time_range(file_path)
                stat = file_path.stat()
                if stat.st_size == 0:
                    continue
                entries.append(
                    IndexedFile(
                        symbol=symbol,
                        data_type=data_type,
                        start=start,
                        end=end,
                        path=file_path,
                        size_bytes=stat.st_size,
                        updated_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
                    )
                )

        entries.sort(
            key=lambda item: (
                item.start or datetime.min.replace(tzinfo=UTC),
                item.updated_at,
            )
        )
        return entries

    def _scan_data_type(self, data_type: str) -> dict[str, list[IndexedFile]]:
        base = self._base_path / data_type
        result: dict[str, list[IndexedFile]] = {}
        if not base.exists():
            return result

        for symbol_dir in base.iterdir():
            if not symbol_dir.is_dir():
                continue
            symbol = _extract_symbol(symbol_dir.name)
            entries: list[IndexedFile] = []
            for file_path in symbol_dir.rglob("*.parquet"):
                start, end = _parse_time_range(file_path.stem)
                if start is None or end is None:
                    start, end = _infer_parquet_time_range(file_path)
                stat = file_path.stat()
                if stat.st_size == 0:
                    continue
                entries.append(
                    IndexedFile(
                        symbol=symbol,
                        data_type=data_type,
                        start=start,
                        end=end,
                        path=file_path,
                        size_bytes=stat.st_size,
                        updated_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
                    )
                )
            if entries:
                entries.sort(
                    key=lambda item: (
                        item.start or datetime.min.replace(tzinfo=UTC),
                        item.updated_at,
                    )
                )
                existing = result.get(symbol)
                if existing is not None:
                    merged = existing + entries
                    merged.sort(
                        key=lambda item: (
                            item.start or datetime.min.replace(tzinfo=UTC),
                            item.updated_at,
                        )
                    )
                    result[symbol] = merged
                else:
                    result[symbol] = entries
        return result


@dataclass(slots=True)
class BackfillRequest:
    """Represents a scheduled backfill range for downstream processing."""

    id: str
    symbol: str
    data_type: str
    start: datetime
    end: datetime
    metadata: dict[str, object]


class BackfillScheduler:
    """Detect gaps in local storage and enqueue backfill jobs."""

    def __init__(
        self,
        indexer: LocalDataIndexer,
        *,
        queue: TaskQueue | None = None,
    ) -> None:
        self._indexer = indexer
        self._queue = queue

    async def detect_missing(
        self,
        symbol: str,
        start: datetime,
        end: datetime,
        data_type: str,
    ) -> list[tuple[datetime, datetime]]:
        """Return time ranges not covered by cached files."""

        start_utc = _ensure_utc(start)
        end_utc = _ensure_utc(end)
        if end_utc < start_utc:
            raise ValueError("end must be greater than or equal to start")

        entries = await self._indexer.get_ranges(symbol, data_type, refresh=True)
        ranges = [
            (entry.start, entry.end)
            for entry in entries
            if entry.start is not None and entry.end is not None
        ]
        ranges.sort(key=lambda item: item[0])

        missing: list[tuple[datetime, datetime]] = []
        cursor = start_utc
        for range_start, range_end in ranges:
            if range_end < cursor:
                continue
            if range_start > end_utc:
                break
            if range_start > cursor:
                missing.append((cursor, min(range_start, end_utc)))
            cursor = max(cursor, range_end)
            if cursor >= end_utc:
                break

        if cursor < end_utc:
            missing.append((cursor, end_utc))

        return missing

    async def submit_backfill(
        self,
        symbol: str,
        data_type: str,
        ranges: Sequence[tuple[datetime, datetime]],
        *,
        metadata: Mapping[str, object] | None = None,
    ) -> list[BackfillRequest]:
        """Create requests for ``ranges`` and enqueue them if a queue is configured."""

        requests: list[BackfillRequest] = []
        payload_meta = dict(metadata or {})

        for start, end in ranges:
            start_utc = _ensure_utc(start)
            end_utc = _ensure_utc(end)
            if end_utc < start_utc:
                raise ValueError("range end must be after range start")
            request = BackfillRequest(
                id=uuid4().hex,
                symbol=symbol,
                data_type=data_type,
                start=start_utc,
                end=end_utc,
                metadata=dict(payload_meta),
            )
            requests.append(request)
            if self._queue is not None:
                payload = {
                    "job_id": request.id,
                    "symbol": symbol,
                    "data_type": data_type,
                    "start": request.start.isoformat(),
                    "end": request.end.isoformat(),
                    "metadata": request.metadata,
                }
                await self._queue.enqueue(payload, message_id=request.id)

        return requests


# ---------------------------------------------------------------------------
# Helper functions


def _require_pyarrow() -> tuple["pa", "pq"]:
    if pa is None or pq is None:  # pragma: no cover - defensive runtime guard
        raise ImportError("pyarrow is required for market data storage operations")
    return pa, pq


def _default_schema(pa_module: "pa") -> "pa.Schema":
    return pa_module.schema(
        [
            pa_module.field("symbol", pa_module.string()),
            pa_module.field("timestamp", pa_module.timestamp("us", tz="UTC")),
            pa_module.field("open", pa_module.float64()),
            pa_module.field("high", pa_module.float64()),
            pa_module.field("low", pa_module.float64()),
            pa_module.field("close", pa_module.float64()),
            pa_module.field("volume", pa_module.float64()),
        ]
    )


def _normalise_bars(
    symbol: str, bars: Iterable[HistoricalBar | Mapping[str, object]]
) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for bar in bars:
        if isinstance(bar, HistoricalBar):
            records.append(bar.to_record(symbol))
        else:
            mapping = dict(bar)
            mapping.setdefault("symbol", symbol)
            mapping["timestamp"] = _ensure_utc(mapping["timestamp"])
            records.append(mapping)

    records.sort(key=lambda item: item["timestamp"])
    return records


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _format_timeframe_token(timeframe: str) -> str:
    text = _normalise_timeframe(timeframe)
    return text.replace("bar_", "")


def _build_monthly_filename(symbol: str, timeframe: str, month_start: datetime) -> str:
    token = month_start.astimezone(UTC).strftime("%Y%m")
    symbol_token = _normalise_symbol_component(symbol)
    timeframe_token = _format_timeframe_token(timeframe)
    return f"{token}_{symbol_token}_{timeframe_token}.parquet"


def _month_start(value: datetime) -> datetime:
    utc = _ensure_utc(value)
    return datetime(utc.year, utc.month, 1, tzinfo=UTC)


def _infer_parquet_time_range(path: Path) -> tuple[datetime | None, datetime | None]:
    try:
        _, pq_module = _require_pyarrow()
        parquet_file = pq_module.ParquetFile(path)
    except Exception:
        return None, None

    try:
        metadata = parquet_file.metadata
        if metadata is None:
            return None, None
        schema = parquet_file.schema
        try:
            ts_index = schema.get_field_index("timestamp")
        except Exception:
            ts_index = -1
        if ts_index < 0:
            return None, None
        min_ts = None
        max_ts = None
        for row_group in range(metadata.num_row_groups):
            column = metadata.row_group(row_group).column(ts_index)
            stats = column.statistics
            if stats is None:
                continue
            group_min = stats.min
            group_max = stats.max
            if group_min is not None:
                parsed = _ensure_utc(group_min)
                min_ts = parsed if min_ts is None else min(min_ts, parsed)
            if group_max is not None:
                parsed = _ensure_utc(group_max)
                max_ts = parsed if max_ts is None else max(max_ts, parsed)
        return min_ts, max_ts
    except Exception:
        return None, None


def _extract_symbol(directory_name: str) -> str:
    if directory_name.startswith("symbol="):
        directory_name = directory_name.split("=", 1)[1]
    return _normalise_symbol_component(directory_name)


def _normalise_symbol_component(symbol: str) -> str:
    text = symbol.strip()
    if not text:
        return text
    return text.replace("/", "_")


def _parse_time_range(stem: str) -> tuple[datetime | None, datetime | None]:
    # Monthly cache format: YYYYMM_<SYMBOL>_<TIMEFRAME>.parquet
    monthly_match = re.match(r"^(?P<ym>\d{6})_.+$", stem)
    if monthly_match:
        ym = monthly_match.group("ym")
        try:
            year = int(ym[:4])
            month = int(ym[4:6])
            start = datetime(year, month, 1, tzinfo=UTC)
            if month == 12:
                next_month = datetime(year + 1, 1, 1, tzinfo=UTC)
            else:
                next_month = datetime(year, month + 1, 1, tzinfo=UTC)
            end = next_month - timedelta(microseconds=1)
            return start, end
        except ValueError:
            return None, None

    parts = stem.split("-")
    if len(parts) < 2:
        return None, None
    start = _try_parse_timestamp(parts[0])
    end = _try_parse_timestamp(parts[1])
    return start, end


def _try_parse_timestamp(token: str) -> datetime | None:
    token = token.strip()
    if not token:
        return None
    formats = [
        "%Y%m%dT%H%M%S",
        "%Y%m%d%H%M%S",
        "%Y-%m-%dT%H:%M:%S",
    ]
    for fmt in formats:
        try:
            parsed = datetime.strptime(token, fmt)
        except ValueError:
            continue
        return parsed.replace(tzinfo=UTC)
    return None


async def _scan_symbol_directory(
    base_path: Path, data_type: str, symbol: str
) -> list[IndexedFile]:
    indexer = LocalDataIndexer(base_path)
    mapping = await indexer.scan_directory(data_type)
    return mapping.get(_normalise_symbol_component(symbol), [])


def _read_filtered_records(
    path: Path,
    start: datetime | None,
    end: datetime | None,
) -> list[dict[str, object]]:
    pa_module, pq_module = _require_pyarrow()
    def _cast_dictionary_columns(table: "pa.Table") -> "pa.Table":
        for index, field in enumerate(table.schema):
            if pa_module.types.is_dictionary(field.type):
                column = table.column(index).cast(pa_module.string())
                table = table.set_column(index, field.name, column)
        return table

    def _read_via_row_groups() -> "pa.Table":
        parquet_file = pq_module.ParquetFile(path)
        chunks: list["pa.Table"] = []
        for row_group in range(parquet_file.num_row_groups):
            try:
                chunk = parquet_file.read_row_group(row_group, use_threads=False)
            except TypeError:
                chunk = parquet_file.read_row_group(row_group)
            chunks.append(_cast_dictionary_columns(chunk))
        if not chunks:
            return pa_module.table({})
        try:
            return pa_module.concat_tables(chunks, promote_options="default")
        except TypeError:  # pragma: no cover - compatibility shim
            return pa_module.concat_tables(chunks, promote=True)

    try:
        try:
            table = pq_module.read_table(path, use_dictionary=False, use_threads=False)
        except TypeError:
            table = pq_module.read_table(path, use_dictionary=False)
        table = _cast_dictionary_columns(table)
    except TypeError:
        # Older versions of pyarrow do not support ``use_dictionary``; fall back to
        # the default behaviour to retain compatibility. If this still raises an
        # ``ArrowTypeError`` we re-read row groups individually to force a schema
        # cast that avoids dictionary fields.
        try:
            try:
                table = pq_module.read_table(path, use_threads=False)
            except TypeError:
                table = pq_module.read_table(path)
            table = _cast_dictionary_columns(table)
        except pa_module.ArrowTypeError:
            table = _read_via_row_groups()
    except pa_module.ArrowTypeError:
        table = _read_via_row_groups()
    records = table.to_pylist()
    for record in records:
        record["timestamp"] = _ensure_utc(record["timestamp"])
    if start is None and end is None:
        return records
    filtered: list[dict[str, object]] = []
    for record in records:
        timestamp = record["timestamp"]
        if start is not None and timestamp < start:
            continue
        if end is not None and timestamp > end:
            continue
        filtered.append(record)
    return filtered


_TIMEFRAME_PATTERN = re.compile(r"^(?:bar_)?(?P<value>\d+)(?P<unit>s|m|h|d|w|mo|y)$", re.IGNORECASE)


def _normalise_timeframe(timeframe: str) -> str:
    timeframe = timeframe.strip()
    if not timeframe:
        raise ValueError("timeframe must be a non-empty string")

    match = _TIMEFRAME_PATTERN.match(timeframe)
    if not match:
        raise ValueError(
            (
                f"Unsupported timeframe '{timeframe}'. Use compact tokens such as "
                "'1s', '5m', '1h', or include the 'bar_' prefix (e.g. 'bar_1m')."
            )
        )

    value = match.group("value")
    unit = match.group("unit").lower()
    return f"bar_{value}{unit}"


def _suggest_backfill_window(data_type: str) -> timedelta:
    """Return a conservative backfill window for ``data_type``."""

    match = _TIMEFRAME_PATTERN.match(data_type)
    if not match:
        return timedelta(days=7)

    unit = match.group("unit").lower()
    unit_windows: dict[str, timedelta] = {
        "s": timedelta(hours=6),
        "m": timedelta(days=2),
        "h": timedelta(days=14),
        "d": timedelta(days=90),
        "w": timedelta(days=180),
        "mo": timedelta(days=365 * 2),
        "y": timedelta(days=365 * 10),
    }
    return unit_windows.get(unit, timedelta(days=7))
