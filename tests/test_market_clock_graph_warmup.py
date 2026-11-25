"""REQ-166: frozen real BBE graphs, synthetic bars, no economic execution.

Fixtures preserve the original definitions, including execution/risk contracts.
Migration below is TEST ONLY, not a supported Study mutation API. Prices are
synthetic; these tests make no historical/performance claims.
"""
from __future__ import annotations

import ast
import asyncio
import copy
import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ati_shared_sdk.common.historical_runtime.stateful_warmup import prime_state_machine_features, supports_paged_state_machine_warmup
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine

CLOCK = {"execution" + suffix: "market" + suffix for suffix in
         ("LocalDate", "BarStartTime", "BarCloseTime", "TimestampEpoch", "BarEndEpoch")}
NY = ZoneInfo("America/New_York")


def source(number):
    return json.loads((Path(__file__).parent / "fixtures" / f"req166_bbe{number}.json").read_text())["definition"]


def expressions(config):
    for key in ("windows", "exports"):
        for name in config.get(key, {}):
            yield config[key], name
    for machine in config["machines"]:
        for transition in machine.get("transitions", []):
            yield transition, "when"
            for name in transition.get("set", {}):
                yield transition["set"], name
            for op in transition.get("storeOps", []):
                for key in ("value", "when"):
                    if key in op:
                        yield op, key


class Rename(ast.NodeTransformer):
    def visit_Name(self, node):
        return ast.copy_location(ast.Name(id=CLOCK.get(node.id, node.id), ctx=node.ctx), node)


def migrated(number):
    original = source(number)
    definition = copy.deepcopy(original)
    for before, node in zip(original["nodes"], definition["nodes"]):
        config = node.get("config", {})
        if node["type"] != "feature.state_machine":
            assert node == before  # risk, signal metadata, execution remain frozen
            continue
        names = {n.id for container, key in expressions(config)
                 for n in ast.walk(ast.parse(container[key], mode="eval")) if isinstance(n, ast.Name)}
        dependencies = {n for n in names if n.startswith("execution")}
        assert dependencies <= CLOCK.keys(), (number, node["nodeId"], dependencies)
        if "executionPositionContext" not in config:
            assert not dependencies
            continue
        assert dependencies  # actually inspect each context-bearing node
        del config["executionPositionContext"]
        config["marketClockContext"] = {"version": "bar_clock.v1", "timezone": "America/New_York"}
        for container, key in expressions(config):
            tree = ast.parse(container[key], mode="eval")
            if any(isinstance(n, ast.Name) and n.id in CLOCK for n in ast.walk(tree)):
                container[key] = ast.unparse(Rename().visit(tree))
    return definition


def market_graph(definition):
    result = copy.deepcopy(definition)
    result["nodes"] = [n for n in result["nodes"] if n["nodeId"] == "features" or n["type"] == "feature.state_machine"]
    ids = {n["nodeId"] for n in result["nodes"]}
    result["edges"] = [e for e in result["edges"] if e["fromNodeId"] in ids and e["toNodeId"] in ids]
    result["outputNodeId"] = result["nodes"][-1]["nodeId"]
    return StrategyStudioWorkflowDefinition.model_validate(result)


def bars():
    """51 observed RTH dates across spring DST, one missing calendar weekday."""
    result = []
    day = date(2026, 2, 2)
    observed = 0
    while observed < 51:
        if day.weekday() < 5 and day != date(2026, 2, 17):
            for offset in range(78):
                stamp = datetime.combine(day, time(9, 30), NY) + timedelta(minutes=5*offset)
                price = 20000 + observed*2 + offset/10
                result.append({"symbol": "MNQ", "timeframe": "5m", "timestamp": stamp.astimezone(UTC).isoformat(),
                               "open": price, "high": price+2, "low": price-2, "close": price+1,
                               "rawClose": price+1, "volume": 100, "is_closed": True})
            observed += 1
        day += timedelta(days=1)
    return result


def output(rows):
    return {"data": {"featureRows": rows, "latest": rows[-1] if rows else None, "rows": len(rows)}, "artifacts": {"bars": rows}}


def test_bbe66_paged_admission_compiles_once_per_machine(monkeypatch):
    from ati_shared_sdk.common.historical_runtime import stateful_warmup
    from ati_shared_sdk.common.strategy_semantics import state_machine
    from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import computation_plan_scope

    original = state_machine.compile_state_machine_config
    graph = StrategyStudioWorkflowDefinition.model_validate(migrated(66))
    compiled = []

    def compile_program(config, **kwargs):
        compiled.append(config)
        return original(config, **kwargs)

    monkeypatch.setattr(state_machine, "compile_state_machine_config", compile_program)
    monkeypatch.setattr(stateful_warmup, "compile_state_machine_config", compile_program)
    data = bars()
    with computation_plan_scope():
        assert supports_paged_state_machine_warmup(graph, boundary_node_id="features", rows=data)
    assert len(compiled) <= 2 * sum(node.type == "feature.state_machine" for node in graph.nodes)
    assert not supports_paged_state_machine_warmup(
        graph, boundary_node_id="features", rows=[*data[:-1], {**data[-1], "symbol": "MES"}],
    )


