"""Read-only local coverage and atomic native-format imports; no service/registry writes."""
from __future__ import annotations

import fcntl
import json
import math
import os
import re
import tempfile
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Iterable, Mapping

class LocalDataError(ValueError):
    """Safe, application-owned error code (never provider response text)."""


SAFE_SYMBOL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.=-]{0,79}$")
SAFE_TF = re.compile(r"^(?:bar_)?([1-9][0-9]*[smhd])$")


def symbol_token(value: str) -> str:
    if not SAFE_SYMBOL.fullmatch(value) or value in {".", ".."}:
        raise LocalDataError("invalid_symbol")
    return value


def timeframe_token(value: str) -> str:
    match = SAFE_TF.fullmatch(value)
    if not match:
        raise LocalDataError("unsupported_timeframe")
    return match.group(1)


def utc(value: object) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise LocalDataError("timestamp_must_have_timezone")
    return value.astimezone(UTC)


def _safe_path(root: Path, *parts: str) -> Path:
    result = root
    for part in parts:
        result = result / part
        if result.is_symlink():
            raise LocalDataError("symlink_not_supported")
    return result


def _atomic_bytes(path: Path, content: bytes) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".ati-download-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_native_bars(root: Path, symbol: str, timeframe: str,
                      rows: Iterable[Mapping[str, object]], source: Mapping[str, object]) -> int:
    """Merge by timestamp, fail on unreadable prior data; never delete older shards.

    Source evidence prevents silently stitching different contracts/providers.
    It is an import safety check, not a registration requirement for native reads.
    """
    import pyarrow as pa
    import pyarrow.parquet as pq
    from .storage import _default_schema

    symbol = symbol_token(symbol)
    timeframe = timeframe_token(timeframe)
    root = Path(root).absolute()
    if root.is_symlink():
        raise LocalDataError("symlink_not_supported")
    directory = _safe_path(root, "bar_" + timeframe, symbol)
    grouped: dict[str, dict[datetime, dict[str, object]]] = defaultdict(dict)
    for row in rows:
        timestamp = utc(row["timestamp"])
        record = {"symbol": symbol, "timestamp": timestamp}
        for field in ("open", "high", "low", "close", "volume"):
            value = float(row.get(field, 0) if field == "volume" else row[field])
            if not math.isfinite(value) or (field == "volume" and value < 0):
                raise LocalDataError("invalid_bar_value")
            record[field] = value
        if record["low"] > min(record["open"], record["close"]) or record["high"] < max(record["open"], record["close"]) or record["low"] > record["high"]:
            raise LocalDataError("invalid_ohlc")
        grouped[timestamp.strftime("%Y%m")][timestamp] = record
    if not grouped:
        raise LocalDataError("no_bars_returned")
    directory.mkdir(parents=True, exist_ok=True)
    evidence = json.dumps(dict(source), sort_keys=True, separators=(",", ":"))
    evidence_path = _safe_path(directory, ".ati-source.json")
    lock_path = _safe_path(directory, ".ati-import.lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if evidence_path.exists():
            if evidence_path.read_text() != evidence:
                raise LocalDataError("existing_source_mismatch_use_separate_directory")
        elif any(directory.glob("*.parquet")):
            raise LocalDataError("existing_source_unknown_use_separate_directory")
        # Validate every affected old shard before writing any of them.
        merged = []
        for month, incoming in sorted(grouped.items()):
            path = _safe_path(directory, f"{month}_{symbol}_{timeframe}.parquet")
            previous = pq.ParquetFile(path).read().to_pylist() if path.exists() else []
            indexed = {utc(row["timestamp"]): row for row in previous}
            indexed.update(incoming)
            table = pa.Table.from_pylist([indexed[t] for t in sorted(indexed)], schema=_default_schema(pa))
            merged.append((path, table))
        if not evidence_path.exists():
            _atomic_bytes(evidence_path, evidence.encode())
        for path, table in merged:
            fd, temporary = tempfile.mkstemp(prefix=".ati-download-", dir=directory)
            os.close(fd)
            try:
                pq.write_table(table, temporary)
                with open(temporary, "rb") as stream:
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
    return sum(len(rows) for rows in grouped.values())


def local_bar_coverage(root: Path) -> list[dict[str, object]]:
    """Actual observed bounds, not calendar completeness; never creates directories."""
    import pyarrow.parquet as pq

    root = Path(root)
    if not root.exists():
        return []
    if root.is_symlink():
        raise LocalDataError("symlink_not_supported")
    items = []
    for data_dir in sorted(root.iterdir()):
        if data_dir.is_symlink() or not data_dir.is_dir() or not data_dir.name.startswith("bar_"):
            continue
        try:
            timeframe = timeframe_token(data_dir.name)
        except ValueError:
            continue
        for symbol_dir in sorted(data_dir.iterdir()):
            if symbol_dir.is_symlink() or not symbol_dir.is_dir():
                continue
            symbol = symbol_dir.name.removeprefix("symbol=")
            try:
                symbol_token(symbol)
            except ValueError:
                continue
            bounds, count, files, errors = [], 0, 0, 0
            # Native monthly layout plus legacy date partitions. Do not follow symlinks.
            def walk_error(error):
                raise error  # An unreadable partition is not an empty dataset.
            for parent, dirs, names in os.walk(symbol_dir, followlinks=False, onerror=walk_error):
                dirs[:] = [name for name in dirs if not (Path(parent) / name).is_symlink()]
                for name in sorted(names):
                    path = Path(parent) / name
                    if not name.endswith(".parquet") or path.is_symlink():
                        continue
                    files += 1
                    try:
                        parquet = pq.ParquetFile(path)
                        index = parquet.schema_arrow.get_field_index("timestamp")
                        if index < 0:
                            raise LocalDataError("missing_timestamp")
                        file_bounds = []
                        for group in range(parquet.num_row_groups):
                            stats = parquet.metadata.row_group(group).column(index).statistics
                            if stats and stats.has_min_max:
                                file_bounds.extend((utc(stats.min), utc(stats.max)))
                            else:
                                file_bounds.extend(utc(t) for t in parquet.read_row_group(group, columns=["timestamp"]).column("timestamp").to_pylist() if t is not None)
                        if file_bounds:
                            bounds.extend((min(file_bounds), max(file_bounds)))
                        count += parquet.metadata.num_rows
                    except (OSError, ValueError, TypeError, KeyError):
                        errors += 1
            if files:
                items.append({"symbol": symbol, "timeframe": timeframe,
                              "start": min(bounds).isoformat() if bounds else None,
                              "end": max(bounds).isoformat() if bounds else None,
                              "row_count": count, "file_count": files,
                              "status": "unreadable" if errors else "available",
                              "coverage": "observed_bounds",
                              "warnings": ["unreadable_files"] if errors else []})
    merged = {}
    for item in items:
        key = (item["symbol"], item["timeframe"])
        if key not in merged:
            merged[key] = item
            continue
        target = merged[key]
        starts = [value for value in (target["start"], item["start"]) if value]
        ends = [value for value in (target["end"], item["end"]) if value]
        target["start"] = min(starts) if starts else None
        target["end"] = max(ends) if ends else None
        target["row_count"] += item["row_count"]
        target["file_count"] += item["file_count"]
        target["warnings"] = sorted(set(target["warnings"] + item["warnings"]))
        if item["status"] == "unreadable":
            target["status"] = "unreadable"
    return [merged[key] for key in sorted(merged)]
