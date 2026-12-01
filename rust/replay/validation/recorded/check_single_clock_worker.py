"""Compare the existing Studio worker bodies using the same pinned local Redis bars."""

import argparse
import asyncio
from contextlib import nullcontext
from datetime import UTC, datetime
import gc
import hashlib
import json
from math import ceil
from pathlib import Path
from statistics import median
from shutil import copytree
import sys
from tempfile import TemporaryDirectory
from time import perf_counter, thread_time

from pydantic_core import from_json
from redis.asyncio import Redis

from ati_shared_sdk.common.market_data.historical_bar_columns import HistoricalBarColumns
from check_single_clock_report import compare
from compare import first_diff
from freeze_single_clock_task import packet_for, read_bars
import validate_local_rust_studio as studio


def normalize_model_order(order):
    if estimate := order.get("assetSimulation"):
        for key in ("simRunId", "execPlanId"):
            identity = estimate.pop(key)
            if lifecycle := order.get("orderLifecycle"):
                assert identity == lifecycle.pop(key)
        estimate["diagnostics"].pop("evaluated_at")


def normalize_model_settlements(trades):
    for row in trades:
        if decision := row.get("exitEngineDecision"):
            for key in ("decisionId", "contextId", "timestamp"):
                decision.pop(key, None)
        normalize_model_order(row["entryOrder"])
    return trades


def compare_candidate_reports(expected, actual, output):
    for report in (expected, actual):
        report.pop("generatedAt")
        report["runtimeBaseline"].pop("generatedAt")
        normalize_model_settlements(report["tradeList"])
        normalize_model_settlements(report["tradeDiagnostics"]["sampleTrades"])
    if difference := first_diff(expected, actual):
        raise ValueError(f"Candidate capture complete Studio report differs at {difference}")
    ledgers = [json.loads((output / f"candidate-ledger.{lane}.json").read_bytes()) for lane in ("python", "rust")]
    if difference := first_diff(*ledgers):
        raise ValueError(f"Persisted candidate capture differs at {difference}")
    return {"completeStudioReport": True, "closedTrades": len(actual["tradeList"]),
            "completeCandidateLedger": True, "candidateRows": len(ledgers[0]["rows"])}


class PreparedData(studio.HistoricalMarketDataPipeline):
    def __init__(self, redis, *, columnar):
        super().__init__(query_client=None, cache_reader=studio.StudioMarketDataReferenceReader(studio.RedisManager(redis)))
        self.columnar = columnar
        self.sources = []
        self.batch_sizes = []
        self.columnar_batches = 0
        self.arrow_sources = None
        self.native_redis_socket = False

    def prepare_rust_studio_arrow(self, request, sources, *, final_labels):
        prepared = super().prepare_rust_studio_arrow(request, sources, final_labels=final_labels)
        if prepared is not None:
            self.arrow_sources = prepared.sources
        return prepared

    async def iter_rust_studio_bars(self, request, symbol, timeframe, *, columnar=True, final_label=None):
        self.sources.append((symbol, timeframe))
        async for batch in super().iter_rust_studio_bars(
                request, symbol, timeframe, columnar=columnar and self.columnar, final_label=final_label):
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


def backtest_analysis_options(run_id, request):
    from strategy_studio_service.monte_carlo_schemas import StudioMonteCarloAnalysisCreateRequest

    config = request.post_run_analyses.monte_carlo
    assert config.enabled
    request_config = StudioMonteCarloAnalysisCreateRequest(
        sourceType="backtest", sourceRunId=run_id, seed=config.seed,
        iterationCount=config.iteration_count, profile=config.profile, methods=config.methods,
        constraints=config.constraints, positionSizing=config.position_sizing,
        stress=config.stress or {"slippageTicks":[0,1,2,4], "commissionMultipliers":[1,1.5,2],
                                 "fillFailureRates":[0,0.02,0.05], "latencySeconds":[0,5,30]},
    )
    if request.task_template_id == "run_template.topstep_50k_combine":
        from ati_shared_sdk.common.execution_templates import resolve_task_template

        template = resolve_task_template(request.task_template_id)
        request_config.profile = str(template.monte_carlo_defaults["profile"])
        request_config.iteration_count = max(config.iteration_count, int(template.monte_carlo_defaults["iterationCount"]))
        request_config.profile_snapshot = dict(template.program_analysis_defaults)
    return request_config


class InlineBacktestWorker(studio.RustHistoricalWorker):
    def __init__(self, rust_bin, evidence_root, **transport):
        super().__init__(rust_bin, evidence_root=evidence_root, **transport)
        self.analysis = None

    async def execute(self, kind, run_id, workflow, request, market_data, **options):
        config = backtest_analysis_options(run_id, request)
        inline = {"analysisId":"local-studio-parity","seed":config.seed,"reportSeed":config.seed,
                  "iterationCount":config.iteration_count,"methods":config.methods,"constraints":config.constraints,
                  "stress":config.stress,"sizing":config.position_sizing,"profile":config.profile}
        if config.profile_snapshot:
            inline["profileSnapshot"] = config.profile_snapshot

        def receive(report):
            self.analysis = report

        return await super().execute(
            kind, run_id, workflow, request, market_data, inline_backtest_analysis=inline,
            on_backtest_analysis=receive, **options,
        )


def observe_monte_carlo(runner, output, adapter):
    from ati_shared_sdk.common.monte_carlo.inputs import stable_input_hash
    from ati_shared_sdk.common.monte_carlo.schemas import MonteCarloInputSet, MonteCarloReport
    from strategy_studio_service.monte_carlo_execution import compute_frozen_analysis
    from strategy_studio_service.monte_carlo_runner import StudioMonteCarloRunner

    analysis = StudioMonteCarloRunner(None, backtest_runner=runner)

    async def after_completion(run_id, request):
        try:
            options = backtest_analysis_options(run_id, request)
            frozen = await analysis.freeze_inputs(options)
            if adapter is None:
                report = compute_frozen_analysis("local-studio-parity", options, frozen)
            else:
                input_set = MonteCarloInputSet.model_validate(frozen["inputSet"])
                native = adapter.analysis
                expected = {"type":"backtest","runId":run_id,"workflowId":input_set.workflow_id,
                            "workflowVersion":input_set.workflow_version}
                if native is None or native["source"] != expected:
                    raise ValueError("Native inline Backtest analysis does not identify its input run")
                report = MonteCarloReport.model_validate(
                    native | {"source": expected | {"inputHash":stable_input_hash(input_set)}},
                ).model_dump(mode="json", by_alias=True)
            output.update(input=frozen["inputSet"], report=report)
        except Exception as error:
            output["error"] = str(error)
            raise

    runner.set_completion_callback(after_completion)


