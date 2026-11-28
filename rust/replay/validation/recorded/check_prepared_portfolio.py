"""Compare the prepared shared-account ledger from two independent Arrow streams."""

from datetime import UTC, datetime
import argparse
import asyncio
import hashlib
import json
from math import isclose
from pathlib import Path
import subprocess
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pyarrow as pa

from ati_shared_sdk.common.execution_templates import FeeFill, calculate_fill_fees, resolve_fee_profile
from ati_shared_sdk.common.market_data.preparation import HistoricalMarketDataPipeline
from ati_shared_sdk.common.market_data.read_semantics import BAR_CONTEXT_SOURCE_FIELDS, BAR_READ_SEMANTICS_VERSION, BAR_TIMING_FIELDS
from ati_shared_sdk.common.market_data.references import StudioMarketDataReferenceReader, encode_reference_locator
from ati_shared_sdk.common.pricing_defaults import resolve_index_future_point_value, resolve_min_price_increment
from ati_shared_sdk.common.historical_runtime.shared_portfolio import replay_prepared_portfolio
from ati_shared_sdk.common.rust_historical import run_prepared_portfolio


START = int(datetime(2025, 3, 10, 14, 30, tzinfo=UTC).timestamp())
PROFILE = resolve_fee_profile("fee_profile.ibkr_default.v2")
SCHEMA = pa.schema([
    ("time", pa.int64()), ("open", pa.float64()), ("high", pa.float64()), ("low", pa.float64()),
    ("close", pa.float64()), ("volume", pa.float64()), ("nyCloseSecond", pa.int32()),
])


def signal(key, minute, action, quantity=None, stop=None, target=None, *, start=START):
    return dict(sourceKey=key, time=start + minute * 60, action=action, quantity=quantity,
                stopLoss=stop, takeProfit=target)


def source(folder, symbol, timeframe, data, signals, *, start=START):
    width = int(timeframe.removesuffix("m")) * 60
    rows = []
    for minute, prices in data:
        label = start + minute * 60
        end = datetime.fromtimestamp(label + width, ZoneInfo("America/New_York"))
        rows.append(dict(zip(("open", "high", "low", "close"), prices)) | {
            "time": label, "volume": 10, "nyCloseSecond": end.hour * 3600 + end.minute * 60,
        })
    file = folder / f"{symbol}-{timeframe}.arrow"
    with pa.ipc.new_stream(str(file), SCHEMA) as stream:
        stream.write_batch(pa.RecordBatch.from_pylist(rows, schema=SCHEMA))
    fingerprint = dict(sha256=hashlib.sha256(file.read_bytes()).hexdigest(), rowCount=len(rows),
                       start=rows[0]["time"], endExclusive=rows[-1]["time"] + width)
    point_value = resolve_index_future_point_value(symbol)
    tick_size = resolve_min_price_increment(symbol, sec_type="FUT")
    fee = calculate_fill_fees(PROFILE, FeeFill(product=symbol, assetClass="FUT", side="buy",
                                                quantity=1, price=100)).total
    return (dict(symbol=symbol, timeframe=timeframe, file=file.name, fingerprint=fingerprint,
                 pointValue=float(point_value), tickSize=float(tick_size), feePerContract=float(fee),
                 signals=signals), rows)


def fixture(folder, capacity, maximum):
    mnq, mnq_rows = source(folder, "MNQ", "5m", [
        (0, (100, 101, 99, 100)),
        (5, (100, 106, 93, 101)),  # Two protective levels touch, but the stop wins at minute 10.
        (10, (100, 101, 99, 100)),
        (15, (100, 101, 99, 100)),
    ], [
        signal("mnq-long", 5, "BUY", 2, 94, 104),
        signal("mnq-short", 10, "SELL", 1, 107, 90),
        signal("mnq-exit", 15, "EXIT_SHORT"),
    ])
    mes, mes_rows = source(folder, "MES", "1m", [
        (minute, (220, 221, 219, 220)) if minute != 7 else (minute, (220, 221, 217, 218))
        for minute in range(20) if minute != 12  # A pending order waits for the next observed MES open.
    ], [
        signal("mes-short", 6, "SELL", 1, 223, 218),
        signal("mes-long", 12, "BUY", 3, 218, 225),
        signal("mes-exit", 16, "EXIT_LONG"),
        signal("mes-terminal", 20, "SELL", 1),
    ])
    return (dict(schema="ati-prepared-shared-account.v1", start=START, end=START + 1200, initialCash=100_000.0,
                 maxOpenPositions=capacity, maxDailyEntries=maximum, slippageTicks=0.5, sources=[mnq, mes]),
            {"MNQ": mnq_rows, "MES": mes_rows})


