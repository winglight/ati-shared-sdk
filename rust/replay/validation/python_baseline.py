"""Run the frozen Cloud Backtest or ordinary HistoricalSimulationAdapter locally."""

import argparse
import asyncio
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa

from ati_shared_sdk.common.prop_evaluation import historical_position_equity_observation
from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace, trace_scope
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from strategy_studio_service.backtest_runner import (
    StudioBacktestRunner, _BacktestMarketData, _BarSubscription, _RunState,
)
from strategy_studio_service.backtest_schemas import (
    StudioBacktestRunCreateRequest, StudioBacktestRunSummary,
)
from strategy_studio_service.historical_simulation import HistoricalSimulationAdapter
from strategy_studio_service.replay_pages import ReplayPages
from strategy_studio_service.simulation_runner import StudioSimulationRunner, _ReplayData
from strategy_studio_service.simulation_schemas import StudioSimulationRunCreateRequest

from fixture import SCHEMA, SYMBOL, TIMEFRAME, sha256

RUN_ID = "local-rust-validation"
EVENT_FIELDS = {
    "SIGNAL": ("action",),
    "OPPORTUNITY": ("positionOpen", "pendingEntry", "pendingExit", "accountAllowed"),
    "RISK": ("allowed",),
    "ORDER": ("quantity", "orderType"),
    "FILL": ("quantity", "price"),
    "ORDER_TERMINAL": ("lifecycleState", "appliedEntry"),
    "EE_DECISION": ("action", "ruleId"),
    "EE": ("reason", "quantity", "price", "netPnl"),
    "EXIT": ("reason", "quantity", "price", "netPnl"),
}
TRADE_FIELDS = (
    "side", "quantity", "entryTime", "exitTime", "entryPrice", "exitPrice",
    "pnl", "commission", "grossPnl", "exitReason",
)


