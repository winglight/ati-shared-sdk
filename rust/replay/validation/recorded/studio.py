"""Run the native Studio replay and complete report builders on a local corpus."""

import argparse
import asyncio
from bisect import bisect_left, bisect_right
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
import json
import subprocess
from pathlib import Path
import time
from unittest.mock import patch

import pyarrow as pa
from pydantic_core import to_json

from ati_shared_sdk.common.historical_runtime import account_evidence, prepared, replay as sdk_replay
from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace, emit_trace, trace_scope
from ati_shared_sdk.common.prop_evaluation import historical_position_equity_observation
from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import computation_plan_scope
from strategy_studio_service import historical_simulation
from strategy_studio_service.backtest_runner import (
    StudioBacktestRunner, _BacktestMarketData, _RunState, _StatefulWorkflowReplayContext,
)
from strategy_studio_service.backtest_schemas import StudioBacktestRunCreateRequest, StudioBacktestRunSummary
from strategy_studio_service.historical_replay import replay_history_batch
from strategy_studio_service.local_native_worker import FrozenStudioContext, SimulationJournal
from strategy_studio_service.replay_pages import ReplayPages
from strategy_studio_service.simulation_runner import StudioSimulationRunner, _BarSubscription, _ReplayData
from strategy_studio_service.simulation_schemas import StudioSimulationRunCreateRequest, StudioSimulationRunSummary

from freeze import CONTRACT, SCHEMA, SYMBOL, WORKFLOW_DIGEST, digest

RUN_ID = "local-recorded-bbe75"
SOURCES = {"source_main": ("1m", 60), "source_signal": ("5m", 300), "source_trend": ("15m", 900)}


def stamp(epoch):
    return datetime.fromtimestamp(epoch, UTC)


def json_default(value):
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"unexpected value {type(value).__name__}")


def dump(stream, value):
    stream.write(json.dumps(value, separators=(",", ":"), allow_nan=False, default=json_default) + "\n")


class Trace(NativeExecutionTrace):
    def __init__(self, stream):
        super().__init__(RUN_ID, timeframe="1m")
        self.stream = stream

    def emit(self, kind, *, timestamp=None, source_key=None, **facts):
        super().emit(kind, timestamp=timestamp, source_key=source_key, **facts)
        if self.stream is not None and kind in {"SIGNAL", "OPPORTUNITY", "RISK", "ORDER", "ORDER_TERMINAL", "FILL", "EE_DECISION", "EE", "EXIT"}:
            dump(self.stream, {"kind": kind, "timestamp": timestamp,
                               "sourceKey": source_key, "facts": facts})


class Corpus:
    def __init__(self, root, *, smoke, native_graph=False):
        self.root = root
        self.manifest = json.loads((root / "manifest.json").read_text())
        if (self.manifest["schema"], self.manifest["contract"], self.manifest["workflowSha256"]) != (
            "ati-recorded-mtf-replay.v1", CONTRACT, WORKFLOW_DIGEST,
        ) or digest(root / "workflow.json") != WORKFLOW_DIGEST:
            raise ValueError("unexpected BBE75 fixture identity")
        self.start = stamp(self.manifest["smokeStart" if smoke else "scoreStart"])
        self.end = stamp(self.manifest["smokeEnd" if smoke else "endExclusive"])
        self.subscriptions = [_BarSubscription(name, SYMBOL, tf) for name, (tf, _) in SOURCES.items()]
        self.sources = {name: self._read(tf, width) for name, (tf, width) in SOURCES.items()
                        if not native_graph or name == "source_main"}
        self.timestamps = {name: [row["timestamp"] for row in rows] for name, rows in self.sources.items()}
        primary = self.sources["source_main"]
        start = bisect_left(self.timestamps["source_main"], self.start)
        self.primary = primary[start:]
        if not self.primary:
            raise ValueError("empty scored window")
        self.size = self.manifest["pageSize"]
        self.counts = [min(self.size, len(self.primary) - offset) for offset in range(0, len(self.primary), self.size)]

    def _read(self, timeframe, width):
        path = self.root / (timeframe + ".arrow")
        source = self.manifest["sources"][timeframe]
        if digest(path) != source["sha256"]:
            raise ValueError(f"{timeframe} source digest does not match")
        previous = None
        count = 0
        rows = []
        minute_seconds = int(self.end.timestamp())
        with pa.memory_map(str(path)) as mapped, pa.ipc.open_stream(mapped) as reader:
            if reader.schema != SCHEMA:
                raise ValueError("unexpected Arrow schema")
            for batch in reader:
                for row in batch.to_pylist():
                    timestamp = row.pop("time")
                    row.pop("nyCloseSecond")
                    if timestamp % width or previous is not None and timestamp <= previous:
                        raise ValueError(f"unordered or off-grid {timeframe} source")
                    count += 1
                    previous = timestamp
                    if timestamp + width <= minute_seconds:
                        rows.append(dict(row, timestamp=stamp(timestamp), end=stamp(timestamp+width),
                                         timeframe=timeframe, symbol=SYMBOL, isClosed=True))
        if previous is None or count != source["rowCount"] or previous + width != source["endExclusive"]:
            raise ValueError(f"{timeframe} source coverage changed")
        return rows

    def page(self, index):
        return self.primary[index*self.size:(index+1)*self.size]

    def market(self, index):
        primary = self.page(index)
        upper = primary[-1]["timestamp"]
        by_node = {name: rows[:bisect_right(self.timestamps[name], upper)] for name, rows in self.sources.items()}
        by_key = {(SYMBOL, SOURCES[name][0]): rows for name, rows in by_node.items()}
        return primary, by_node, by_key

    async def simulation_page(self, index):
        primary, by_node, by_key = self.market(index)
        return _ReplayData(SYMBOL, "1m", primary, self.subscriptions, by_key, by_node)