async def execute(args, implementation, kind, service, market, packet, locator, *, monte_carlo=None, readback=True):
    payload = packet["request"] | {"marketDataSnapshotLocator": locator}
    request = studio.KIND_REQUESTS[kind].model_validate(payload)
    run_id = packet["runId"]
    held = packet["summary"] | {"symbols": request.symbols, "startTime": request.start_time, "endTime": request.end_time}
    evidence_root = None if args.report_only else args.output
    adapter = None
    if implementation == "rust":
        socket = getattr(args, "prepared_redis_socket", None)
        transport = {"prepared_arrow": getattr(args, "prepared_arrow", False), "prepared_redis_socket": socket}
        if market is not None:
            market.native_redis_socket = socket is not None
        if monte_carlo is not None:
            adapter = InlineBacktestWorker(args.rust_bin, evidence_root, **transport)
        else:
            adapter = studio.RustHistoricalWorker(args.rust_bin, evidence_root=evidence_root, **transport)
    if adapter:
        started = perf_counter()
        try:
            await adapter.check_request(kind, service.workflow, request)
        except ValueError as error:
            if (expected := getattr(args, "expect_rejection", None)) and expected in str(error):
                return {"status": "failed", "error": str(error)}, perf_counter() - started
            raise
    journal_type = AnalysisJournal if monte_carlo is not None else ReportJournal
    journal = journal_type() if kind == "backtest" else None
    backtest = studio.StudioBacktestRunner(service, repository=journal, historical_market_data=market,
                                          rust_historical_worker=adapter)
    if monte_carlo is not None:
        observe_monte_carlo(backtest, monte_carlo, adapter)
    start = perf_counter()
    if kind == "backtest":
        summary = studio.StudioBacktestRunSummary.model_validate(held)
        backtest._runs[run_id] = studio._RunState(request=request, summary=summary)
        if request.worker_context.get("__cloudStudyOperationId__"):
            await backtest._run(run_id, persisted_claim=True)
        else:
            await backtest._run(run_id)
    else:
        summary = studio.StudioSimulationRunSummary.model_validate(held)
        asset_simulation = None
        use_calibration = getattr(args, "calibrated_simulation", False)
        model_overlay = any((request.ml_decision_overlay, request.ml_signal_score_overlay, request.ml_target_position_overlay))
        if use_calibration or model_overlay or getattr(args, "capture_candidate_ledger", False):
            from ati_shared_sdk.common.simulation_model import build_asset_execution_calibration
            from ati_shared_sdk.simulation import SimulationService

            class FrozenExecutionHistory:
                async def build_execution_calibration_profile(self, *, min_samples, trade_candidate, **_):
                    rows = []
                    if use_calibration:
                        assert trade_candidate["symbol"] == request.symbols[0]
                        assert trade_candidate["strategy_id"] == request.workflow_id
                        model_order_type = "LMT" if model_overlay and request.execution.fill_model == "bar_close" else "MKT"
                        assert trade_candidate["order_type"] == model_order_type
                        rows = [{"requestedPrice": 100, "fillPrice": 100.25 + (index % 4) * 0.25,
                                 "orderedQuantity": 1, "filledQuantity": 1,
                                 "realizedPnl": -2 if index % 4 == 0 else 1}
                                for index in range(24)]
                    return build_asset_execution_calibration(rows, min_samples=min_samples, source="orders.order_fills")

                async def create_completed_run(self, **_):
                    pass

            asset_simulation = SimulationService(repository=FrozenExecutionHistory())

        class CapturedSimulationRunner(studio.StudioSimulationRunner):
            def _capture_ml_projection(self, replay_data, overlay, result):
                stem = args.output / "ml-projection"
                bars = [
                    {
                        "timestamp": self._overlay_timestamp_iso(row.get("timestamp") or row.get("time")),
                        "closeTime": self._overlay_bar_close_timestamp_iso(row, request.timeframe),
                        "close": row["close"],
                    }
                    for row in replay_data.primary_bars
                ]
                stem.with_suffix(".input.json").write_text(json.dumps({
                    "symbol": replay_data.primary_symbol, "bars": bars,
                    "overlay": overlay.model_dump(mode="json", by_alias=True),
                }, allow_nan=False))
                signals, metrics = result
                stem.with_suffix(".python.json").write_text(json.dumps({"signals": signals, "metrics": metrics}, allow_nan=False))
                return result

            def _signals_from_ml_signal_score_overlay(self, *, replay_data, request):
                result = super()._signals_from_ml_signal_score_overlay(replay_data=replay_data, request=request)
                return self._capture_ml_projection(replay_data, request.ml_signal_score_overlay, result)

            def _signals_from_ml_target_position_overlay(self, *, replay_data, request):
                result = super()._signals_from_ml_target_position_overlay(replay_data=replay_data, request=request)
                return self._capture_ml_projection(replay_data, request.ml_target_position_overlay, result)

            def _apply_ml_candidate_decision_overlay(self, signals, *, replay_data, request):
                result = super()._apply_ml_candidate_decision_overlay(
                    signals, replay_data=replay_data, request=request)
                if not args.verify_ml_projection or request.ml_decision_overlay is None:
                    return result
                from strategy_studio_service.candidate_clock import resolve_candidate_clock
                from strategy_studio_service.simulation_runner import _ENTRY_SIGNAL_ACTIONS, _signal_timestamp_value

                source = [
                    signal for signal in signals
                    if str(signal.get("action") or signal.get("side") or "").strip().upper() in _ENTRY_SIGNAL_ACTIONS
                ]
                bars = self._bars_for_signals(replay_data.primary_bars, source)
                observations = []
                for signal in signals:
                    event_time = decision_time = None
                    if str(signal.get("action") or signal.get("side") or "").strip().upper() in _ENTRY_SIGNAL_ACTIONS:
                        event_time = self._timestamp_iso(_signal_timestamp_value(signal))
                        bar = bars[event_time]
                        decision_time = self._bar_close_timestamp_iso(bar, request.timeframe)
                        event_time, decision_time, _ = resolve_candidate_clock(
                            signal, bar, request, primary_event_time=event_time,
                            primary_available_at=decision_time)
                    observations.append({"signal": studio.json_value(signal),
                                         "eventTime": event_time, "decisionTime": decision_time})
                stem = args.output / "ml-projection"
                stem.with_suffix(".input.json").write_text(json.dumps({
                    "primarySymbol": replay_data.primary_symbol,
                    "inputSignals": observations,
                    "overlay": request.ml_decision_overlay.model_dump(mode="json", by_alias=True),
                }, allow_nan=False))
                projected, metrics = result
                stem.with_suffix(".python.json").write_text(json.dumps({
                    "signals": [studio.json_value(signal) for signal in projected], "metrics": metrics,
                }, allow_nan=False))
                return result

            def _build_risk_events(self, signals, experiment_id, workflow, request):
                events = super()._build_risk_events(signals, experiment_id, workflow, request)
                if experiment_id == "baseline" and getattr(args, "verify_ml_execution", False):
                    path = args.output / "ml-risk-stage.python.json"
                    path.write_text(json.dumps([studio.json_value(event) for event in events], allow_nan=False))
                return events

            async def _build_order_events(self, run_id, signals, request, workflow, experiment_id, **options):
                events = await super()._build_order_events(run_id, signals, request, workflow, experiment_id, **options)
                if experiment_id == "baseline" and getattr(args, "verify_ml_execution", False):
                    stable = [studio.json_value(event) for event in events]
                    for event in stable:
                        normalize_model_order(event)
                    (args.output / "ml-order-stage.python.json").write_text(json.dumps({
                        "events":stable, "metrics":self._order_metrics(events, request),
                    }, allow_nan=False))
                return events

            async def _persist_baseline_events(self, run_id, baseline):
                await super()._persist_baseline_events(run_id, baseline)
                if not (model_overlay or getattr(args, "with_candidate_report", False)
                        or getattr(args, "local_candidate_worker", False)):
                    return
                event_file = args.output / f"simulation-{implementation}-legacy-events.jsonl"
                with event_file.open("w") as stream:
                    for phase, rows in (
                        ("signal", baseline.signals), ("risk", baseline.risk_events),
                        ("exit", baseline.exit_events), ("order", baseline.order_events), ("trade", baseline.trade_events),
                    ):
                        for ordinal, row in enumerate(rows, 1):
                            event = {"phase": phase, "ordinal": ordinal, "facts": studio.json_value(row)}
                            stream.write(json.dumps(event, allow_nan=False, sort_keys=True) + "\n")

            def _monte_carlo_input_from_runtime_details(self, **options):
                value = super()._monte_carlo_input_from_runtime_details(**options)
                (args.output / f"simulation-{implementation}-stress-input.json").write_text(
                    value.model_dump_json(by_alias=True, exclude_none=True))
                return value

        if getattr(args, "simulation_stress", False):
            from check_local_shared_account_studio import AnalysisJournal as SimulationAnalysisJournal, AnalysisRepository

            analysis = AnalysisRepository()
            journal = SimulationAnalysisJournal(request, summary)

            simulation = CapturedSimulationRunner(service, journal, backtest_runner=backtest,
                                                   historical_market_data=market, rust_historical_worker=adapter,
                                                   monte_carlo_repository=analysis, asset_simulation_service=asset_simulation)
        else:
            analysis = None
            journal = studio.SimulationJournal(request, summary)
            simulation = CapturedSimulationRunner(service, journal, backtest_runner=backtest,
                                                   historical_market_data=market, rust_historical_worker=adapter,
                                                   asset_simulation_service=asset_simulation)
        if (reference := getattr(args, "order_reference", None)) is not None:
            key = simulation._backtest_target_cache_key(request, service.workflow)
            source = "matched_backtest_fixture"
            if args.incompatible_reference:
                source += ".riskPolicy=incompatible"
            simulation._backtest_signal_target_cache[key] = (reference, source)
        await simulation._run(run_id)
        if analysis is not None and analysis.report is not None:
            (args.output / f"simulation-{implementation}-stress.json").write_text(json.dumps(analysis.report, allow_nan=False))
    if summary.status not in {"completed", "passed"} or journal.report is None:
        if (expected := getattr(args, "expect_rejection", None)) and summary.status == "failed" and journal.report is None:
            message = str(summary.error or summary.status_message)
            if expected in message:
                return {"status": summary.status, "error": message}, perf_counter() - start
        raise ValueError(f"{implementation} {kind} {summary.status}: {summary.error or summary.status_message}")
    if getattr(args, "expect_rejection", None):
        raise ValueError(f"{implementation} {kind} unexpectedly generated a Studio report")
    if getattr(args, "verify_ml_projection", False) and implementation == "python":
        projection_input = args.output / "ml-projection.input.json"
        projection = await asyncio.create_subprocess_exec(
            str(args.rust_bin), "historical-studio-local-ml-projection",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        native, error = await projection.communicate(projection_input.read_bytes())
        if projection.returncode != 0:
            raise ValueError(error.decode(errors="replace"))
        expected = json.loads((args.output / "ml-projection.python.json").read_bytes())
        candidate = json.loads(native)
        if difference := first_diff(expected, candidate):
            raise ValueError(f"ML decision projection differs at {difference}")
        (args.output / "ml-projection.rust.json").write_bytes(native)
        print(json.dumps({"completeMlProjection":True,"sourceDecisions":expected["metrics"]["matchedHoldoutDecisions"],
                          "signals":len(expected["signals"]),"schemaVersion":expected["metrics"]["schemaVersion"]}), flush=True)
        if request.ml_decision_overlay is not None:
            native_candidate = args.output / "native-ml-candidates"
            await run_native_ml(args, run_id, service.workflow, request, market, native_candidate, None)
            derived = json.loads((native_candidate / "candidate-projection.json").read_bytes())
            if difference := first_diff(expected, derived):
                raise ValueError(f"ML candidate source workflow replay differs at {difference}")
            print(json.dumps({"completeNativeCandidateWorkflowProjection":True,"signals":len(expected["signals"]),
                              "schemaVersion":expected["metrics"]["schemaVersion"]}), flush=True)

    if getattr(args, "capture_candidate_ledger", False):
        if len(journal.ledgers) != 1:
            raise ValueError("candidate ledger was not persisted exactly once")
        run, ledger = journal.ledgers[0]["args"]
        if run != run_id or not ledger["coverageComplete"]:
            raise ValueError("candidate ledger identity or coverage invalid")
        (args.output / f"candidate-ledger.{implementation}.json").write_text(json.dumps(ledger, allow_nan=False))
        print(json.dumps({"candidateLedgerRows":ledger["sourceSignalCount"],"coverageComplete":ledger["coverageComplete"]}), flush=True)
        if not args.freeze_candidate_ledger and not args.local_candidate_worker:
            native_output = args.output / "native-candidate-ledger"
            await run_native_ml(args, run_id, service.workflow, request, market, native_output,
                await simulation._native_execution_calibration(run_id, request),
                simulation._native_inline_stress_plan(run_id, request), counterfactual=True)
            outcomes = json.loads((native_output / "candidate-ledger.json").read_bytes())
            if difference := first_diff(ledger["rows"], outcomes["rows"]):
                raise ValueError(f"Candidate counterfactuals differ at {difference}")
            if difference := first_diff(ledger, outcomes):
                raise ValueError(f"Candidate ledger identity differs at {difference}")
            print(json.dumps({"matchedRustCounterfactuals":len(outcomes["rows"]),"completeCandidateLedger":True}), flush=True)
    if artifact := getattr(journal, "artifact", None):
        (args.output / f"{kind}-{implementation}-artifact.json").write_text(json.dumps(artifact, allow_nan=False))
    destination = args.output / f"{kind}-{implementation}.json"
    if hasattr(journal.report, "model_dump_json"):
        destination.write_text(journal.report.model_dump_json(by_alias=True))
    else:
        destination.write_text(json.dumps(journal.report, allow_nan=False))
    report = json.loads(destination.read_text()) if readback else None
    if getattr(args, "verify_ml_execution", False) and not args.local_model_worker:
        model_order_type = "LMT" if request.execution.fill_model == "bar_close" else "MKT"
        calibration = await simulation._native_execution_calibration(run_id, request, order_type=model_order_type)
        await capture_native_ml_execution(args, run_id, service.workflow, request, market, calibration,
                                          simulation._native_inline_stress_plan(run_id, request))
    return report, perf_counter() - start


async def run_native_ml(args, run_id, workflow, request, market, output, calibration, inline_stress=None,
                        candidate_execution=False, counterfactual=False):
    from ati_shared_sdk.common.market_data.history_execution import execution_start
    from ati_shared_sdk.common.rust_historical import _encode_plan, _write_series
    from ati_shared_sdk.common.historical_runtime.account_evidence import account_rule_configuration, account_evidence_enabled
    from strategy_studio_service.simulation_run_evidence import expected_request_identity

    payload = request.model_dump(mode="json", by_alias=True)
    pre_fold = {}
    effective = studio.StudioSimulationRunner._effective_risk_spec(workflow, request, account_evidence_inputs=pre_fold)
    account = (account_rule_configuration(effective, request.execution, pre_fold)
               if account_evidence_enabled(request) else None)
    candidate_workflow_hash = None
    candidate_source_identity = None
    if not counterfactual:
        # This standalone command inspects the projection without persisting the task's candidate ledger.
        payload["candidateLedgerCapture"]["enabled"] = False
    if counterfactual:
        if request.market_data_source_bindings:
            from cloud_common.bound_market_data_source import bound_source_identity
            from strategy_studio_service.historical_market_data import validate_request_source_bindings

            validate_request_source_bindings(request)
            candidate_source_identity = bound_source_identity(studio.decode_reference_locator(request.market_data_snapshot_locator))
        serialized_workflow = json.dumps(workflow.model_dump(by_alias=True), ensure_ascii=False, separators=(",", ":"))
        candidate_workflow_hash = hashlib.sha256(serialized_workflow.encode()).hexdigest()
    frame = _encode_plan(
        kind="simulation", run_id=run_id, workflow=workflow.model_dump(mode="json", by_alias=True, exclude_none=True),
        request=payload, start=request.start_time, end=request.end_time, execution_start=execution_start(request),
        request_identity=expected_request_identity(payload), report_only=False,
        effective_risk_spec=effective, account_configuration=account, simulation_execution_calibration=calibration,
        inline_stress=inline_stress, candidate_workflow_hash=candidate_workflow_hash,
        candidate_source_identity=candidate_source_identity,
    )
    candidate_command = "historical-studio-local-candidate-report" if args.with_candidate_report else "historical-studio-local-candidate-ledger"
    command = (candidate_command if counterfactual else
               "historical-studio-local-ml-candidate-execution" if candidate_execution else "historical-studio-local-ml-replay")
    process = await asyncio.create_subprocess_exec(
        str(args.rust_bin), command, str(output),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    error = asyncio.create_task(process.stderr.read())
    try:
        process.stdin.write(frame)
        await process.stdin.drain()
        ready = await process.stdout.readline()
        catalog_prefix = b"READY SOURCES "
        primary = (request.symbols[0], request.timeframe)
        if ready.startswith(catalog_prefix):
            sources = [tuple(item) for item in json.loads(ready[len(catalog_prefix):])]
            if len(set(sources)) != len(sources) or primary not in sources:
                raise ValueError("unexpected ML replay market source catalog")
        elif ready == f"READY {request.timeframe}\n".encode():
            sources = [primary]
        else:
            process.stdin.close()
            await process.wait()
            raise ValueError((await error).decode(errors="replace") or f"unexpected ML replay receipt {ready!r}")
        for symbol, timeframe in sources:
            width = studio.StudioBacktestRunner._timeframe_seconds(timeframe)
            await _write_series(process.stdin, market.iter_rust_studio_bars(request, symbol, timeframe),
                                width, preserve_close_aliases=True,
                                named_source=(symbol, timeframe) if ready.startswith(catalog_prefix) else None)
        process.stdin.close()
        if await process.wait() != 0:
            raise ValueError((await error).decode(errors="replace"))
    finally:
        process.stdin.close()
        if process.returncode is None:
            process.kill()
            await process.wait()
        await error


async def capture_native_ml_execution(args, run_id, workflow, request, market, calibration, inline_stress,
                                      *, native_worker=False):
    output = args.output / (run_id if native_worker else "native-ml-execution")
    if not native_worker:
        await run_native_ml(args, run_id, workflow, request, market, output, calibration, inline_stress,
                            candidate_execution=request.ml_decision_overlay is not None)
    candidate = json.loads((output / "ml-execution-evidence.json").read_bytes())
    legacy = [json.loads(line) for line in
              (args.output / "simulation-python-legacy-events.jsonl").read_text().splitlines()]

    python_signals = [event["facts"] for event in legacy if event["phase"] == "signal"]
    if difference := first_diff(python_signals, candidate["signalEvents"]):
        raise ValueError(f"ML enriched signal events differ at {difference}")

    python_risk = json.loads((args.output / "ml-risk-stage.python.json").read_bytes())
    if difference := first_diff(python_risk, candidate["riskEvents"]):
        raise ValueError(f"ML pre-execution risk events differ at {difference}")

    python_orders = json.loads((args.output / "ml-order-stage.python.json").read_bytes())
    for event in candidate["orders"]["events"]:
        normalize_model_order(event)
    if difference := first_diff(python_orders, candidate["orders"]):
        raise ValueError(f"ML candidate order estimates differ at {difference}")

    python_exits = [event["facts"] for event in legacy if event["phase"] == "exit"]
    for exits in (python_exits, candidate["exitEvents"]):
        for event in exits:
            if event["source"] == "evaluate_ee":
                for key in ("decisionId", "contextId", "timestamp"):
                    event["decision"].pop(key, None)
    if difference := first_diff(python_exits, candidate["exitEvents"]):
        raise ValueError(f"ML signal-time exit events differ at {difference}")

    python_report = json.loads((args.output / "simulation-python.json").read_bytes())
    diagnostics = {key: python_report[key] for key in ("riskDiagnostics", "orderDiagnostics", "exitDiagnostics")}
    diagnostics["signalMetrics"] = python_report["signalDiagnostics"]["metrics"]
    if difference := first_diff(diagnostics, candidate["diagnostics"]):
        raise ValueError(f"ML report diagnostics differ at {difference}")

    native_path = args.output / "simulation-rust.json" if native_worker else output / "studio-report.json"
    native_report = json.loads(native_path.read_bytes())
    verified_sections = ("workflow", "window", "template", "verdict", "confidenceScore", "displayMetrics", "stageSummaries",
                         "signalDiagnostics", "riskDiagnostics", "exitDiagnostics", "orderDiagnostics", "recommendations",
                         "runtimeParityShadow", "executionLedgerEvidence", "feeDiagnostics", "fillDiagnostics",
                         "eventReconciliation", "executionTrace", "request", "curves", "sessionEquityContract",
                         "dataDayEquityContract", "acceptance", "execution", "activityDiagnostics", "propFirmEvaluation",
                         "propFirmMonteCarlo", "propFirmOptimization", "runtimeBaseline", "accountRuleLedger", "causalEvidence")
    for report in (python_report, native_report):
        report["runtimeBaseline"].pop("generatedAt", None)
    verified_sections = tuple(section for section in verified_sections if section in python_report or section in native_report)
    for section in verified_sections:
        if difference := first_diff(python_report.get(section), native_report.get(section), f"$.{section}"):
            raise ValueError(f"ML Studio report section differs at {difference}")
    if difference := first_diff(python_report["tradeDiagnostics"]["baseline"], native_report["tradeDiagnostics"]["baseline"]):
        raise ValueError(f"ML Studio trade metrics differ at {difference}")

    python_settlements = normalize_model_settlements(python_report["tradeList"])
    native_settlements = normalize_model_settlements(native_report["tradeList"])
    if difference := first_diff(python_settlements, native_settlements):
        raise ValueError(f"ML Studio settlement report differs at {difference}")

    for report in (python_report, native_report):
        report.pop("generatedAt")
        normalize_model_settlements(report["tradeDiagnostics"]["sampleTrades"])
    if difference := first_diff(python_report, native_report):
        raise ValueError(f"Complete ML Studio report differs at {difference}")

    if inline_stress is not None:
        reference_analysis = json.loads((args.output / "simulation-python-stress.json").read_bytes())
        native_analysis = json.loads((output / "simulation-stress.json").read_bytes())["report"]
        for report in (reference_analysis, native_analysis):
            identity = report.pop("analysisId")
            assert report["compareMetrics"].pop("analysisId") == identity
            assert report["finalDecision"]["sourceConclusions"]["monteCarlo"].pop("analysisId") == identity
            report["source"].pop("inputHash", None)
            report.pop("generatedAt")
        if difference := first_diff(reference_analysis, native_analysis):
            raise ValueError(f"ML inline stress report differs at {difference}")

    def timestamp(value):
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).isoformat()

    def economic_trade(row):
        fields = ("symbol", "side", "quantity", "entryPrice", "exitPrice", "exitReason", "pointValue",
                  "grossPnl", "entryCommission", "exitCommission", "commission", "pnl",
                  "holdingBars", "holdingSeconds", "maePoints", "mfePoints")
        return {key: row[key] for key in fields} | {
            "entryTime": timestamp(row["entryTime"]), "exitTime": timestamp(row["exitTime"]),
            "sourceSignalKey": row["entryOrder"]["sourceSignalKey"],
        }

    def economic_fill(key, event_time, row):
        return {"sourceSignalKey": key, "timestamp": timestamp(event_time),
                "price": row["price"], "quantity": row["quantity"]}

    python_trades = [economic_trade(event["facts"]) for event in legacy if event["phase"] == "trade"]
    rust_trades = [economic_trade(trade) for trade in candidate["tradeList"]]
    if difference := first_diff(python_trades, rust_trades):
        raise ValueError(f"ML settlement economics differ at {difference}")
    python_fills = [
        economic_fill(order["sourceSignalKey"], order["historicalExecution"]["timestamp"], order["historicalExecution"])
        for event in legacy if event["phase"] == "order" for order in (event["facts"],)
        if (order.get("historicalExecution") or {}).get("state") == "FILLED"
    ]
    rust_fills = [economic_fill(event["sourceSignalKey"], event["eventTime"], event["facts"])
                  for event in candidate["executionTrace"]["events"] if event["kind"] == "FILL"]
    if difference := first_diff(python_fills, rust_fills):
        raise ValueError(f"ML fills differ at {difference}")
    proof = {"matchedEnrichedSignals": len(python_signals), "matchedRiskEvents": len(python_risk),
             "matchedOrderEstimates": len(python_orders["events"]), "matchedExitEvents": len(python_exits), "matchedFills": len(rust_fills),
             "matchedSettlements": len(rust_trades), "matchedDiagnosticSections": len(diagnostics),
             "matchedStudioReportSections": len(verified_sections),
             "matchedSettlementReportRows": len(native_settlements), "completeStudioReport": True, "completeInlineStress": inline_stress is not None, "scoredBars": candidate["executionTrace"]["observedBars"]}
    (output / "economic-parity.json").write_text(json.dumps(proof, indent=2) + "\n")
    print(json.dumps(proof), flush=True)


def compare_run_artifacts(output, kind, reference, candidate):
    if reference.get("runEvidence") is None and candidate.get("runEvidence") is None:
        return reference, candidate, {}
    from strategy_studio_service.simulation_run_evidence import artifact_digest, artifact_report_binding

    artifacts, normalized_reports = [], []
    for implementation, report in (("python", reference), ("rust", candidate)):
        artifact = json.loads((output / f"{kind}-{implementation}-artifact.json").read_text())
        if artifact.get("artifactDigest") != artifact_digest(artifact) or artifact_report_binding(artifact) != report["runEvidence"]:
            raise ValueError(f"{implementation} run evidence does not bind to its persisted artifact")
        if artifact["runtimeBaseline"].pop("generatedAt") != report["generatedAt"]:
            raise ValueError(f"{implementation} run evidence has a mismatched generation timestamp")
        del artifact["artifactDigest"]
        artifacts.append(artifact)
        normalized_reports.append({**report, "runEvidence": {
            key: value for key, value in report["runEvidence"].items() if key != "artifactDigest"
        }})
    if difference := first_diff(*artifacts):
        raise ValueError(f"Persisted run artifacts differ at {difference}")
    python_report, rust_report = normalized_reports
    return python_report, rust_report, {"completeRunEvidenceArtifact": True}


async def bind_observed_study(kind, request, market, locator):
    from ati_shared_sdk.common.market_data.observed_bar_sessions import MARKER, bind_prepared

    request.worker_context.update({"__cloudStudyDataPolicy__": MARKER, **{
        key: "isolated-evidence" for key in (
            "__cloudStudyOperationId__", "__cloudTenantId__", "__cloudUserId__", "__cloudStudyId__",
            "__cloudStudyEvaluationId__", "__cloudStudyAttemptId__", "__cloudStudyDataPolicyApprovalRef__",
        )
    }})
    if kind == "backtest":
        request.data_source.require_complete_coverage = False
    else:
        request.dataSource = {"type": "market_data_service", "requireCompleteCoverage": False}
    request.market_data_source_bindings = {}
    locator["adjustmentView"] = "raw"
    return await bind_prepared(request, locator, market._cache_reader, params=[])


def transport_receipt(market, sources):
    if market.arrow_sources is not None:
        observed = [(source["symbol"], source["timeframe"]) for source in market.arrow_sources]
        if set(observed) != set(map(tuple, sources)) or market.sources:
            raise ValueError("Rust worker used unexpected prepared Arrow sources")
        return {
            "preparedSources": observed,
            "nativeArrow": True,
            "nativeRedisSocket": market.native_redis_socket,
            "preparedChunkRows": [chunk["rows"] for source in market.arrow_sources for chunk in source["chunks"]],
        }
    if (len(market.sources) != len(sources) or set(market.sources) != set(map(tuple, sources))
            or not market.batch_sizes or max(market.batch_sizes) > 8192):
        raise ValueError(f"Rust worker did not use the bounded independent sources {sources!r}")
    return {
        "preparedSources": market.sources,
        "preparedBatchSizes": market.batch_sizes,
        "columnarBatchCount": market.columnar_batches,
    }


def compare_simulation_stress(output, run_id, *, model=False):
    from ati_shared_sdk.common.monte_carlo.inputs import stable_input_hash
    from ati_shared_sdk.common.monte_carlo.schemas import MonteCarloInputSet

    analyses, execution_inputs = [], []
    native = json.loads((output / run_id / "simulation-stress.json").read_text())
    for implementation in ("python", "rust"):
        report = json.loads((output / f"simulation-{implementation}-stress.json").read_text())
        input_set = MonteCarloInputSet.model_validate_json(
            (output / f"simulation-{implementation}-stress-input.json").read_bytes())
        assert report["source"].pop("inputHash") == stable_input_hash(input_set)
        analysis_id = report.pop("analysisId")
        assert report["compareMetrics"].pop("analysisId") == analysis_id
        if implementation == "rust":
            assert native["report"]["analysisId"] == analysis_id
            for field in ("calculations", "finalDecision", "proposedAction", "aiEvaluationDecision"):
                if difference := first_diff(native["report"][field], report[field]):
                    raise ValueError(f"Rust inline analysis {field} changed before readback at {difference}")
        assert report["finalDecision"]["sourceConclusions"]["monteCarlo"].pop("analysisId") == analysis_id
        report.pop("generatedAt")
        analyses.append(report)
        entries = [getattr(input_set, f"{phase}_events") for phase in ("order", "risk", "signal", "exit")]
        if model:
            for order in entries[0]:
                normalize_model_order(order["payload"])
            for exit_event in entries[3]:
                decision = exit_event["payload"].get("decision", {})
                for key in ("decisionId", "contextId", "timestamp"):
                    decision.pop(key, None)
        execution_inputs.append(entries)
    if difference := first_diff(*execution_inputs):
        raise ValueError(f"Inline simulation stress input events differ at {difference}")
    if difference := first_diff(*analyses):
        raise ValueError(f"Inline simulation stress report differs at {difference}")
    return {"completeAnalysis": True, "sameRustProcess": True, "iterations": 100}


async def frozen_worker(frozen, output, implementation, binary, socket):
    task = json.loads(frozen.read_text())
    if implementation == "python" and (trace_limit := task.get("traceLimit")) is not None:
        from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace

        original_init = NativeExecutionTrace.__init__

        def capture_complete_trace(self, run_id, *, limit=5000, timeframe="5m"):
            original_init(self, run_id, limit=max(limit, trace_limit), timeframe=timeframe)

        NativeExecutionTrace.__init__ = capture_complete_trace
    args = argparse.Namespace(rust_bin=binary, output=output, report_only=True,
                              prepared_arrow=task.get("preparedArrow", False),
                              prepared_redis_socket=socket if task.get("preparedRedisSocket") else None)
    output.mkdir()
    async with Redis(unix_socket_path=str(socket)) as redis:
        market = PreparedData(redis, columnar=task["columnar"])
        _, elapsed = await execute(args, implementation, task["kind"], studio.FrozenStudioContext(task["workflow"]),
                                   market, task["packet"], task["locator"], readback=False)
        receipt = {"executeAndWriteSeconds": elapsed}
        if implementation == "rust":
            receipt.update(transport_receipt(market, task["sources"]))
        (output / "worker-receipt.json").write_text(json.dumps(receipt))


async def freeze_native_redis_worker(args, kind, workflow, packet, locator):
    from ati_shared_sdk.common.market_data.history_execution import execution_start
    from ati_shared_sdk.common.market_data.references import freeze_native_redis_bar_reads
    from ati_shared_sdk.common.rust_historical import _encode_plan
    from strategy_studio_service.rust_historical_worker import _frozen_account_risk
    from strategy_studio_service.simulation_run_evidence import expected_request_identity

    request = studio.KIND_REQUESTS[kind].model_validate(packet["request"] | {"marketDataSnapshotLocator": locator})
    service = studio.FrozenStudioContext(workflow)
    runner = studio.StudioBacktestRunner(service)
    definition = service.workflow
    score_start = execution_start(request)
    chart = metadata = identity = None
    if kind == "backtest":
        definition = runner._apply_node_overrides(definition, request.parameters.node_overrides)
        definition = runner._project_workflow_symbols_for_backtest(definition, request)
        width = runner._timeframe_seconds(request.timeframe)
        estimate = ceil((request.end_time - score_start).total_seconds() / width) + 1
        limit = runner._configured_full_workflow_signal_max_bars()
        windows = (runner._virtual_chunk_windows(request, runner._derive_bar_subscriptions(definition, request), limit=limit)
                   if estimate > limit > 0 else ())
        chart = {"points": runner._max_report_series_points(),
                 "windowEnds": [int(end.timestamp()) for _, end in windows], "estimatedBars": estimate if windows else None}
        metadata = {key: packet["summary"].get(key) for key in ("specHash", "eeVariantId")}
    payload = request.model_dump(mode="json", by_alias=True)
    if kind == "simulation":
        identity = expected_request_identity(payload)
    framed = _encode_plan(kind=kind, run_id=packet["runId"],
                          workflow=definition.model_dump(mode="json", by_alias=True, exclude_none=True), request=payload,
                          start=request.start_time, end=request.end_time, report_only=True, chart=chart,
                          request_identity=identity, backtest_metadata=metadata, execution_start=score_start,
                          **_frozen_account_risk(kind, definition, request))
    process = await asyncio.create_subprocess_exec(str(args.rust_bin.resolve()), "historical-studio-source-order",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    observed, failure = await process.communicate(framed)
    if process.returncode != 0:
        raise ValueError(f"native source-order admission failed: {failure.decode(errors='replace')}")
    sources = json.loads(observed)
    from strategy_studio_service.market_data_alignment import prepared_volume_profile_read_bounds

    final_labels, _ = prepared_volume_profile_read_bounds(definition, request)
    reads = freeze_native_redis_bar_reads(locator, sources=sources, end=request.end_time,
                                         bindings=getattr(request, "market_data_source_bindings", None),
                                         final_labels=final_labels)
    output = args.output / f"{kind}-native-redis-task.json"
    output.write_text(json.dumps({"schema":"ati-studio-redis-bars.v1", "task":json.loads(framed[4:]),
                                  "sources":reads, "ttlSeconds":30*86400, "traceLimit":args.trace_limit}, allow_nan=False))
    return output, sources


async def bind_session_proof(kind, packet, request, locator, bars, workflow):
    from ati_shared_sdk.common.market_data.preparation import (
        _no_overnight_calendar_hash, prepare_no_overnight_calendar,
    )
    from ati_shared_sdk.common.market_data.session_coverage import SessionCoverageAccumulator
    from ati_shared_sdk.common.session_risk import no_overnight_rule_params
    from ati_shared_sdk.common.strategy_execution import StrategySessionClose

    policy = getattr(request.execution, "strategySessionClose", None)
    risk = no_overnight_rule_params(workflow.get("runtimeSpecs", {}).get("riskSpec"))
    offsets = []
    if policy is not None:
        offsets.append(StrategySessionClose.model_validate(policy).forceCloseBeforeCloseMinutes)
    if risk is not None and risk.get("fixedSession") is None:
        offsets.append(risk["forceCloseBeforeCloseMinutes"])
    if not offsets:
        return request
    symbol, timeframe = request.symbols[0], request.timeframe
    if symbol != "MNQ":
        raise ValueError("the recorded calendar proof currently identifies MNQ")
    key = f"{symbol}|{timeframe}"
    session = request.execution.marketSession
    timezone_name = "America/New_York"
    lower, upper = request.start_time, request.end_time
    accumulator = SessionCoverageAccumulator(
        symbol=symbol, timeframe=timeframe, instrument_id="future.MNQ", calendar_code="CME_FUTURES",
        session=session, timezone_name=timezone_name, start=lower, end=upper,
        source_version=locator["sourceDatasetVersions"][key], source_manifest=locator["sourceManifestHashes"][key],
    )
    accumulator.add_timestamps([row["timestamp"] for row in bars if lower <= row["timestamp"] < upper])
    windows, profile = await prepare_no_overnight_calendar(
        None, [(symbol, timeframe)], start=lower, end=upper, session=session, timezone_name=timezone_name,
        source_result={"coverage": [accumulator.finalize()]},
        liquidation_offsets=offsets,
    )
    packet["request"]["execution"].update(noOvernightSessionWindows=windows, noOvernightSessionProfile=profile)
    prepared = studio.KIND_REQUESTS[kind].model_validate(packet["request"])
    locator["noOvernightSessionCalendarHash"] = _no_overnight_calendar_hash(prepared.execution)
    return prepared


async def compare_cold(args, kind, workflow, packet, locator, timeframe, sources):
    frozen = args.output / f"{kind}-frozen-task.json"
    frozen.write_text(json.dumps({"kind": kind, "workflow": workflow, "packet": packet, "locator": locator,
                                 "timeframe": timeframe, "sources": sources,
                                 "preparedArrow": getattr(args, "prepared_arrow", False),
                                 "preparedRedisSocket": getattr(args, "prepared_redis_socket", None) is not None,
                                 "columnar": not args.row_transport, "traceLimit":args.trace_limit}, allow_nan=False))
    native = await freeze_native_redis_worker(args, kind, workflow, packet, locator) if args.native_redis_cold else None
    samples = []
    for index in range(args.cold_repeats):
        order = ("python", "rust") if index % 2 == 0 else ("rust", "python")
        reports, timings, receipts, phases = {}, {}, {}, {}
        for implementation in order:
            retained = args.output / f"{kind}-{index + 1}-{implementation}"
            scratch = TemporaryDirectory(prefix="studio-cold-output-") if args.cold_local_output else nullcontext()
            with scratch as directory:
                target = Path(directory) / "report" if directory is not None else retained
                started = perf_counter()
                direct = native is not None and implementation == "rust"
                command = ([str(args.rust_bin.resolve()), "historical-studio-local-redis", str(native[0]),
                            str(args.redis_socket), str(target)] if direct else
                           [sys.executable, __file__, "_frozen-worker", str(frozen), str(target), implementation,
                            str(args.rust_bin.resolve()), str(args.redis_socket)])
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                )
                _, stderr = await process.communicate()
                exited = perf_counter()
                if process.returncode:
                    raise RuntimeError(f"{kind} {implementation} exited {process.returncode}: {stderr.decode(errors='replace')}")
                report_name = "studio-report.json" if direct else f"{kind}-{implementation}.json"
                body = (target / report_name).read_bytes()
                collections = [generation["collections"] for generation in gc.get_stats()]
                decode_cpu_started = thread_time()
                received = perf_counter()
                reports[implementation] = from_json(body, allow_inf_nan=False, cache_strings="keys")
                read = perf_counter()
                decode_cpu = thread_time() - decode_cpu_started
                collections = [generation["collections"] - before
                               for generation, before in zip(gc.get_stats(), collections, strict=True)]
                timings[implementation] = read - started
                phases[implementation] = {
                    "startupThroughExitSeconds": exited - started,
                    "reportReadbackSeconds": read - exited,
                    "reportReadSeconds": received - exited,
                    "reportDecodeSeconds": read - received,
                    "reportDecodeThreadCpuSeconds": decode_cpu,
                    "reportDecodeGcCollections": collections,
                }
                receipts[implementation] = ({"nativeRedis": True, "preparedSources": native[1]} if direct else
                                            json.loads((target / "worker-receipt.json").read_bytes()))
                if directory is not None:
                    copytree(target, retained)
        candidate = reports["rust"]
        proof = compare(reports["python"], candidate, candidate["tradeList"])
        inner_timings = {lane: receipt.pop("executeAndWriteSeconds") for lane, receipt in receipts.items()
                         if "executeAndWriteSeconds" in receipt}
        sample = {"order": order, "pythonSeconds": timings["python"], "rustSeconds": timings["rust"],
                  "workerExecuteAndWriteSeconds": inner_timings, "freshProcessTiming": phases,
                  "containerLocalReportFiles": args.cold_local_output, **proof, **receipts["rust"]}
        samples.append(sample)
        print(json.dumps({"kind": kind, "freshProcess": True, "repetition": index + 1, **sample}), flush=True)
    baseline = median(sample["pythonSeconds"] for sample in samples)
    rust = median(sample["rustSeconds"] for sample in samples)
    return {"samples": samples, "pythonMedian": baseline, "rustMedian": rust,
            "speedup": baseline / rust, "targetMet": baseline / rust >= 10}


async def verify_upload(args, workflow, bars, scored_bars):
    packet = packet_for(args.fixture, workflow, scored_bars, "backtest")
    source_rows = [
        {key: value for key, value in row.items() if key in {"timestamp", "open", "high", "low", "close", "volume"}}
        for row in bars
    ]
    source_rows[0]["volume"] = None
    # Load via the existing task entry using an upload that exceeds the prepared plan header.
    packet["request"]["dataSource"] = {
        "type": "uploaded_dataset", "requireCompleteCoverage": False,
        "datasetId": "local-recorded-upload", "bars": source_rows,
    }
    packet["request"]["postRunAnalyses"] = {"monteCarlo": {"enabled": False}}
    service = studio.FrozenStudioContext(workflow)
    python, _ = await execute(args, "python", "backtest", service, None, packet, None)
    rust, _ = await execute(args, "rust", "backtest", service, None, packet, None)
    trades = json.loads((args.output / packet["runId"] / "trades.json").read_text())
    proof = compare(python, rust, trades) | {"uploadedRows": len(source_rows)}
    (args.output / "backtest-parity.json").write_text(json.dumps(proof, indent=2))
    print(json.dumps(proof), flush=True)


async def verify(args):
    args.output.mkdir()
    workflow = json.loads(args.workflow.read_text())
    if args.max_notional is not None:
        [rule] = [rule for rule in workflow["runtimeSpecs"]["riskSpec"]["rules"] if rule["ruleType"] == "max_notional"]
        rule["params"]["maxNotional"] = args.max_notional
    service = studio.FrozenStudioContext(workflow)
    manifest = json.loads((args.fixture / "manifest.json").read_text())
    sources = list(dict.fromkeys((node["config"]["symbol"], node["config"]["timeframe"])
                                for node in workflow["nodes"] if node["type"] == "source.market_bars"))
    timeframe = workflow["executionProfile"]["timeframe"]
    frames = list(dict.fromkeys([timeframe, *(frame for _, frame in sources)]))
    primary_symbol = workflow["executionProfile"]["symbol"]
    all_bars = bars = read_bars(args.fixture, primary_symbol, timeframe)
    if args.scored_bars is not None:
        score_start = datetime.fromtimestamp(manifest["scoreStart"], UTC)
        warmup = sum(bar["timestamp"] < score_start for bar in bars)
        bars = bars[:warmup + args.scored_bars]
    if args.uploaded_dataset:
        await verify_upload(args, workflow, all_bars, bars)
        return
    measurements = {}
    async with Redis(unix_socket_path=str(args.redis_socket)) as redis:
        end_exclusive = int(bars[-1]["end"].timestamp())
        fixtures = {primary_symbol: args.fixture}
        for item in args.extra_fixture:
            symbol, separator, directory = item.partition("=")
            if not separator or symbol in fixtures:
                raise ValueError("--extra-fixture requires a distinct SYMBOL=PATH")
            fixtures[symbol] = Path(directory)
        base = None
        for symbol in dict.fromkeys(symbol for symbol, _ in sources):
            fixture = fixtures[symbol]
            spec = json.loads((fixture / "manifest.json").read_text())
            reference = studio.decode_reference_locator(await studio.seed(redis, fixture, spec, end_exclusive,
                symbol=symbol, frames=[frame for asset, frame in sources if asset == symbol],
                explicit_closure=args.explicit_closure))
            if base is None:
                base = reference
                continue
            for key in ("datasetStartTimes", "datasetEndTimes", "sourceDatasetVersions", "sourceManifestHashes", "datasetRowCounts"):
                base[key].update(reference[key])
            for key in ("datasets", "references"):
                base[key].extend(reference[key])
        for kind in args.kind or ("backtest", "simulation"):
            market = PreparedData(redis, columnar=not args.row_transport)
            packet = packet_for(args.fixture, workflow, bars, kind)
            if args.requested_symbol:
                symbols = list(dict.fromkeys([primary_symbol, *args.requested_symbol]))
                packet["request"]["symbols"] = packet["summary"]["symbols"] = symbols
            if kind == "backtest" and args.batch_id:
                packet["summary"]["batchId"] = args.batch_id
            packet["request"]["timeframes"] = packet["summary"]["timeframes"] = frames
            if args.execution_policy:
                packet["request"]["execution"].update(json.loads(args.execution_policy.read_text()))
            packet["request"]["execution"]["initialCash"] = args.initial_cash
            packet["request"]["execution"]["slippageModel"]["ticks"] = args.slippage_ticks
            packet["request"]["execution"]["defaultQuantity"] = args.quantity
            if args.hard_limits:
                packet["request"]["execution"]["hardLimits"] = args.hard_limits
            if kind == "backtest":
                packet["request"]["execution"]["fillModel"] = {
                    **packet["request"]["execution"].get("fillModel", {}), "type": args.fill_model,
                }
            else:
                packet["request"]["execution"]["fillModel"] = args.fill_model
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
            if kind == "backtest" and (args.node_overrides or args.workflow_variables or args.strategy_inputs):
                packet["request"]["parameters"] = {
                    "nodeOverrides": args.node_overrides or {},
                    "workflowVariables": args.workflow_variables or {},
                    "strategyInputs": args.strategy_inputs or {},
                }
            if kind == "simulation":
                packet["request"]["execution"]["commissionMultiplier"] = args.commission_multiplier
                if args.analysis_template:
                    packet["request"]["template"]["templateIds"] = args.analysis_template
                if args.optimization_objective:
                    packet["request"]["optimizationObjective"] = args.optimization_objective
                if args.signal_target is not None:
                    packet["request"]["template"]["parameterSweep"]["targetSignalsPerDay"] = args.signal_target
                if args.capture_candidate_ledger:
                    packet["request"]["workflowVersion"] = 1
                if args.capture_candidate_ledger or args.candidate_clock_profile != "PRIMARY_BAR":
                    packet["request"]["candidateLedgerCapture"] = {
                        "enabled": args.capture_candidate_ledger, "clockProfile": args.candidate_clock_profile,
                    }
                if args.simulation_overlay:
                    overlay = json.loads(args.simulation_overlay.read_text())
                    direct_overlays = ({"mlSignalScoreOverlay"}, {"mlTargetPositionOverlay"})
                    if set(overlay) not in direct_overlays + ({"mlDecisionOverlay"},):
                        raise ValueError("expected one frozen simulation overlay")
                    packet["request"].update(overlay)
                if args.simulation_stress:
                    packet["request"]["postRunAnalyses"][key] = {"enabled": True, "iterationCount": 100}
                if args.simulation_workflow_exits:
                    packet["request"]["exitEngine"] = {"source": "spec"}
                if args.acceptance is not None:
                    packet["request"]["acceptanceRequirements"] = args.acceptance
            if args.exit_configuration:
                requested_exit = json.loads(args.exit_configuration.read_text())
                if requested_exit["source"] == "scenario":
                    from ati_shared_sdk.common.risk_ee_spec import build_exit_scenario_ee_spec

                    settings = requested_exit["scenarioParams"]
                    spec = build_exit_scenario_ee_spec(
                        requested_exit["scenarioType"], workflow_id=workflow["workflowId"],
                        symbols=[primary_symbol], timeframe=timeframe, fixed_stop_points=settings["fixedStopPoints"],
                        risk_ratio=settings["riskRatio"], atr_period=settings["atrPeriod"],
                        atr_multiple=settings["atrMultiple"], activate_at_rr=settings["activateAtRR"],
                    )
                    requested_exit["compiledSpec"] = spec.model_dump(mode="json", by_alias=True)
                packet["request"]["exitEngine"] = requested_exit
            if args.risk_configuration:
                risk = json.loads(args.risk_configuration.read_text())
                if kind == "backtest":
                    packet["request"]["risk"]["spec"] = risk
                else:
                    packet["request"]["accountRiskSpec"] = risk
            if args.account_loss:
                if args.account_loss == "session":
                    packet["request"]["execution"].setdefault("hardLimits", {})["maxDailyLossFraction"] = 0.0004
                    rules = [{"ruleId": "frozen.account.session_loss", "type": "period_loss_limit", "params": {
                        "window": "trading_session", "amount": 60, "action": "flatten_and_lock_session"}}]
                else:
                    rules = [{"ruleId": "frozen.account.equity_floor", "type": "equity_floor", "params": {
                        "amount": 20, "upperLock": args.initial_cash}}]
                spec = {"schemaVersion": "effective-risk-runtime.v3", "enabled": True, "rules": {"account": rules}}
                if kind == "backtest":
                    packet["request"]["risk"]["spec"] = spec
                else:
                    packet["request"]["accountRiskSpec"] = spec
            if args.task_template:
                packet["request"]["taskTemplateId"] = args.task_template
                for field in ("taskTemplateVersion", "taskTemplateHash", "taskTemplateSnapshot", "optimizationObjective"):
                    packet["request"].pop(field, None)
            request = studio.KIND_REQUESTS[kind].model_validate(packet["request"])
            if kind == "simulation":
                runner = studio.StudioSimulationRunner(service, None)
                lower_for = lambda subscription: runner._subscription_history_start(subscription, request, service.workflow)
            else:
                runner = studio.StudioBacktestRunner(service)
                lower_for = lambda subscription: runner._subscription_history_start(
                    subscription, request, service.workflow,
                    warmup_bars=runner._resolve_workflow_lookback(service.workflow),
                    requirement=runner._source_history_requirement(service.workflow, subscription.node_id),
                )
            locator = studio.decode_reference_locator(studio.encode_reference_locator(base))
            if args.bound_candidate_sources:
                locator["datasetProfiles"] = {
                    key: {"sourceVersionId": version, "datasetId": f"local-parity:{key}"}
                    for key, version in locator["sourceDatasetVersions"].items()
                }
                packet["request"]["marketDataSourceBindings"] = locator["datasetProfiles"]
                request = studio.KIND_REQUESTS[kind].model_validate(packet["request"])
            if args.observed_study:
                locator = await bind_observed_study(kind, request, market, locator)
                packet["request"] = request.model_dump(mode="json", by_alias=True)
            else:
                request = await bind_session_proof(kind, packet, request, locator, bars, workflow)
            for subscription in runner._derive_bar_subscriptions(service.workflow, request):
                key = f"{subscription.symbol}|{subscription.timeframe}"
                if key in locator["datasetStartTimes"] and getattr(request.execution, "researchDataWindow", None) is None:
                    locator["datasetStartTimes"][key] = lower_for(subscription).astimezone(UTC).isoformat()
            if args.warmup_skip:
                from ati_shared_sdk.common.market_data.history_execution import HISTORY_EXECUTION_VERSION

                start = request.start_time.isoformat()
                scoring_bars = [row for row in bars if row["timestamp"] >= request.start_time]
                if args.warmup_skip >= len(scoring_bars):
                    raise ValueError("frozen warmup must retain a scored bar")
                boundary = scoring_bars[args.warmup_skip]["timestamp"].isoformat()
                locator["historyPreparation"] = {
                    "version": HISTORY_EXECUTION_VERSION, "requestedStartTime": start,
                    "evaluationStartTime": boundary, "executionStartTime": boundary,
                    "warmupSkippedInterval": {"startTime": start, "endTime": boundary, "endExclusive": True},
                }
            locator = studio.encode_reference_locator(locator)
            if args.cold_repeats:
                measurements[kind] = await compare_cold(args, kind, workflow, packet, locator, timeframe, sources)
                continue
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
            if args.expect_rejection:
                proof = {"expectedRejection": args.expect_rejection, "python": reference, "rust": candidate}
                (args.output / f"{kind}-rejection.json").write_text(json.dumps(proof, indent=2))
                print(json.dumps(proof), flush=True)
                continue
            if args.local_candidate_worker:
                proof = compare_candidate_reports(reference, candidate, args.output)
                if args.local_model_worker:
                    await capture_native_ml_execution(args, packet["runId"], service.workflow, request, market, None,
                                                      args.simulation_stress, native_worker=True)
                if args.simulation_stress:
                    proof.update(compare_simulation_stress(args.output, packet["runId"], model=True))
                (args.output / "simulation-parity.json").write_text(json.dumps(proof, indent=2) + "\n")
                print(json.dumps({"studioWorker": True, **proof}), flush=True)
                continue
            if args.local_model_worker:
                await capture_native_ml_execution(args, packet["runId"], service.workflow, request, market, None,
                    args.simulation_stress, native_worker=True)
                proof = compare_simulation_stress(args.output, packet["runId"], model=True) if args.simulation_stress else {}
                print(json.dumps({"studioWorker": True, **proof}), flush=True)
                continue
            trades = candidate["tradeList"] if args.report_only else json.loads(
                (args.output / packet["runId"] / "trades.json").read_text()
            )
            reference, candidate, artifact_proof = compare_run_artifacts(args.output, kind, reference, candidate)
            proof = compare(reference, candidate, trades) | artifact_proof | transport_receipt(market, sources) | {
                "workerAlreadyRunning": True,
                "reportOnly": args.report_only,
                "pythonSeconds": python_seconds,
                "rustSeconds": rust_seconds,
            }
            if args.check_feature_observations:
                observations = [[{key: value for key, value in event.items() if key != "sequence"}
                                 for event in report["executionTrace"]["events"] if event["kind"] == "FEATURE_OBSERVATION"]
                                for report in (reference, candidate)]
                if not observations[0]:
                    raise ValueError("Python emitted no feature observations")
                if difference := first_diff(*observations):
                    raise ValueError(f"Studio feature observations differ: {difference}")
                proof["featureObservations"] = len(observations[0])
            if compare_analysis:
                for implementation, analysis in (("python", python_analysis), ("rust", rust_analysis)):
                    if "report" not in analysis:
                        raise ValueError(f"{implementation} Monte Carlo callback failed: {analysis.get('error')}")
                    (args.output / f"backtest-monte-carlo-{implementation}.json").write_text(json.dumps(analysis, indent=2))
                    analysis["report"].pop("generatedAt")
                difference = first_diff(python_analysis, rust_analysis)
                if difference:
                    raise ValueError(f"Backtest Monte Carlo differs at {difference}")
                proof["backtestMonteCarlo"] = {
                    "completeAnalysis": True, "sameRustProcess": True,
                    "iterations": rust_analysis["report"]["config"]["iterationCount"],
                }
            if kind == "simulation" and args.simulation_stress:
                proof["inlineSimulationStress"] = compare_simulation_stress(args.output, packet["runId"])
            (args.output / f"{kind}-parity.json").write_text(json.dumps(proof, indent=2) + "\n")
            print(json.dumps({"kind": kind, **proof}), flush=True)
    if measurements:
        benchmark = {"freshProcess": True, "preparedRedis": True, "reportOnly": True, "nativeRedis": args.native_redis_cold,
                     "sourceSha256": manifest["sources"][timeframe]["sha256"],
                     "rustSha256": hashlib.sha256(args.rust_bin.read_bytes()).hexdigest(), "modes": measurements}
        (args.output / "benchmark.json").write_text(json.dumps(benchmark, indent=2) + "\n")


def main():
    if len(sys.argv) == 7 and sys.argv[1] == "_frozen-worker":
        _, _, frozen, output, implementation, binary, socket = sys.argv
        asyncio.run(frozen_worker(Path(frozen), Path(output), implementation, Path(binary), Path(socket)))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("fixture", "workflow", "rust_bin", "redis_socket", "output"):
        parser.add_argument(field, type=Path)
    parser.add_argument("--report-only", action="store_true", help="Disable separate native event files")
    parser.add_argument("--row-transport", action="store_true", help="Use row packing for a transport baseline")
    parser.add_argument("--prepared-arrow", action="store_true", help="Stream pinned Redis Arrow chunks through the Studio worker")
    parser.add_argument("--prepared-redis-socket", type=Path, help="Use the prepared Redis socket from the Studio worker")
    parser.add_argument("--initial-cash", type=float, default=100_000)
    parser.add_argument("--scored-bars", type=int, help="Cap the observed bars to keep the complete trace")
    parser.add_argument("--extra-fixture", action="append", default=[], help="Additional independently observed SYMBOL=PATH")
    parser.add_argument("--requested-symbol", action="append", default=[], help="Additional symbol in the ordinary Studio request")
    parser.add_argument("--check-feature-observations", action="store_true", help="Compare bounded state-machine observations")
    parser.add_argument("--explicit-closure", action="store_true", help="Preserve observed closed intervals in the Redis fixture")
    parser.add_argument("--slippage-ticks", type=float, default=1)
    parser.add_argument("--quantity", type=float, default=1)
    fees = parser.add_mutually_exclusive_group()
    fees.add_argument("--fee-profile", default="fee_profile.ibkr_default.v2")
    fees.add_argument("--commission-model", help="Use a commission model without a fee profile")
    parser.add_argument("--commission-per-contract", type=float)
    parser.add_argument("--commission-multiplier", type=float, default=1)
    parser.add_argument("--max-holding-bars", type=int)
    parser.add_argument("--fill-model", choices=("next_bar_open", "bar_close"), default="next_bar_open")
    parser.add_argument("--simulation-workflow-exits", action="store_true", help="Explicitly select the workflow exit engine in simulation")
    parser.add_argument("--backtest-monte-carlo", action="store_true", help="Compare the existing post-run analysis on each replay's persisted output")
    parser.add_argument("--simulation-stress", action="store_true", help="Compare native same-process inline simulation stress")
    parser.add_argument("--max-notional", type=float)
    parser.add_argument("--acceptance", type=json.loads, help="Override simulation task acceptance requirements")
    parser.add_argument("--node-overrides", type=json.loads, help="Use an existing backtest workflow override")
    parser.add_argument("--workflow-variables", type=json.loads, help="Freeze backtest workflow variables in the request")
    parser.add_argument("--strategy-inputs", type=json.loads, help="Freeze backtest strategy inputs in the request")
    parser.add_argument("--kind", action="append", choices=("backtest", "simulation"), help="Run only the selected task type")
    parser.add_argument("--batch-id", help="Verify a backtest report retains its existing batch identity")
    parser.add_argument("--uploaded-dataset", action="store_true", help="Compare the existing uploaded-data Backtest task")
    parser.add_argument("--account-loss", choices=("session", "floor"), help="Add a frozen account loss rule")
    parser.add_argument("--hard-limits", type=json.loads, help="Use frozen execution exposure limits")
    parser.add_argument("--execution-policy", type=Path, help="Use existing frozen execution policy fields from JSON")
    parser.add_argument("--observed-study", action="store_true", help="Bind an observed-bar Study policy to isolated prepared data")
    parser.add_argument("--exit-configuration", type=Path, help="Use a frozen task exit engine configuration")
    parser.add_argument("--task-template", help="Materialize an existing Studio run template")
    parser.add_argument("--analysis-template", action="append", help="Select an existing historical simulation analysis template")
    parser.add_argument("--optimization-objective", help="Preserve the selected objective in the simulation report")
    parser.add_argument("--signal-target", type=float, help="Use the existing target signal frequency")
    parser.add_argument("--simulation-overlay", type=Path, help="Use a frozen existing simulation ML overlay")
    parser.add_argument("--calibrated-simulation", action="store_true",
                        help="Freeze identical asset execution calibration for both workers")
    parser.add_argument("--capture-candidate-ledger", action="store_true",
                        help="Freeze Python candidate counterfactuals from Redis market data")
    parser.add_argument("--bound-candidate-sources", action="store_true",
                        help="Include the frozen Redis source identity in candidate capture")
    parser.add_argument("--candidate-clock-profile", choices=("PRIMARY_BAR", "RTH_1M_TO_5M_V1"), default="PRIMARY_BAR")
    parser.add_argument("--local-candidate-worker", action="store_true",
                        help="Run candidate capture through both Studio workers and compare persistence")
    parser.add_argument("--with-candidate-report", action="store_true",
                        help="Build the Studio report with the candidate counterfactual ledger")
    parser.add_argument("--freeze-candidate-ledger", action="store_true",
                        help="Save only the Python candidate counterfactual reference")
    parser.add_argument("--verify-ml-projection", action="store_true", help="Compare the standalone native projection of a frozen ML overlay")
    parser.add_argument("--verify-ml-execution", action="store_true", help="Capture native economic evidence for the projected decisions")
    parser.add_argument("--local-model-worker", action="store_true",
                        help="Compare frozen-model execution in both Studio workers")
    parser.add_argument("--order-reference", type=float, help="Supply an existing matching backtest order frequency")
    parser.add_argument("--incompatible-reference", action="store_true", help="Mark the matching backtest risk policy as incompatible")
    parser.add_argument("--risk-configuration", type=Path, help="Apply a frozen effective risk snapshot")
    parser.add_argument("--python-only", action="store_true")
    parser.add_argument("--expect-rejection", help="Require both Studio workers to reject the data for this reason")
    parser.add_argument("--cold-repeats", type=int, default=0, help="Alternate fresh worker processes with the same frozen Redis task")
    parser.add_argument("--native-redis-cold", action="store_true", help="Time the Rust process reading pinned Redis payloads directly")
    parser.add_argument("--cold-local-output", action="store_true", help="Write and read reports on the worker's local temporary filesystem before archiving")
    parser.add_argument("--trace-limit", type=int, metavar="5000..10000",
                        help="Retain a larger event trace for direct Redis parity checks")
    parser.add_argument("--warmup-skip", type=int, default=0, help="Freeze a later scoring boundary in the prepared source")
    args = parser.parse_args()
    if args.prepared_redis_socket is not None and args.prepared_redis_socket.resolve() != args.redis_socket.resolve():
        parser.error("--prepared-redis-socket must name the benchmark's isolated Redis socket")
    if args.uploaded_dataset and (args.cold_repeats or args.report_only or args.python_only or args.kind == ["simulation"]):
        parser.error("--uploaded-dataset compares the two Backtest workers with native evidence")
    if args.native_redis_cold and (args.cold_repeats <= 0 or args.row_transport):
        parser.error("--native-redis-cold requires cold repetitions and the prepared Redis schema")
    if args.cold_local_output and args.cold_repeats <= 0:
        parser.error("--cold-local-output requires cold repetitions")
    if args.cold_repeats < 0 or args.cold_repeats and (args.python_only or args.backtest_monte_carlo):
        parser.error("--cold-repeats requires both worker lanes and the baseline report settings")
    if args.bound_candidate_sources and not (args.capture_candidate_ledger or args.simulation_overlay):
        parser.error("--bound-candidate-sources requires candidate capture or a frozen simulation overlay")
    if args.candidate_clock_profile != "PRIMARY_BAR" and not args.bound_candidate_sources:
        parser.error("the RTH candidate clock requires --bound-candidate-sources")
    if args.with_candidate_report and (not args.capture_candidate_ledger or args.freeze_candidate_ledger):
        parser.error("--with-candidate-report requires both candidate ledger computations")
    if args.local_candidate_worker and (not args.capture_candidate_ledger or args.python_only
                                        or args.freeze_candidate_ledger or args.cold_repeats or args.report_only):
        parser.error("--local-candidate-worker requires candidate capture and both workers with retained evidence")
    if args.capture_candidate_ledger and (not (args.python_only or args.local_candidate_worker) or args.kind != ["simulation"]):
        parser.error("--capture-candidate-ledger requires --kind simulation and a local candidate validation lane")
    if args.verify_ml_projection and (not (args.python_only or args.local_model_worker)
                                      or args.kind != ["simulation"] or args.simulation_overlay is None):
        parser.error("--verify-ml-projection requires a frozen simulation overlay and a local validation lane")
    if args.local_model_worker and (args.python_only or args.report_only or args.cold_repeats or not args.verify_ml_execution):
        parser.error("--local-model-worker requires retained evidence from both workers and --verify-ml-execution")
    if args.verify_ml_execution and not args.verify_ml_projection:
        parser.error("--verify-ml-execution also requires --verify-ml-projection")
    if args.warmup_skip < 0:
        parser.error("--warmup-skip must be nonnegative")
    if args.simulation_stress and (args.cold_repeats or args.report_only or args.python_only and not (args.verify_ml_execution or args.with_candidate_report)):
        parser.error("--simulation-stress requires both worker lanes and retained native evidence")
    if args.trace_limit is not None and (not args.native_redis_cold or not 5_000 <= args.trace_limit <= 10_000):
        parser.error("--trace-limit must be between 5000 and 10000 and requires --native-redis-cold")
    if args.observed_study:
        if args.execution_policy is None or args.cold_repeats:
            parser.error("--observed-study requires a local --execution-policy and the running worker harness")
        from strategy_studio_service import worker_execution_journal

        worker_execution_journal.journal_root = lambda: args.output / "worker-evidence"
    asyncio.run(verify(args))


if __name__ == "__main__":
    main()