def cross_date_fixture(folder):
    start = int(datetime(2025, 3, 10, 23, 50, tzinfo=UTC).timestamp())
    mnq, mnq_rows = source(folder, "MNQ", "5m", [
        (minute, (100, 101, 99, 100)) for minute in (0, 15, 20)
    ], [signal("mnq-pending-cross-date", 5, "BUY", 1, start=start)], start=start)
    mes, mes_rows = source(folder, "MES", "1m", [
        (minute, (220, 221, 219, 220)) for minute in (9, 10, 11)
    ], [signal("mes-first-fill", 10, "BUY", 1, start=start)], start=start)
    return (dict(schema="ati-prepared-shared-account.v1", start=start, end=start + 1500, initialCash=100_000.0,
                 maxOpenPositions=2, maxDailyEntries=1, slippageTicks=0.5, sources=[mnq, mes]),
            {"MNQ": mnq_rows, "MES": mes_rows})


def decimal_tick_fixture(folder):
    mnq, mnq_rows = source(folder, "MNQ", "5m", [
        (0, (200, 201, 199, 200)),
    ], [])
    m2k, m2k_rows = source(folder, "M2K", "1m", [
        (0, (100.2, 100.3, 100.2, 100.3)),
        (1, (100.2, 100.4, 100.1, 100.2)),  # The low equals the stop at a decimal increment.
        (2, (100.2, 100.3, 100.2, 100.3)),
    ], [signal("m2k-decimal-stop", 1, "BUY", 1, 100.1)])
    return (dict(schema="ati-prepared-shared-account.v1", start=START, end=START + 300, initialCash=100_000.0,
                 maxOpenPositions=2, maxDailyEntries=None, slippageTicks=0.5, sources=[mnq, m2k]),
            {"MNQ": mnq_rows, "M2K": m2k_rows})


def verify(reference, actual, path="$"):
    if isinstance(reference, dict) and isinstance(actual, dict):
        assert reference.keys() == actual.keys(), path
        for key, value in reference.items():
            verify(value, actual[key], f"{path}.{key}")
    elif isinstance(reference, list) and isinstance(actual, list):
        assert len(reference) == len(actual), path
        for index, (expected, received) in enumerate(zip(reference, actual, strict=True)):
            verify(expected, received, f"{path}[{index}]")
    elif isinstance(reference, float) and type(actual) in {float, int}:
        assert isclose(reference, actual, rel_tol=0, abs_tol=1e-9), (path, reference, actual)
    else:
        assert reference == actual, (path, reference, actual)