async def quiet(*_args, **_kwargs):
    pass


def observe(runner, trace, signals, *, substitute=None):
    # Keep the native report's trace and stream the observations past its display cap.
    state = runner._state(RUN_ID)
    state.stateful_computation_replay_states = {}
    state.execution_trace = trace
    original = runner._run_stateful_workflow_bar

    async def replay(run_id, workflow, market, ee, previous=None, *, total_bars=None, final_chunk=True):
        with trace_scope(trace):
            if substitute is None:
                session = await runner._replay_certified(run_id, workflow, market, ee, previous,
                                                         total_bars=total_bars, final_chunk=final_chunk)
            else:
                # The isolated Rust executor has already checked all three source
                # schemas, windows and checksums and supplied the whole decision graph.
                session = await replay_history_batch(runner, run_id, workflow, market, ee, previous,
                                                     total_bars=total_bars, final_chunk=final_chunk)
        trace.final = final_chunk
        return session

    async def signal(workflow, bars, index, request, market, position, **kwargs):
        bar = bars[index]
        result = (await original(workflow, bars, index, request, market, position, **kwargs)
                  if substitute is None else substitute.signals.get(bar["timestamp"]))
        if signals is not None and result is not None:
            dump(signals, result)
        return result

    def snapshot(bar, position, cash, point_value, session, pending):
        if position is None:
            equity = cash
            held = None
        else:
            equity, _ = historical_position_equity_observation(
                cash=cash, entry_price=position.entry_price, side=position.side,
                quantity=position.quantity, point_value=point_value, bar=bar,
            )
            held = [position.side, position.quantity, position.entry_price,
                    position.entry_time, position.stop_loss, position.take_profit]
        return [bar["timestamp"], cash, equity, held, pending is not None, dict(session.risk_trade_count_by_day)]

    if substitute is not None:
        async def prepare_for_native_signals(*_args, previous=None, **_kwargs):
            return previous or _StatefulWorkflowReplayContext({}, {}, {}, {})

        runner._prepare_stateful_workflow_replay = prepare_for_native_signals
    runner._replay = replay
    runner._run_stateful_workflow_bar = signal
    if trace.stream is not None:
        runner._step_snapshot = snapshot
        runner._step_observer = lambda _bar, row: dump(trace.stream, {"kind": "BAR", "state": row})


