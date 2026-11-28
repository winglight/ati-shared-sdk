"""Freeze independent local IBKR MNQM5 1m, 5m and 15m sources for BBE75."""

import argparse
from datetime import UTC, datetime
import hashlib
import json
import math
from pathlib import Path
from zoneinfo import ZoneInfo

WORKFLOW_DIGEST = "0debd437907feb8bcf549642778c98321a60cc5fb14287e433939f9789502a31"
MONTHS = ("202503", "202504")
SYMBOL = "MNQ"
CONTRACT = "MNQM5"
NY = ZoneInfo("America/New_York")


def arrow_schema(pa):
    return pa.schema([
        ("time", pa.int64()),
        ("open", pa.float64()),
        ("high", pa.float64()),
        ("low", pa.float64()),
        ("close", pa.float64()),
        ("volume", pa.float64()),
        ("nyCloseSecond", pa.int32()),
    ])


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def epoch(value):
    if value.tzinfo is None or value.microsecond or value.second:
        raise ValueError("source must contain timezone-aware whole-minute bars")
    return int(value.timestamp())


def seconds_at_close(timestamp, width):
    close = datetime.fromtimestamp(timestamp + width, NY)
    return close.hour * 3600 + close.minute * 60 + close.second


def read_source(folder, timeframe, width):
    import pyarrow.parquet as pq

    records, files = [], []
    for month in MONTHS:
        path = folder / f"bar_{timeframe}" / f"{month}_{SYMBOL}_{timeframe}.parquet"
        checksum = digest(path)
        data = pq.ParquetFile(path)
        attributes = json.loads(data.schema_arrow.metadata[b"ati.dataset_attributes"])
        if attributes.get("provider") != "ibkr" or attributes.get("qualifiedLocalSymbol") != CONTRACT:
            raise ValueError(f"unexpected contract or provider in {path.name}")
        files.append({"path": str(path.relative_to(folder)), "sha256": checksum, "rows": data.metadata.num_rows})
        for row in data.read(columns=["symbol", "timestamp", "open", "high", "low", "close", "volume"]).to_pylist():
            timestamp = epoch(row["timestamp"])
            prices = [float(row[field]) for field in ("open", "high", "low", "close")]
            first, high, low, close = prices
            volume = float(row["volume"])
            if (row["symbol"] != SYMBOL or timestamp % width != 0
                or datetime.fromtimestamp(timestamp, UTC).strftime("%Y%m") != month
                or records and timestamp <= records[-1][0]
                or any(not math.isfinite(p) or p <= 0 or p % 0.25 for p in prices)
                or low > min(first, close) or high < max(first, close)
                or not math.isfinite(volume) or volume < 0):
                raise ValueError(f"invalid recorded bar in {path.name} at {timestamp}")
            records.append((timestamp, *prices, volume))
        if digest(path) != checksum:
            raise ValueError(f"source changed during freeze: {path.name}")
    return records, files


def write_source(path, rows, width):
    import pyarrow as pa

    schema = arrow_schema(pa)
    count = 0
    batch = []
    with pa.OSFile(str(path), "wb") as sink, pa.ipc.new_stream(sink, schema) as writer:
        for row in rows:
            batch.append((*row, seconds_at_close(row[0], width)))
            count += 1
            if len(batch) == 2048:
                writer.write_batch(pa.RecordBatch.from_arrays(list(map(list, zip(*batch))), schema=schema))
                batch.clear()
        if batch:
            writer.write_batch(pa.RecordBatch.from_arrays(list(map(list, zip(*batch))), schema=schema))
    return {"sha256": digest(path), "rowCount": count}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Read-only MNQ source directory containing bar_1m, bar_5m and bar_15m")
    parser.add_argument("workflow", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if digest(args.workflow) != WORKFLOW_DIGEST:
        raise ValueError("workflow does not match the selected BBE75 C0 snapshot")
    args.output.mkdir(parents=True, exist_ok=False)
    sources, files = {}, []
    for timeframe, width in (("1m", 60), ("5m", 300), ("15m", 900)):
        rows, source_files = read_source(args.source, timeframe, width)
        files.extend(source_files)
        sources[timeframe] = {**write_source(args.output / (timeframe + ".arrow"), rows, width),
                              "start": rows[0][0], "endExclusive": rows[-1][0] + width}
    (args.output / "workflow.json").write_bytes(args.workflow.read_bytes())
    manifest = {
        "schema": "ati-recorded-mtf-replay.v1", "provider": "ibkr", "symbol": SYMBOL,
        "contract": CONTRACT, "workflowSha256": WORKFLOW_DIGEST, "sources": sources,
        "files": files, "coverageStart": max(source["start"] for source in sources.values()),
        "endExclusive": min(source["endExclusive"] for source in sources.values()),
        "scoreStart": int(datetime(2025, 3, 10, tzinfo=UTC).timestamp()),
        "smokeStart": int(datetime(2025, 3, 10, tzinfo=UTC).timestamp()),
        "smokeEnd": int(datetime(2025, 3, 12, tzinfo=UTC).timestamp()),
        "pageSize": 5000,
    }
    with (args.output / "manifest.json").open("x") as stream:
        json.dump(manifest, stream, sort_keys=True, indent=2)
    print(digest(args.output / "manifest.json"), {key: value["rowCount"] for key, value in sources.items()})


if __name__ == "__main__":
    main()