async def run(engine, graph, rows, checkpoints=None, previous=None):
    result = await engine.run(graph, precomputed_node_outputs={"features": output(rows)},
        variables={"__statefulIncrementalReplay__": True, "stateMachineCheckpoints": checkpoints or {},
                   "stateMachinePreviousRows": previous or {}},
        validate_workflow=False, emit_events=False, trusted_internal_replay=True)
    assert result.status == "completed", result.error
    return result


@pytest.mark.parametrize("number", [65, 66, 68, 69])
def test_real_graph_fifty_observed_days_paged_warmup_checkpoint_and_scored_tail(number):
    async def check():
        definition = migrated(number)
        graph = market_graph(definition)
        data = bars()
        boundary = 50*78
        engine = StrategyStudioWorkflowEngine()
        full = await run(engine, graph, data)
        baseline = {n.node_id: n.output["data"]["featureRows"] for n in full.node_runs}
        regime = baseline["observed_rth_regime"]
        assert not any(r["regimeReady"] for r in regime[:boundary])
        assert regime[boundary]["observedRthDays"] == 50
        assert regime[boundary]["regimeReady"] is True
        assert regime[boundary]["observedPriorRthBars"] == 78
        assert regime[boundary]["observedPriorRthGaps"] == 0
        # The exact original gate, not an ATI-relaxed replacement.
        assert next(n for n in definition["nodes"] if n["nodeId"] == "observed_rth_regime")["config"]["exports"]["regimeReady"] == "machine.ema.variables.n >= 50"
        async def forbidden(*args, **kwargs):
            raise AssertionError("Warmup invoked a source/decision/execution executor")
        warm_engine = StrategyStudioWorkflowEngine()
        for key in warm_engine._executors:
            if key != "feature.state_machine":
                warm_engine._executors[key] = forbidden
        state = await prime_state_machine_features(warm_engine, StrategyStudioWorkflowDefinition.model_validate(definition),
            precomputed_node_outputs={"features": output(data)}, before=data[boundary]["timestamp"], variables={"runtimeMode": "backtest"})
        assert supports_paged_state_machine_warmup(StrategyStudioWorkflowDefinition.model_validate(definition), boundary_node_id="features", rows=data)
        expected_ids = {n.node_id for n in graph.nodes if n.type == "feature.state_machine"}
        assert set(state.checkpoints) == expected_ids
        assert not state.unprimed_nodes
        assert state.previous_rows == {key: rows[boundary-1] for key, rows in baseline.items()}
        # Persisted JSON is the entire restart contract. No account context or
        # synthesized historical positions are supplied at any point.
        state.checkpoints = json.loads(json.dumps(state.checkpoints))
        state.previous_rows = json.loads(json.dumps(state.previous_rows))
        for index, row in enumerate(data[boundary:]):
            part = await run(engine, graph, [row], state.checkpoints, state.previous_rows)
            for node in part.node_runs:
                assert node.output["data"]["latest"] == baseline[node.node_id][boundary+index]
                state.checkpoints[node.node_id] = node.output["artifacts"]["stateMachineCheckpoints"]
                state.previous_rows[node.node_id] = node.output["data"]["latest"]
        for node in full.node_runs:
            assert state.checkpoints[node.node_id] == node.output["artifacts"]["stateMachineCheckpoints"]
        # Different chunk boundaries must not reset session/EMA/Hurst state.
        # Include a boundary inside OR3 and one across the spring DST weekend.
        checkpoints, previous = {}, {}
        start = 0
        for end in [2, 409, 1433, 2457, 3481, len(data)]:
            part = await run(engine, graph, data[start:end], checkpoints, previous)
            for node in part.node_runs:
                emitted = node.output["data"]["featureRows"]
                # Incremental envelopes retain the previous emitted row for
                # downstream prev()/cross operators; it is not a new bar.
                expected = baseline[node.node_id][max(0, start-1):end]
                assert emitted == expected
                checkpoints[node.node_id] = node.output["artifacts"]["stateMachineCheckpoints"]
                previous[node.node_id] = node.output["data"]["latest"]
            checkpoints, previous = json.loads(json.dumps([checkpoints, previous]))
            start = end
        assert checkpoints == state.checkpoints
        last = baseline[graph.output_node_id][boundary:]
        assert [r["marketBarCloseTime"] for r in last if r["exitClock"]] == ["15:55:00"]
        # Previous implementations correctly refuse the original account-bound
        # dependency closure, even when all actual uses happen to be clocks.
        old = await prime_state_machine_features(warm_engine, StrategyStudioWorkflowDefinition.model_validate(source(number)),
            precomputed_node_outputs={"features": output(data[:1])}, before=data[1]["timestamp"], variables={"runtimeMode": "backtest"})
        assert not old.checkpoints
        assert set(old.unprimed_nodes) == expected_ids
    asyncio.run(check())