async def run(corpus, mode, stream, signals, *, substitute=None):
    raw_workflow = json.loads((corpus.root / "workflow.json").read_text())
    workflow = prepared._workflow(raw_workflow)
    service = FrozenStudioContext(workflow.model_dump(by_alias=True))
    execution = {
        "defaultQuantity": 1,
        "initialCash": 100000,
        "feeProfileId": "fee_profile.ibkr_default.v2",
        "commissionModel": "ibkr",
        "slippageModel": {"type": "fixed_ticks", "ticks": 1, "tickSize": .25},
        "flattenAtEnd": True,
    }
    request_base = dict(workflowId=workflow.workflow_id, symbols=[SYMBOL], timeframe="1m",
                        timeframes=["1m", "5m", "15m"], startTime=corpus.start, endTime=corpus.end)
    fields = dict(runId=RUN_ID, workflowId=workflow.workflow_id, strategyName=workflow.name,
                  timeframe="1m", timeframes=["1m", "5m", "15m"],
                  status="running", progress=0, createdAt=corpus.start, updatedAt=corpus.start)
    trace = Trace(stream)
    backtest = StudioBacktestRunner(service)
    if mode == "backtest":
        request = StudioBacktestRunCreateRequest.model_validate({
            **request_base, "execution": {**execution, "fillModel": {"type": "next_bar_open"}},
            "risk": {"enabled": True, "mode": "strategy_spec"},
        })
        state = _RunState(request=request, summary=StudioBacktestRunSummary(**fields))
        backtest._runs[RUN_ID] = state
        backtest._notify = backtest._persist_run_now = backtest._persist_pending_trades = backtest._append_log = quiet
        observe(backtest, trace, signals, substitute=substitute)
        ee = backtest._resolve_ee_spec(workflow, request)
        session = None
        with computation_plan_scope(), native_exits(substitute):
            for i in range(len(corpus.counts)):
                primary, by_node, by_key = corpus.market(i)
                market = _BacktestMarketData(SYMBOL, "1m", primary, by_node, corpus.subscriptions, bars_by_key=by_key)
                session = await backtest._replay(RUN_ID, workflow, market, ee, session,
                                                 total_bars=len(corpus.primary), final_chunk=i == len(corpus.counts)-1)
        report = backtest._build_report(RUN_ID, workflow)
        return report.model_dump(mode="json", by_alias=True), [row.model_dump(mode="json", by_alias=True) for row in state.trades]

    request = StudioSimulationRunCreateRequest.model_validate({
        **request_base, "execution": {**execution, "fillModel": "next_bar_open"},
        "template": {"parameterSweep": {"enabled": False}},
    })
    repository = SimulationJournal(request, StudioSimulationRunSummary(**fields, templateId="deployment_readiness"))
    runner = StudioSimulationRunner(service, repository)
    runner._log = runner._notify = quiet
    data = _ReplayData(SYMBOL, "1m", ReplayPages(corpus.counts, corpus.simulation_page), corpus.subscriptions)

    class ObservedAdapter(historical_simulation.HistoricalSimulationAdapter):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            observe(self, trace, signals, substitute=substitute)

    try:
        encode_account_evidence = (patch.object(account_evidence, "json", AccountEvidenceJSON)
                                   if substitute is not None else nullcontext())
        with (computation_plan_scope(), native_exits(substitute), encode_account_evidence,
              patch.object(historical_simulation, "HistoricalSimulationAdapter", ObservedAdapter)):
            experiment = await runner._run_experiment(
                run_id=RUN_ID, request=request, workflow=workflow, replay_data=data,
                experiment_id="baseline", label="Baseline", kind="baseline",
                experiment_index=1, experiment_total=1, progress_start=0, progress_end=1,
            )
        report = runner._build_report(RUN_ID, request, workflow, ["deployment_readiness"], data, experiment, [])
        return report.model_dump(mode="json", by_alias=True), experiment.trade_events
    finally:
        runner._shutdown_replay_executor(terminate=True)


@dataclass
class NativeDecisions:
    signals: dict
    noop_exit_clocks: set


def native_exits(decisions):
    if decisions is None:
        return nullcontext()
    settle_with_studio = sdk_replay._advance_lot_exits

    def apply_exit(owner, *, bar, position, cash, pending_order, pending_exit_order, signal, observer, **context):
        if position is None:
            return position, cash, pending_order, pending_exit_order, signal
        clock = bar["end"]
        if clock not in decisions.noop_exit_clocks:
            result = settle_with_studio(
                owner, bar=bar, position=position, cash=cash, pending_order=pending_order,
                pending_exit_order=pending_exit_order, signal=signal, observer=observer, **context,
            )
            if result[0] is not None:
                raise ValueError(f"missing native exit decision at {clock}")
            return result

        decisions.noop_exit_clocks.remove(clock)
        owner._update_excursion(position, bar["close"])
        metrics = position.ee_context.state_metrics
        metrics.holding_bars += 1
        metrics.holding_seconds = int((clock - position.entry_time).total_seconds())
        emit_trace("EE_DECISION", timestamp=clock, source_key=position.entry_order.get("sourceSignalKey"),
                   action="NO_ACTION", ruleId=None)
        if observer is not None:
            observer.exit_checks += 1
        return position, cash, pending_order, pending_exit_order, None

    # Consume verified native holding decisions. Use Studio's settlement path
    # so the existing report owner can attach its protection and audit evidence.
    return patch.object(sdk_replay, "_advance_lot_exits", apply_exit)