async def run_with_redis(binary, folder, plan, bars, socket):
    from redis.asyncio import Redis

    fields = ["timestamp", "open", "high", "low", "close", "volume"]
    metadata = {b"ati.read_semantics": BAR_READ_SEMANTICS_VERSION.encode(),
                b"ati.requested_fields": json.dumps(fields + [*BAR_TIMING_FIELDS, *BAR_CONTEXT_SOURCE_FIELDS]).encode()}
    market_keys = ("datasetStartTimes", "datasetEndTimes", "sourceDatasetVersions", "sourceManifestHashes", "datasetRowCounts")
    start = datetime.fromtimestamp(plan["start"], UTC).isoformat()
    end = datetime.fromtimestamp(plan["end"], UTC).isoformat()
    coverage = {key: {} for key in market_keys}
    coverage.update(schemaVersion="studio-market-data-reference.v1", startTime=start, endTime=end,
                    referencePreparationComplete=True, sourceIdentityPinned=True, endExclusive=True,
                    readSemanticsVersion=BAR_READ_SEMANTICS_VERSION, datasets=[], references=[])
    reads = []
    async with Redis(unix_socket_path=str(socket)) as redis:
        for source in plan["sources"]:
            symbol, timeframe = source["symbol"], source["timeframe"]
            market = f"{symbol}|{timeframe}"
            labels = [row["time"] for row in bars[symbol]]
            version = "local-portfolio-" + source["fingerprint"]["sha256"]
            coverage["datasets"].append({"symbol": symbol, "timeframe": timeframe})
            coverage["datasetStartTimes"][market] = datetime.fromtimestamp(labels[0], UTC).isoformat()
            coverage["datasetEndTimes"][market] = end
            coverage["sourceDatasetVersions"][market] = version
            coverage["sourceManifestHashes"][market] = source["fingerprint"]["sha256"]
            coverage["datasetRowCounts"][market] = len(labels)
            batch = pa.record_batch([pa.array(labels, type=pa.timestamp("s", tz="UTC")),
                *(pa.array([row[key] for row in bars[symbol]], type=pa.float64()) for key in fields[1:])], names=fields)
            batch = batch.replace_schema_metadata(metadata)
            for begin in range(0, batch.num_rows, 4):
                section = batch.slice(begin, 4)
                storage = pa.BufferOutputStream()
                with pa.ipc.new_stream(storage, section.schema) as writer:
                    writer.write_batch(section)
                payload = storage.getvalue().to_pybytes()
                checksum = hashlib.sha256(payload).hexdigest()
                redis_key = "cloud:studio-md:query:payload:" + checksum
                await redis.set(redis_key, payload, ex=600)
                coverage["references"].append({"datasetKey": market, "checksum": checksum, "redisKey": redis_key,
                    "rowCount": section.num_rows, "metadata": {
                        "chunkStartTime": section.column(0)[0].as_py().isoformat(),
                        "chunkEndTime": section.column(0)[-1].as_py().isoformat(), "sourceDatasetVersion": version,
                        "sourceManifestHash": source["fingerprint"]["sha256"], "readSemanticsVersion": BAR_READ_SEMANTICS_VERSION,
                    }})

        class Manager:
            async def get_client(self):
                return redis

        pipeline = HistoricalMarketDataPipeline(query_client=None, cache_reader=StudioMarketDataReferenceReader(Manager()))
        pending = SimpleNamespace(market_data_snapshot_locator=encode_reference_locator(coverage),
                                  end_time=datetime.fromtimestamp(plan["end"], UTC))

        async def read_batches(symbol, timeframe):
            reads.append((symbol, timeframe))
            async for batch in pipeline.iter_rust_studio_bars(pending, symbol, timeframe, columnar=timeframe == "5m"):
                yield batch

        transport_plan = plan | {"sources": [{key: value for key, value in source.items() if key not in {"file", "fingerprint"}}
                                            for source in plan["sources"]]}
        streamed = await run_prepared_portfolio(binary.resolve(), folder / "rust-redis.json", plan=transport_plan,
                                                read_batches=read_batches)
    assert reads == [(source["symbol"], source["timeframe"]) for source in plan["sources"]]
    return streamed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--redis-socket", type=Path)
    args = parser.parse_args()
    args.output.mkdir()
    for case, capacity, maximum in [
        ("shared-capacity", 1, None), ("concurrent-holdings", 2, None), ("daily-limit", 2, 2),
        ("gross-limit", 2, None), ("symbol-limit", 2, None), ("long-only", 2, None),
        ("notional-limit", 2, None), ("window-limit", 2, None),
        ("cross-date-fill", 2, 1), ("decimal-tick", 2, None),
    ]:
        folder = args.output / case
        folder.mkdir()
        if case == "cross-date-fill":
            plan, bars = cross_date_fixture(folder)
        elif case == "decimal-tick":
            plan, bars = decimal_tick_fixture(folder)
        else:
            plan, bars = fixture(folder, capacity, maximum)
        if case == "gross-limit":
            plan["hardLimits"] = {"maxGrossLeverage": 0.014}
        elif case == "symbol-limit":
            plan["hardLimits"] = {"maxPositionFraction": 0.012}
        elif case == "long-only":
            plan["hardLimits"] = {"allowShort": False}
        elif case == "notional-limit":
            plan["entryRules"] = [{"type": "max_notional", "ruleId": "limits.maximum_order_notional", "maximum": 210.0}]
        elif case == "window-limit":
            plan["entryRules"] = [{"type": "time_window_gate", "ruleId": "limits.frozen_window", "windows": [{
                "startUtcStandard": "15:35", "endUtcStandard": "15:36", "startUtcDaylight": "14:35", "endUtcDaylight": "14:36",
            }]}]
        manifest, report = folder / "manifest.json", folder / "rust.json"
        manifest.write_text(json.dumps(plan, indent=2))
        expected = replay_prepared_portfolio(plan, bars)
        (folder / "python.json").write_text(json.dumps(expected, indent=2))
        subprocess.run([str(args.binary.resolve()), "prepared-portfolio", manifest, report], check=True)
        native = json.loads(report.read_text())
        verify(expected, native)
        if args.redis_socket is not None:
            verify(expected, asyncio.run(run_with_redis(args.binary, folder, plan, bars, args.redis_socket)))
        if case == "shared-capacity":
            block = next(event for event in native["events"] if event["sourceSignalKey"] == "mes-short" and event["kind"] == "BLOCK")
            assert block["facts"]["reason"] == "max_open_positions" and block["time"] == START + 360
            assert native["tradeList"][0]["exitReason"] == "stop_loss"
        elif case == "concurrent-holdings":
            assert any(
                a["symbol"] != b["symbol"] and max(a["entryTime"], b["entryTime"]) < min(a["exitTime"], b["exitTime"])
                for a in native["tradeList"] for b in native["tradeList"]
            )
            assert next(t for t in native["tradeList"] if t["sourceSignalKey"] == "mes-long")["entryTime"] == START + 13 * 60
            assert any(e["facts"].get("state") == "END_OF_WINDOW" for e in native["events"])
        elif case == "daily-limit":
            assert any(e["facts"].get("reason") == "daily_trade_limit" for e in native["events"])
        elif case in {"gross-limit", "symbol-limit", "long-only"}:
            key, reason = {
                "gross-limit": ("mes-short", "maxGrossLeverage_exceeded"),
                "symbol-limit": ("mes-long", "maxPositionFraction_exceeded"),
                "long-only": ("mes-short", "short_entries_prohibited"),
            }[case]
            assert any(e["kind"] == "ORDER_TERMINAL" and e["sourceSignalKey"] == key
                       and e["facts"].get("reason") == reason for e in native["events"])
        elif case == "notional-limit":
            assert any(e["kind"] == "BLOCK" and e["sourceSignalKey"] == "mes-short"
                       and e["facts"] == {"reason": "max_notional", "ruleId": "limits.maximum_order_notional"}
                       for e in native["events"])
        elif case == "window-limit":
            assert any(e["kind"] == "BLOCK" and e["sourceSignalKey"] == "mnq-long"
                       and e["facts"] == {"reason": "time_window_gate", "ruleId": "limits.frozen_window"}
                       for e in native["events"])
        elif case == "cross-date-fill":
            [terminal] = [event for event in native["events"] if event["sourceSignalKey"] == "mnq-pending-cross-date"
                          and event["kind"] == "ORDER_TERMINAL"]
            assert terminal["facts"] == {"state": "REJECTED", "reason": "daily_trade_limit"}
            assert native["filledEntriesByUtcDate"] == {"2025-03-11": 1}
        else:
            [trade] = native["tradeList"]
            assert (trade["symbol"], trade["exitReason"], trade["exitTime"]) == ("M2K", "stop_loss", START + 120)
        print(json.dumps(dict(case=case, businessEvents=len(native["events"]), trades=len(native["tradeList"]),
                              equityObservations=len(native["equityCurve"]), reportParity=True,
                              redisParity=args.redis_socket is not None)), flush=True)
    plan["sources"][1]["fingerprint"]["sha256"] = "0" * 64
    corrupted = folder / "corrupted-manifest.json"
    corrupted.write_text(json.dumps(plan, indent=2))
    rejected = folder / "rejected.json"
    result = subprocess.run([str(args.binary.resolve()), "prepared-portfolio", corrupted, rejected],
                            capture_output=True, text=True, check=False)
    assert result.returncode != 0 and "source hash changed" in result.stderr and not rejected.exists(), result


if __name__ == "__main__":
    main()