def isolated(number, node_id):
    definition = migrated(number)
    node = next(n for n in definition["nodes"] if n["nodeId"] == node_id)
    return StrategyStudioWorkflowDefinition.model_validate({"workflowId": "real-node-contract", "name": "Real node contract",
        "nodes": [{"nodeId": "features", "type": "feature.indicator_pack", "title": "Canonical prefix"}, node],
        "edges": [{"fromNodeId": "features", "toNodeId": node_id, "toInputKey": "features", "fromPath": "$"}], "outputNodeId": node_id})


@pytest.mark.parametrize("missing", [None, 0, 1])
def test_original_or3_requires_actual_three_contiguous_opening_bars(missing):
    data = bars()[:5]
    if missing is not None:
        del data[missing]
    result = asyncio.run(run(StrategyStudioWorkflowEngine(), isolated(65, "opening_range"), data))
    rows = result.node_runs[0].output["data"]["featureRows"]
    assert rows[-1]["orReady"] is (missing is None)
    assert not rows[0]["orReady"]


def test_original_observed_gap_accounting_and_daily_signal_consumption():
    async def check():
        data = bars()
        # An actual missing five-minute observation is counted; weekend/calendar
        # dates never become fabricated bars or extra observed RTH days.
        del data[10]
        result = await run(StrategyStudioWorkflowEngine(), isolated(65, "observed_rth_aggregate"), data[:78])
        last = result.node_runs[0].output["data"]["latest"]
        assert last["observedDayReady"] is True
        assert last["observedDayBars"] == 77
        assert last["observedDayGaps"] == 1
        sample = bars()
        sample = sample[:3] + sample[78:80]
        for row in sample:
            row.update(side=1, qualityPass=True)
        result = await run(StrategyStudioWorkflowEngine(), isolated(65, "or_opportunities"), sample)
        rows = result.node_runs[0].output["data"]["featureRows"]
        assert [r["longEntry"] for r in rows] == [True, False, False, True, False]
        assert all(r["qualifiedSignalsToday"] == 1 for r in rows)
    asyncio.run(check())


@pytest.mark.parametrize("number", [65, 66, 68, 69])
def test_migration_changes_only_exact_clock_names_and_context(number):
    original, changed = source(number), migrated(number)
    restored = copy.deepcopy(changed)
    reverse = {new: old for old, new in CLOCK.items()}
    class Undo(ast.NodeTransformer):
        def visit_Name(self, node):
            return ast.copy_location(ast.Name(id=reverse.get(node.id, node.id), ctx=node.ctx), node)
    for old, new in zip(original["nodes"], restored["nodes"]):
        if old["type"] != "feature.state_machine":
            continue
        if "marketClockContext" in new["config"]:
            del new["config"]["marketClockContext"]
            new["config"]["executionPositionContext"] = old["config"]["executionPositionContext"]
        for (a, ak), (b, bk) in zip(expressions(old["config"]), expressions(new["config"])):
            assert ast.dump(ast.parse(a[ak], mode="eval")) == ast.dump(Undo().visit(ast.parse(b[bk], mode="eval")))
            b[bk] = a[ak]
    assert restored == original


@pytest.mark.parametrize("number", [65, 66])
def test_original_35_minute_ee_holding_and_integer_risk_quantity_are_preserved(number):
    # This asserts the economic contract is unchanged; the market-only tests
    # above deliberately do not execute or simulate positions/exit lifecycles.
    definition = migrated(number)
    timeout = [r for r in definition["runtimeSpecs"]["eeSpec"]["rules"] if r["semantic"] == "time_stop.max_holding"]
    assert len(timeout) == 1
    assert timeout[0]["triggerParams"]["maxHoldingSeconds"] == 35*60
    quantities = [r for r in definition["runtimeSpecs"]["riskSpec"]["rules"] if r["ruleType"] == "max_order_quantity"]
    assert quantities[0]["params"]["maxQuantity"] == 1