@lru_cache(maxsize=16)
def sorted_keys(keys):
    return sorted(keys)


def ordered_fields(row):
    return {key: ordered_fields(row[key]) if isinstance(row[key], dict) else row[key]
            for key in sorted_keys(tuple(row))}


class AccountEvidenceJSON:
    @staticmethod
    def dumps(value, **options):
        # These advance entries contain ASCII clocks and finite decimal
        # amounts. Full report parity also checks the digest of every advance.
        if isinstance(value, dict) and value.get("kind") == "advance":
            return to_json(ordered_fields(value)).decode()
        return json.dumps(value, **options)


def evaluate_rust(rust, corpus, output, *, smoke):
    computed = output / "rust-features"
    subprocess.run([str(rust), "bbe75-features", str(corpus.root), str(computed),
                    "smoke" if smoke else "long"], check=True)
    ticks = {row["timestamp"]: row["close"] for row in corpus.primary}
    rows = {}
    previous = None
    with (computed / "decisions.jsonl").open() as stream:
        for line in stream:
            record = json.loads(line)
            timestamp = stamp(record["time"])
            side = record["side"]
            price = record["price"]
            if side not in {"long", "short"} or ticks.get(timestamp) != price or (
                previous is not None and previous >= timestamp
            ):
                raise ValueError("invalid decision from BBE75 Rust executor")
            previous = timestamp
            rule = f"main:{side}"
            # Adapt the native decision to the existing Studio signal contract.
            rows[timestamp] = {
                "timestamp": timestamp, "barIndex": 1, "symbol": SYMBOL,
                "timeframe": "1m", "action": "BUY" if side == "long" else "SELL", "side": side,
                "price": price, "entryPrice": price, "confidence": 1,
                "reason": rule, "matchedRuleIds": [rule], "replaySource": "signal_rule_engine_dsl_v3",
                "referenceLevels": {"structureExtreme": record["structureExtreme"]},
            }
    exit_clocks = set()
    with (computed / "economics.jsonl").open() as stream:
        for line in stream:
            if line.startswith('["EE_DECISION",'):
                _, epoch, action = json.loads(line)
                clock = stamp(epoch)
                if action != "NO_ACTION" or clock in exit_clocks:
                    raise ValueError("unsupported or duplicate native exit decision")
                exit_clocks.add(clock)
    return NativeDecisions(rows, exit_clocks)


def run_case(fixture, output, mode, *, smoke=False, rust_bin=None, report_only=False):
    start = time.perf_counter()
    corpus = Corpus(fixture, smoke=smoke, native_graph=rust_bin is not None)
    output.mkdir(parents=True, exist_ok=False)
    substitute = evaluate_rust(rust_bin, corpus, output, smoke=smoke) if rust_bin else None
    with ExitStack() as stack:
        events, signals = None, None
        if not report_only:
            events = stack.enter_context((output / "events.jsonl").open("x"))
            signals = stack.enter_context((output / "signals.jsonl").open("x"))
        report, trades = asyncio.run(run(corpus, mode, events, signals, substitute=substitute))
        if substitute is not None and substitute.noop_exit_clocks:
            raise ValueError("unused native exit decisions")
    for name, contents in (("studio-report.json", report), ("trades.json", trades)):
        with (output / name).open("x") as stream:
            dump(stream, contents)
    report = json.loads((output / "studio-report.json").read_text())
    json.loads((output / "trades.json").read_text())
    measurement = {"elapsedAfterImports": time.perf_counter()-start, "inputDigest": digest(fixture / "manifest.json"),
                   "mode": mode, "graphExecutor": "rust" if rust_bin else "python", "scoredBars": len(corpus.primary),
                   "closedTrades": len(trades), "reportFields": sorted(report)}
    with (output / "measurement.json").open("x") as stream:
        dump(stream, measurement)
    return measurement


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("mode", choices=("backtest", "simulation"))
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--rust-bin", type=Path, help="Use Rust for the frozen market-only graph")
    parser.add_argument("--report-only", action="store_true", help="Skip extra verification streams, retain the full Studio report")
    args = parser.parse_args()
    result = run_case(args.fixture, args.output, args.mode, smoke=args.smoke, rust_bin=args.rust_bin,
                      report_only=args.report_only)
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
