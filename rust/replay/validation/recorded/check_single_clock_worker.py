"""Compare the existing Studio worker bodies using the same pinned local Redis bars."""

import argparse
import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
from time import perf_counter

from redis.asyncio import Redis

from ati_shared_sdk.common.market_data.historical_bar_columns import HistoricalBarColumns
from check_single_clock_report import compare
from compare import first_diff
from freeze_single_clock_task import packet_for, read_bars
import validate_local_rust_studio as studio


class PreparedData(studio.HistoricalMarketDataPipeline):
    def __init__(self, redis, *, columnar):
        super().__init__(query_client=None, cache_reader=studio.StudioMarketDataReferenceReader(studio.RedisManager(redis)))
        self.columnar = columnar
        self.sources = []
        self.batch_sizes = []
        self.columnar_batches = 0

    async def iter_rust_studio_bars(self, request, symbol, timeframe):
        self.sources.append((symbol, timeframe))
        async for batch in super().iter_rust_studio_bars(request, symbol, timeframe, columnar=self.columnar):
            self.batch_sizes.append(len(batch))
            self.columnar_batches += isinstance(batch, HistoricalBarColumns)
            yield batch


class ReportJournal(studio.BacktestJournal):
    async def save_report(self, run_id, report, **options):
        self.report = report

    async def get_cached_signals(self, key, **options):
        return None

    async def save_cached_signals(self, key, signals):
        pass


class AnalysisJournal(ReportJournal):
    async def save_run(self, *, request, summary, **options):
        await super().save_run(request=request, summary=summary, **options)
        self.state = (request.model_copy(deep=True), summary.model_copy(deep=True))

    async def get_state(self, run_id):
        return self.state

    async def get_report_summary(self, run_id):
        return studio.StudioBacktestRunner._report_summary_from_report(self.report)

    async def get_curves(self, run_id, *, compact):
        return self.report.curves

    async def get_chart_bars(self, run_id):
        return self.report.chart["bars"]

    async def get_trades(self, run_id):
        from strategy_studio_service.backtest_schemas import StudioBacktestTradeRecord

        return [StudioBacktestTradeRecord.model_validate(trade) for trade in self.trades.values()]


def observe_monte_carlo(runner, output):
    from strategy_studio_service.monte_carlo_execution import compute_frozen_analysis
    from strategy_studio_service.monte_carlo_runner import StudioMonteCarloRunner
    from strategy_studio_service.monte_carlo_schemas import StudioMonteCarloAnalysisCreateRequest

    analysis = StudioMonteCarloRunner(None, backtest_runner=runner)

    async def after_completion(run_id, request):
        try:
            config = request.post_run_analyses.monte_carlo
            assert config.enabled
            options = StudioMonteCarloAnalysisCreateRequest(
                sourceType="backtest", sourceRunId=run_id, seed=config.seed,
                iterationCount=config.iteration_count, profile=config.profile,
                stress={"slippageTicks": [0, 1, 2, 4], "commissionMultipliers": [1, 1.5, 2],
                        "fillFailureRates": [0, 0.02, 0.05], "latencySeconds": [0, 5, 30]},
            )
            frozen = await analysis.freeze_inputs(options)
            output.update(input=frozen["inputSet"], report=compute_frozen_analysis("local-studio-parity", options, frozen))
        except Exception as error:
            output["error"] = str(error)
            raise

    runner.set_completion_callback(after_completion)


