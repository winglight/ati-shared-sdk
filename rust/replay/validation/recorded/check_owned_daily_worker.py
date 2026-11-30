"""Compare Studio reports using source-owned daily bars on isolated Redis."""

import argparse
import asyncio
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "tests"))

import pyarrow as pa
from redis.asyncio import Redis
from ati_shared_sdk.common.market_data.read_semantics import BAR_CONTEXT_SOURCE_FIELDS, BAR_READ_SEMANTICS_VERSION, BAR_TIMING_FIELDS
from check_single_clock_worker import PreparedData, compare, execute, transport_receipt, studio
from freeze_single_clock_task import packet_for
from test_daily_clock_replay import dt, harness, source


async def run(args):
    output = args.output
    output.mkdir(parents=True)
    first, half_day = args.first, args.half_day
    _, _, definition, _, _, _ = harness(first, half_day)
    workflow = definition.model_dump(mode="json", by_alias=True, exclude_none=True)
    if not args.legacy_pack:
        features = next(node for node in workflow["nodes"] if node["type"] == "feature.indicator_pack")
        features["config"] = {"version": "indicator_pack.v2", "features": [
            {"type": "hma", "params": {"length": 4}, "outputs": ["hma"]},
            {"type": "rsi", "params": {"length": 3}, "outputs": ["rsi"]},
            {"type": "atr", "params": {"length": 14}, "outputs": ["atr"]},
        ]}
    all_rows, owner, manifest = source(first, half_day, warmup_days=45)
    score_start = dt(first + 'T00:00:00Z')
    scored = [row for row in all_rows if row['timestamp'] >= score_start][:3]
    end = scored[-1]['timestamp'] + timedelta(days=1)
    rows = [row for row in all_rows if row['timestamp'] < end]
    fixture = output / "fixture"
    fixture.mkdir()
    (fixture / "manifest.json").write_text(json.dumps({"scoreStart": int(score_start.timestamp())}))
    service = studio.FrozenStudioContext(workflow)
    async with Redis(unix_socket_path=str(args.redis_socket)) as redis:
        market = PreparedData(redis, columnar=True)
        key = "MNQ|1d"
        fields = ["open", "high", "low", "close", "volume"]
        daily_columns = ["dailyClockProof", "dailyClockReceipt"]
        requested = ["timestamp", *fields, *BAR_TIMING_FIELDS, *BAR_CONTEXT_SOURCE_FIELDS, *daily_columns]
        data = {
            "timestamp": pa.array([row["timestamp"] for row in rows], type=pa.timestamp("s", tz="UTC")),
            **{name: pa.array([row[name] for row in rows]) for name in fields},
            "isClosed": pa.array([True] * len(rows)),
            **{name: pa.array([json.dumps(row[name]) for row in rows]) for name in daily_columns},
        }
        batch = pa.record_batch(data).replace_schema_metadata({
            b"ati.read_semantics": BAR_READ_SEMANTICS_VERSION.encode(),
            b"ati.requested_fields": json.dumps(requested).encode(),
        })
        buffer = pa.BufferOutputStream()
        with pa.ipc.new_stream(buffer, batch.schema) as transport:
            transport.write_batch(batch)
        payload = buffer.getvalue().to_pybytes()
        checksum = hashlib.sha256(payload).hexdigest()
        redis_key = "cloud:studio-md:query:payload:" + checksum
        await redis.set(redis_key, payload, ex=3600)
        manifest.update({
            "schemaVersion": "studio-market-data-reference.v1",
            "startTime": owner["startTime"], "endTime": end.isoformat(),
            "datasetStartTimes": {key: owner["startTime"]},
            "datasetEndTimes": {key: end.isoformat()},
            "sourceManifestHashes": {key: owner["normalizedMinuteManifestHash"]},
            "datasets": [{"symbol": "MNQ", "timeframe": "1d"}],
            "datasetRowCounts": {key: len(rows)},
            "references": [{
                "datasetKey": key, "checksum": checksum, "redisKey": redis_key, "rowCount": len(rows),
                "metadata": {
                    "chunkStartTime": rows[0]["timestamp"].isoformat(),
                    "chunkEndTime": rows[-1]["timestamp"].isoformat(),
                    "sourceDatasetVersion": owner["sourceVersionId"],
                    "sourceManifestHash": owner["normalizedMinuteManifestHash"],
                    "sourceIdentityPinned": True, "readSemanticsVersion": BAR_READ_SEMANTICS_VERSION,
                },
            }],
        })
        locator = studio.encode_reference_locator(manifest)
        for kind in args.kind or ("backtest", "simulation"):
            packet = packet_for(fixture, workflow, rows, kind)
            packet["request"]["endTime"] = rows[-1]["timestamp"].isoformat()
            packet["request"]["postRunAnalyses"] = {("monteCarlo" if kind == "backtest" else "monteCarloStress"): {"enabled": False}}
            execution = packet["request"]["execution"]
            execution["dailyExecutionClock"] = {
                "schemaVersion":"daily-execution-clock.v1", "ownerRef":owner["dailyClockOwnerRef"],
                "sourceVersionId":owner["sourceVersionId"],
            }
            if args.capacity is not None:
                execution["entryCapacitySpec"] = {
                    "schemaVersion":"historical-entry-capacity.v1", "maxConcurrentEntries": args.capacity,
                    "perEntryQuantity":1, "directionPolicy":"single_direction",
                    "oppositeSignalPolicy":"close_only_when_enabled",
                }
            market.sources.clear()
            market.batch_sizes.clear()
            reference, _ = await execute(args, "python", kind, service, market, packet, locator)
            candidate, _ = await execute(args, "rust", kind, service, market, packet, locator)
            trades = json.loads((output / packet["runId"] / "trades.json").read_text())
            proof = compare(reference, candidate, trades) | transport_receipt(market, [("MNQ", "1d")])
            (output / f"{kind}-parity.json").write_text(json.dumps(proof, indent=2))
            print(kind, proof, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rust_bin", type=Path)
    parser.add_argument("redis_socket", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--first", default="2025-10-10", help="First scored Friday")
    parser.add_argument("--half-day", action="store_true")
    parser.add_argument("--capacity", type=int)
    parser.add_argument("--legacy-pack", action="store_true")
    parser.add_argument("--kind", action="append", choices=("backtest", "simulation"))
    parser.set_defaults(report_only=False)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