def stamp(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return int(value.timestamp())


class ProjectionTrace(NativeExecutionTrace):
    def __init__(self, stream):
        super().__init__(RUN_ID, timeframe=TIMEFRAME)
        self.stream = stream
        self.features = {}
        self.feature_window = None

    def emit(self, kind, *, timestamp=None, source_key=None, **facts):
        fields = EVENT_FIELDS.get(kind)
        if fields is None:
            return
        event = [kind, stamp(timestamp), *(facts.get(field) for field in fields)]
        self.write(event)
        self.counts[kind] += 1

    def write(self, event):
        self.stream.write(json.dumps(event, separators=(",", ":"), allow_nan=False) + "\n")


async def quiet(*_args, **_kwargs):
    pass


class PagedSource:
    def __init__(self, reader, manifest):
        self.reader = reader
        self.consumed_rows = 0
        self.manifest = manifest

    def load(self):
        batch = self.reader.read_next_batch()
        if not 1 <= batch.num_rows <= self.manifest["batchSize"]:
            raise ValueError("invalid batch size")
        rows = batch.to_pylist()
        for row in rows:
            expected = self.manifest["start"] + self.consumed_rows * self.manifest["barSeconds"]
            if row.pop("time") != expected:
                raise ValueError("unexpected fixture clock")
            self.consumed_rows += 1
            row.update(timestamp=datetime.fromtimestamp(expected, UTC), symbol=SYMBOL, timeframe=TIMEFRAME, is_closed=True)
        return rows

    def verify_end(self):
        if self.consumed_rows != self.manifest["rowCount"] or next(self.reader, None) is not None:
            raise ValueError("incomplete or overlong source")


def attach_trace(runner, state, trace):
    async def replay(run_id, workflow, market, ee, session=None, **kwargs):
        first = stamp(market.primary_bars[0]["timestamp"])
        last = stamp(market.primary_bars[-1]["timestamp"])
        trace.feature_window = (first, last)
        with trace_scope(trace):
            result = await runner._replay_certified(run_id, workflow, market, ee, session, **kwargs)
        if trace.features:
            raise ValueError("unmatched native feature observations in the page")
        return result

    def snapshot(bar, position, cash, point_value, _session, pending):
        equity = cash
        if position is not None:
            equity, _ = historical_position_equity_observation(
                cash=cash, entry_price=position.entry_price, side=position.side,
                quantity=position.quantity, point_value=point_value, bar=bar,
            )
        timestamp = stamp(bar["timestamp"])
        if timestamp not in trace.features:
            raise ValueError(f"missing native feature observation at replay clock {timestamp}")
        body = trace.features.pop(timestamp)
        return [
            "BAR", timestamp, cash, equity, pending is not None,
            None if position is None else position.entry_price, body,
        ]

    runner._replay = replay
    runner._step_snapshot = snapshot
    runner._step_observer = lambda _bar, snapshot: trace.write(snapshot)
    state.execution_trace = trace


async def run(manifest, source, mode, trace):
    workflow = StrategyStudioWorkflowDefinition.model_validate(manifest["workflow"])
    engine = StrategyStudioWorkflowEngine()
    service = SimpleNamespace(_workflow_engine=engine)
    errors = [issue for issue in engine.validate(workflow) if issue.severity == "error"]
    if errors:
        raise ValueError(errors)
    evaluate = engine._executors["feature.indicator_pack"]

    async def observe_features(*args):
        result = await evaluate(*args)
        first, last = trace.feature_window
        for row in result["data"]["featureRows"]:
            timestamp = stamp(row["timestamp"])
            if first <= timestamp <= last:
                if timestamp in trace.features:
                    raise ValueError("duplicate native feature observation")
                trace.features[timestamp] = row["body"]
        return result

    engine._executors["feature.indicator_pack"] = observe_features
    start = datetime.fromtimestamp(manifest["start"], UTC)
    end = datetime.fromtimestamp(manifest["endExclusive"], UTC)
    total = manifest["rowCount"]
    chunk_size = manifest["batchSize"]
    req = dict(
        workflowId=workflow.workflow_id, symbols=[SYMBOL], timeframe=TIMEFRAME,
        startTime=start, endTime=end, execution=manifest["requests"][mode],
    )
    subscription = _BarSubscription("bars", SYMBOL, TIMEFRAME)

    if mode == "simulation":
        request = StudioSimulationRunCreateRequest.model_validate(req)
        owner = StudioSimulationRunner(service, repository=None)
        adapter = HistoricalSimulationAdapter(
            owner, run_id=RUN_ID, request=request, workflow=workflow,
            experiment_id="baseline", progress=quiet,
        )
        attach_trace(adapter, adapter.state, trace)

        async def load(_index):
            rows = source.load()
            return _ReplayData(SYMBOL, TIMEFRAME, rows, [subscription], {(SYMBOL, TIMEFRAME): rows}, {"bars": rows})

        counts = [min(chunk_size, total - first) for first in range(0, total, chunk_size)]
        replay_data = _ReplayData(SYMBOL, TIMEFRAME, ReplayPages(counts, load), [subscription])
        try:
            trades, proof, _ = await adapter.run(replay_data, owner._resolve_ee_spec(workflow, request))
            if proof.causal["status"] != "PASS":
                raise ValueError(proof.causal)
            return trades, adapter.state, adapter.session
        finally:
            owner._shutdown_replay_executor(terminate=True)

    request = StudioBacktestRunCreateRequest.model_validate({
        **req, "risk": {"enabled": True, "mode": "strategy_spec"},
    })
    runner = StudioBacktestRunner(service, repository=None)
    runner._notify = runner._persist_run_now = runner._persist_pending_trades = runner._append_log = quiet
    state = _RunState(request=request, summary=StudioBacktestRunSummary(
        runId=RUN_ID, workflowId=workflow.workflow_id, strategyName=workflow.name,
        timeframe=TIMEFRAME, status="running", progress=0, createdAt=start, updatedAt=start,
    ))
    runner._runs[RUN_ID] = state
    attach_trace(runner, state, trace)
    ee = runner._resolve_ee_spec(workflow, request)
    session = None
    for first in range(0, total, chunk_size):
        rows = source.load()
        data = _BacktestMarketData(SYMBOL, TIMEFRAME, rows,
                                   bars_by_subscription={"bars": rows},
                                   bars_by_key={(SYMBOL, TIMEFRAME): rows}, subscriptions=[subscription])
        session = await runner._replay(
            RUN_ID, workflow, data, ee, session, total_bars=total, final_chunk=first + len(rows) == total,
        )
    trades = [trade.model_dump(mode="json", by_alias=True) for trade in state.trades]
    return trades, state, session


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("mode", choices=("backtest", "simulation"))
    args = parser.parse_args()
    started = time.perf_counter()
    manifest_path = args.fixture / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    source_path = args.fixture / "bars.arrow"
    if sha256(source_path) != manifest["barsSha256"]:
        raise ValueError("frozen source checksum mismatch")
    args.output.mkdir(parents=True, exist_ok=False)
    with pa.memory_map(str(source_path)) as mapped, pa.ipc.open_stream(mapped) as reader, (
        args.output / "events.jsonl"
    ).open("x") as stream:
        if reader.schema != SCHEMA:
            raise ValueError("unexpected Arrow schema")
        trace = ProjectionTrace(stream)
        source = PagedSource(reader, manifest)
        trades, state, session = asyncio.run(run(manifest, source, args.mode, trace))
        source.verify_end()
        if trace.features:
            raise ValueError("unmatched native feature observations")
    report = {
        "inputDigest": sha256(manifest_path),
        "mode": args.mode,
        "processedBars": session.processed_bars,
        "endingCash": session.cash,
        "maxDrawdownPct": state.max_drawdown_pct,
        "trades": [
            {field: stamp(trade[field]) if field in {"entryTime", "exitTime"} else trade[field]
             for field in TRADE_FIELDS}
            for trade in trades
        ],
    }
    for name, value in (("report.json", report), ("timing.json", {
        "elapsedAfterImports": time.perf_counter() - started,
        "baselineSdk": os.environ.get("ATI_BASELINE_SDK"),
        "baselineCloud": os.environ.get("ATI_BASELINE_CLOUD"),
    })):
        with (args.output / name).open("x") as stream:
            json.dump(value, stream, separators=(",", ":"), allow_nan=False)


if __name__ == "__main__":
    main()