async def execute(args, implementation, kind, service, market, packet, locator, *, monte_carlo=None):
    payload = packet["request"] | {"marketDataSnapshotLocator": locator}
    request = studio.KIND_REQUESTS[kind].model_validate(payload)
    run_id = packet["runId"]
    held = packet["summary"] | {"symbols": ["MNQ"], "startTime": request.start_time, "endTime": request.end_time}
    evidence_root = None if args.report_only else args.output
    adapter = studio.RustHistoricalWorker(args.rust_bin, evidence_root=evidence_root) if implementation == "rust" else None
    if adapter:
        await adapter.check_request(kind, service.workflow, request)
    journal_type = AnalysisJournal if monte_carlo is not None else ReportJournal
    journal = journal_type() if kind == "backtest" else None
    backtest = studio.StudioBacktestRunner(service, repository=journal, historical_market_data=market,
                                          rust_historical_worker=adapter)
    if monte_carlo is not None:
        observe_monte_carlo(backtest, monte_carlo)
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
    if hasattr(journal.report, "model_dump_json"):
        destination.write_text(journal.report.model_dump_json(by_alias=True))
    else:
        destination.write_text(json.dumps(journal.report, allow_nan=False))
    report = json.loads(destination.read_text())
    return report, perf_counter() - start


async def verify(args):
    args.output.mkdir()
    workflow = json.loads(args.workflow.read_text())
    if args.max_notional is not None:
        [rule] = [rule for rule in workflow["runtimeSpecs"]["riskSpec"]["rules"] if rule["ruleType"] == "max_notional"]
        rule["params"]["maxNotional"] = args.max_notional
    service = studio.FrozenStudioContext(workflow)
    manifest = json.loads((args.fixture / "manifest.json").read_text())
    [source] = [node["config"] for node in workflow["nodes"] if node["type"] == "source.market_bars"]
    timeframe = source["timeframe"]
    bars = read_bars(args.fixture, "MNQ", timeframe)
    if args.scored_bars is not None:
        score_start = datetime.fromtimestamp(manifest["scoreStart"], UTC)
        warmup = sum(bar["timestamp"] < score_start for bar in bars)
        bars = bars[:warmup + args.scored_bars]
    studio.FRAMES = (timeframe,)
    async with Redis(unix_socket_path=str(args.redis_socket)) as redis:
        end_exclusive = int(bars[-1]["end"].timestamp())
        base = await studio.seed(redis, args.fixture, manifest, end_exclusive)
        for kind in ("backtest", "simulation"):
            market = PreparedData(redis, columnar=not args.row_transport)
            packet = packet_for(args.fixture, workflow, bars, kind)
            packet["request"]["execution"]["initialCash"] = args.initial_cash
            packet["request"]["execution"]["slippageModel"]["ticks"] = args.slippage_ticks
            packet["request"]["execution"]["defaultQuantity"] = args.quantity
            packet["request"]["execution"]["fillModel"] = {"type": args.fill_model} if kind == "backtest" else args.fill_model
            packet["request"]["execution"]["feeProfileId"] = args.fee_profile if args.commission_model is None else None
            if args.commission_model is not None:
                packet["request"]["execution"]["commissionModel"] = args.commission_model
            if args.commission_per_contract is not None:
                packet["request"]["execution"]["commissionPerContract"] = args.commission_per_contract
            if args.max_holding_bars is not None:
                packet["request"]["execution"]["maxHoldingBars"] = args.max_holding_bars
            key = "monteCarlo" if kind == "backtest" else "monteCarloStress"
            packet["request"]["postRunAnalyses"] = {key: {"enabled": False}}
            if kind == "backtest" and args.backtest_monte_carlo:
                packet["request"]["postRunAnalyses"][key] = {"enabled": True, "iterationCount": 200}
            if kind == "simulation":
                packet["request"]["execution"]["commissionMultiplier"] = args.commission_multiplier
                if args.simulation_workflow_exits:
                    packet["request"]["exitEngine"] = {"source": "spec"}
                if args.acceptance is not None:
                    packet["request"]["acceptanceRequirements"] = args.acceptance
            request = studio.KIND_REQUESTS[kind].model_validate(packet["request"])
            if kind == "simulation":
                runner = studio.StudioSimulationRunner(service, None)
                [subscription] = runner._derive_bar_subscriptions(service.workflow, request)
                lower = runner._subscription_history_start(subscription, request, service.workflow)
            else:
                runner = studio.StudioBacktestRunner(service)
                [subscription] = runner._derive_bar_subscriptions(service.workflow, request)
                lower = runner._subscription_history_start(
                    subscription, request, service.workflow,
                    warmup_bars=runner._resolve_workflow_lookback(service.workflow),
                    requirement=runner._source_history_requirement(service.workflow, subscription.node_id),
                )
            sources = studio.decode_reference_locator(base)
            sources["datasetStartTimes"][f"MNQ|{timeframe}"] = lower.astimezone(UTC).isoformat()
            locator = studio.encode_reference_locator(sources)
            compare_analysis = kind == "backtest" and args.backtest_monte_carlo
            python_analysis = {} if compare_analysis else None
            rust_analysis = {} if compare_analysis else None
            reference, python_seconds = await execute(
                args, "python", kind, service, market, packet, locator, monte_carlo=python_analysis,
            )
            if args.python_only:
                continue
            candidate, rust_seconds = await execute(
                args, "rust", kind, service, market, packet, locator, monte_carlo=rust_analysis,
            )
            if market.sources != [("MNQ", timeframe)] or len(market.batch_sizes) < 2 or max(market.batch_sizes) > 8192:
                raise ValueError(f"Rust worker did not use the bounded independent {timeframe} source")
            trades = candidate["tradeList"] if args.report_only else json.loads(
                (args.output / packet["runId"] / "trades.json").read_text()
            )
            proof = compare(reference, candidate, trades) | {
                "preparedSources": market.sources,
                "preparedBatchSizes": market.batch_sizes,
                "columnarBatchCount": market.columnar_batches,
                "workerAlreadyRunning": True,
                "reportOnly": args.report_only,
                "pythonSeconds": python_seconds,
                "rustSeconds": rust_seconds,
            }
            if compare_analysis:
                for implementation, analysis in (("python", python_analysis), ("rust", rust_analysis)):
                    if "report" not in analysis:
                        raise ValueError(f"{implementation} Monte Carlo callback failed: {analysis.get('error')}")
                    (args.output / f"backtest-monte-carlo-{implementation}.json").write_text(json.dumps(analysis, indent=2))
                    analysis["report"].pop("generatedAt")
                difference = first_diff(python_analysis, rust_analysis)
                if difference:
                    raise ValueError(f"Backtest Monte Carlo differs at {difference}")
                proof["backtestMonteCarlo"] = {"completeAnalysis": True, "iterations": 200}
            (args.output / f"{kind}-parity.json").write_text(json.dumps(proof, indent=2) + "\n")
            print(json.dumps({"kind": kind, **proof}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("fixture", "workflow", "rust_bin", "redis_socket", "output"):
        parser.add_argument(field, type=Path)
    parser.add_argument("--report-only", action="store_true", help="Disable separate native event files")
    parser.add_argument("--row-transport", action="store_true", help="Use row packing for a transport baseline")
    parser.add_argument("--initial-cash", type=float, default=100_000)
    parser.add_argument("--scored-bars", type=int, help="Cap the observed bars to keep the complete trace")
    parser.add_argument("--slippage-ticks", type=float, default=1)
    parser.add_argument("--quantity", type=int, default=1)
    fees = parser.add_mutually_exclusive_group()
    fees.add_argument("--fee-profile", default="fee_profile.ibkr_default.v2")
    fees.add_argument("--commission-model", help="Use a commission model without a fee profile")
    parser.add_argument("--commission-per-contract", type=float)
    parser.add_argument("--commission-multiplier", type=float, default=1)
    parser.add_argument("--max-holding-bars", type=int)
    parser.add_argument("--fill-model", choices=("next_bar_open", "bar_close"), default="next_bar_open")
    parser.add_argument("--simulation-workflow-exits", action="store_true", help="Explicitly select the workflow exit engine in simulation")
    parser.add_argument("--backtest-monte-carlo", action="store_true", help="Compare the existing post-run analysis on each replay's persisted output")
    parser.add_argument("--max-notional", type=float)
    parser.add_argument("--acceptance", type=json.loads, help="Override simulation task acceptance requirements")
    parser.add_argument("--python-only", action="store_true")
    asyncio.run(verify(parser.parse_args()))


if __name__ == "__main__":
    main()
