"""Compare the existing Studio worker bodies using the same pinned local Redis bars."""

import argparse
import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
from time import perf_counter

from redis.asyncio import Redis

from check_single_clock_report import compare
from freeze_single_clock_task import packet_for, read_bars
import validate_local_rust_studio as studio


class PreparedData(studio.HistoricalMarketDataPipeline):
    def __init__(self, redis):
        super().__init__(query_client=None, cache_reader=studio.StudioMarketDataReferenceReader(studio.RedisManager(redis)))
        self.sources = []
        self.batch_sizes = []

    async def iter_rust_studio_bars(self, request, symbol, timeframe):
        self.sources.append((symbol, timeframe))
        async for batch in super().iter_rust_studio_bars(request, symbol, timeframe):
            self.batch_sizes.append(len(batch))
            yield batch


async def execute(args, implementation, kind, service, market, packet, locator):
    payload = packet["request"] | {"marketDataSnapshotLocator": locator}
    request = studio.KIND_REQUESTS[kind].model_validate(payload)
    run_id = packet["runId"]
    held = packet["summary"] | {"symbols": ["MNQ"], "startTime": request.start_time, "endTime": request.end_time}
    evidence_root = None if args.report_only else args.output
    adapter = studio.RustHistoricalWorker(args.rust_bin, evidence_root=evidence_root) if implementation == "rust" else None
    if adapter:
        await adapter.check_request(kind, service.workflow, request)
    journal = studio.BacktestJournal() if kind == "backtest" else None
    backtest = studio.StudioBacktestRunner(service, repository=journal, historical_market_data=market,
                                          rust_historical_worker=adapter)
    start = perf_counter()
    if kind == "backtest":
        summary = studio.StudioBacktestRunSummary.model_validate(held)
        backtest._runs[run_id] = studio._RunState(request=request, summary=summary)
        await backtest._run(run_id)
    else:
        summary = studio.StudioSimulationRunSummary.model_validate(held)
        journal = studio.SimulationJournal(request, summary)
        simulation = studio.StudioSimulationRunner(service, journal, backtest_runner=backtest,
                                                     historical_market_data=market, rust_historical_worker=adapter)
        await simulation._run(run_id)
    if summary.status not in {"completed", "passed"} or journal.report is None:
        raise ValueError(f"{implementation} {kind} {summary.status}: {summary.error or summary.status_message}")
    destination = args.output / f"{kind}-{implementation}.json"
    destination.write_text(json.dumps(studio.json_value(journal.report), allow_nan=False))
    report = json.loads(destination.read_text())
    return report, perf_counter() - start


async def verify(args):
    args.output.mkdir()
    workflow = json.loads(args.workflow.read_text())
    service = studio.FrozenStudioContext(workflow)
    manifest = json.loads((args.fixture / "manifest.json").read_text())
    bars = read_bars(args.fixture, "MNQ", "5m")
    studio.FRAMES = ("5m",)
    async with Redis(unix_socket_path=str(args.redis_socket)) as redis:
        end_exclusive = int(bars[-1]["timestamp"].timestamp()) + 300
        base = await studio.seed(redis, args.fixture, manifest, end_exclusive)
        for kind in ("backtest", "simulation"):
            market = PreparedData(redis)
            locator = base
            packet = packet_for(args.fixture, workflow, bars, kind)
            key = "monteCarlo" if kind == "backtest" else "monteCarloStress"
            packet["request"]["postRunAnalyses"] = {key: {"enabled": False}}
            if kind == "simulation":
                request = studio.KIND_REQUESTS[kind].model_validate(packet["request"])
                runner = studio.StudioSimulationRunner(service, None)
                [subscription] = runner._derive_bar_subscriptions(service.workflow, request)
                lower = runner._subscription_history_start(subscription, request, service.workflow)
                source = studio.decode_reference_locator(base)
                source["datasetStartTimes"]["MNQ|5m"] = datetime.fromtimestamp(lower.timestamp(), UTC).isoformat()
                locator = studio.encode_reference_locator(source)
            reference, python_seconds = await execute(args, "python", kind, service, market, packet, locator)
            candidate, rust_seconds = await execute(args, "rust", kind, service, market, packet, locator)
            if market.sources != [("MNQ", "5m")] or len(market.batch_sizes) < 2 or max(market.batch_sizes) > 8192:
                raise ValueError("Rust worker did not use the bounded independent 5m source")
            trades = candidate["tradeList"] if args.report_only else json.loads(
                (args.output / packet["runId"] / "trades.json").read_text()
            )
            proof = compare(reference, candidate, trades) | {
                "preparedSources": market.sources,
                "preparedBatchSizes": market.batch_sizes,
                "workerAlreadyRunning": True,
                "reportOnly": args.report_only,
                "pythonSeconds": python_seconds,
                "rustSeconds": rust_seconds,
            }
            (args.output / f"{kind}-parity.json").write_text(json.dumps(proof, indent=2) + "\n")
            print(json.dumps({"kind": kind, **proof}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("fixture", "workflow", "rust_bin", "redis_socket", "output"):
        parser.add_argument(field, type=Path)
    parser.add_argument("--report-only", action="store_true", help="Disable separate native event files")
    asyncio.run(verify(parser.parse_args()))


if __name__ == "__main__":
    main()
