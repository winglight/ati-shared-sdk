"""Compare a full 2025 ordinary native OHL replay on synthetic cash-session rows.

Run in a fresh process with the selected SDK and Cloud backend/src on PYTHONPATH:
  python benchmarks/benchmark_ohl_native_cpu.py canonical.json --output baseline.json
Use separate SDK checkouts/processes for baseline and candidate; compare output SHA.
Default timing has neither tracemalloc nor cProfile; --profile is a separate diagnostic.
Layer timers nest (do not sum them); async thread CPU excludes offloaded preparation.
Fixture retrieval/persistence is fake, not a measurement of production network I/O.
Captured contexts/signals add benchmark-only overhead to total time and RSS.

No live API calls. Calendar/session labels come from the graph. The default native
5000-minute virtual windows, original 460-day source policy, 252-slot machines,
20/80 rules, one-contract execution, Risk, EE and costs remain intact. External
row retrieval returns identical deterministic rows for both modes. This is a
full-year synthetic equivalence test, not a production market-data rerun.
"""

import argparse
import cProfile
from contextlib import nullcontext
import resource
from collections import defaultdict
import asyncio
import copy
import hashlib
import json
import math
import re
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from ati_shared_sdk.common.workflow_runtime.schemas import (
    StrategyStudioWorkflowDefinition,
)
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
)
from strategy_studio_service.backtest_runner import (
    StudioBacktestRunner,
    _RunState,
)
from strategy_studio_service.backtest_schemas import (
    StudioBacktestRunCreateRequest,
    StudioBacktestRunSummary,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow", type=Path)
    parser.add_argument(
        "--artifacts",
        type=Path,
        help="Save full outputs for independent inspection or reuse",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--profile", action="store_true")
    parser.add_argument("--label", default="baseline")
    parser.add_argument("--chunk-limit", type=int)
    args = parser.parse_args()
    w = StrategyStudioWorkflowDefinition.model_validate_json(args.workflow.read_text())
    sessions = []
    for c in next(n for n in w.nodes if n.node_id == "clock").config["computations"]:
        if c["id"].startswith("cash_session_part_"):
            sessions += [
                (datetime.fromisoformat(a), datetime.fromisoformat(b))
                for a, b in re.findall(
                    r"input.timestamp >= '([^']+)' and input.timestamp < '([^']+)'",
                    c["parameters"]["expression"],
                )
            ]
    sessions = sorted(set(sessions))
    score_start = datetime(2025, 1, 1, 5, tzinfo=UTC)
    score_end = datetime(2026, 1, 1, 5, tzinfo=UTC)
    sessions = [(a, b) for a, b in sessions if a < score_end]
    rows = []
    for i, (a, b) in enumerate(sessions):
        p = 15000 + i * 2
        for j, t in enumerate(
            (
                *[a + timedelta(minutes=k) for k in range(14)],
                b - timedelta(minutes=5),
                b - timedelta(minutes=1),
            )
        ):
            # Vary previous cash-day excursion so both strict 20/80 tails are exercised.
            spread = 10 + (i % 13) * 5
            price = p + (j - 1) * math.sin(i) * spread
            rows.append(
                {
                    "symbol": "MNQ",
                    "timeframe": "1m",
                    "timestamp": t,
                    "open": price,
                    "close": price + 0.1,
                    "high": price + 1,
                    "low": price - 1,
                    "volume": 100,
                    "is_closed": True,
                }
            )
    score = [r for r in rows if r["timestamp"] >= score_start]
    req = StudioBacktestRunCreateRequest(
        workflowId=w.workflow_id,
        workflowVersion=1,
        symbols=["MNQ"],
        timeframe="1m",
        startTime=score_start,
        endTime=score_end,
        execution={"initialCash": 100000, "defaultQuantity": 1, "marketSession": "RTH"},
        risk={"enabled": True, "mode": "strategy_spec"},
    )
    req.execution.noOvernightSessionWindows = [
        {"symbol": "MNQ", "sessionOpen": a.isoformat(), "sessionClose": b.isoformat()}
        for a, b in sessions
        if a >= score_start
    ]

    async def noop(*args, **kwargs):
        pass

    async def run(cls):
        runner = cls(
            SimpleNamespace(_workflow_engine=StrategyStudioWorkflowEngine()),
            repository=None,
        )
        state = _RunState(
            request=req.model_copy(deep=True),
            summary=StudioBacktestRunSummary(
                runId="offline",
                workflowId=w.workflow_id,
                strategyName=w.name,
                timeframe="1m",
                status="running",
                progress=0,
                createdAt=score_start,
                updatedAt=score_start,
            ),
        )
        runner._runs["offline"] = state
        for name in [
            "_append_log",
            "_persist_pending_trades",
            "_persist_run_now",
            "_notify",
        ]:
            setattr(runner, name, noop)
        layers = defaultdict(lambda: {"calls": 0, "wall": 0.0, "cpu": 0.0})

        def sync_timer(obj, name, label):
            original = getattr(obj, name)

            def timed(*a, **kw):
                start = time.perf_counter()
                cpu = time.thread_time()
                try:
                    return original(*a, **kw)
                finally:
                    layers[label]["calls"] += 1
                    layers[label]["wall"] += time.perf_counter() - start
                    layers[label]["cpu"] += time.thread_time() - cpu

            setattr(obj, name, timed)

        def async_timer(obj, name, label):
            original = getattr(obj, name)

            async def timed(*a, **kw):
                start = time.perf_counter()
                cpu = time.thread_time()
                try:
                    return await original(*a, **kw)
                finally:
                    layers[label]["calls"] += 1
                    layers[label]["wall"] += time.perf_counter() - start
                    layers[label]["cpu"] += time.thread_time() - cpu

            setattr(obj, name, timed)

        from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
        from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor

        sync_timer(ComputationCompiler, "compile", "compile")
        sync_timer(ComputationExecutor, "execute", "execute")
        sync_timer(runner, "_run_workflow_bar_sync", "static_prefix")
        async_timer(runner, "_load_market_data", "market_data_adapter")
        async_timer(runner, "_prepare_stateful_workflow_replay", "prepare")
        async_timer(runner, "_run_stateful_workflow_bar", "per_bar_workflow")
        if args.chunk_limit:
            native_windows = runner._virtual_chunk_windows
            runner._virtual_chunk_windows = lambda *a, **kw: native_windows(*a, **kw)[
                : args.chunk_limit
            ]
        profiler = cProfile.Profile()
        native_sync = runner._run_workflow_bar_sync
        if args.profile:

            def profiled(*a, **kw):
                profiler.enable()
                try:
                    return native_sync(*a, **kw)
                finally:
                    profiler.disable()

            runner._run_workflow_bar_sync = profiled
        observed = []
        signals = []
        reads = []
        prefix_batches = []
        native = runner._prepare_stateful_workflow_replay
        native_signal = runner._run_stateful_workflow_bar

        async def capture(*args, **kwargs):
            out = await native(*args, **kwargs)
            observed.append(copy.deepcopy(out.__dict__))
            return out

        async def capture_signal(*args, **kwargs):
            out = await native_signal(*args, **kwargs)
            signals.append(copy.deepcopy(out))
            return out

        runner._prepare_stateful_workflow_replay = capture
        runner._run_stateful_workflow_bar = capture_signal
        native_prefix = runner._run_workflow_bar_sync

        def prefix(*args, **kwargs):
            if len(args) > 7 and args[7]:
                payload = args[1].get("bars")
                source = payload.get("bars") if isinstance(payload, dict) else payload
                prefix_batches.append(len(source))
            return native_prefix(*args, **kwargs)

        runner._run_workflow_bar_sync = prefix

        async def load(request, *, symbol=None, timeframe=None, start_time=None, end_time=None):
            lower = start_time or request.start_time
            upper = end_time or request.end_time
            selected = [dict(r) for r in rows if lower <= r["timestamp"] <= upper]
            reads.append({"start": lower, "end": upper, "rows": len(selected)})
            return selected

        runner._load_bars = load
        async_timer(runner, "_load_bars", "fixture_transport")
        captured = []
        native_replay = runner._replay

        async def replay(*args, **kwargs):
            session = await native_replay(*args, **kwargs)
            captured[:] = [session]
            return session

        runner._replay = replay
        await runner._replay_virtual_chunks(
            "offline", w, req, runner._resolve_ee_spec(w, req), total_bars=len(score)
        )
        session = captured[0]
        if args.profile:
            profiler.dump_stats(str(args.output) + ".pstats")
        (args.output.parent / (args.label + "-layers.json")).write_text(
            json.dumps(dict(layers), indent=2)
        )
        print("LAYERS", args.label, json.dumps(dict(layers)), flush=True, file=sys.stderr)
        return {
            "contexts": observed,
            "signals": signals,
            "trades": [t.model_dump(mode="json", by_alias=True) for t in state.trades],
            "cash": session.cash,
            "equity": state.equity_curve,
            "risk": state.account_risk_transitions,
            "checkpoints": session.stateful_workflow.state_machine_checkpoints,
            "processedBars": session.processed_bars,
            "reads": reads,
            "prefix_batches": prefix_batches,
        }

    result = {
        "synthetic": True,
        "sourceRows": len(rows),
        "warmupRows": len(rows) - len(score),
        "scoreRows": len(score),
        "sessions": len(sessions),
        "modes": {},
    }
    for label, cls in [
        (args.label, StudioBacktestRunner),
    ]:
        t = time.perf_counter()
        cput = time.process_time()
        try:
            from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import (
                computation_plan_scope,
            )
        except ModuleNotFoundError as exc:
            if exc.name != "ati_shared_sdk.common.workflow_runtime.computation_runtime_cache":
                raise
            computation_plan_scope = nullcontext  # Unmodified baseline SDK.
        with computation_plan_scope():
            out = asyncio.run(run(cls))
        batches = out.pop("prefix_batches", [])
        print(
            "prefix batches",
            label,
            len(batches),
            max(batches, default=0),
            flush=True,
            file=sys.stderr,
        )
        last = out["contexts"][0]["state_machine_previous_rows"]
        result["modes"][label] = {
            "seconds": time.perf_counter() - t,
            "cpuSeconds": time.process_time() - cput,
            "peakRssMiB": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
            "sha256": hashlib.sha256(
                json.dumps(out, sort_keys=True, default=str).encode()
            ).hexdigest(),
            "trades": len(out["trades"]),
            "signals": sum(s is not None for s in out["signals"]),
            "chunks": len(out["contexts"]),
            "maxPrefixBatch": max(batches, default=0),
            "prefixBatches": len(batches),
            "historyDays": last["cash_state"]["historyDays"],
            "validHistory": last["daily_score"]["validHistory"],
        }
        if args.artifacts:
            args.artifacts.mkdir(parents=True, exist_ok=True)
            (args.artifacts / f"{label}-output.json").write_text(
                json.dumps(out, sort_keys=True, default=str)
            )
        print(label, result["modes"][label], flush=True, file=sys.stderr)
    if args.output:
        args.output.write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2), flush=True)


if __name__ == "__main__":
    main()
