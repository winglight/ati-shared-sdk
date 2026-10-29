"""Canonical market-only machine/transform/machine warmup regression (BBE-71)."""
import copy
from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.historical_runtime import stateful_warmup as warmup
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def machine(alias):
    return {"version": "feature_state_machine.v1", "partitionBy": ["symbol"], "orderBy": "timestamp",
            "evaluation": {"trigger": "bar_close", "transitionPolicy": "first_match", "assignments": "simultaneous", "nullConditionPolicy": "false"},
            "machines": [{"id": "counter", "initialState": "TRACK", "variables": {"n": {"type": "number", "initial": 0}},
                          "transitions": [{"id": "tick", "from": "*", "to": "TRACK", "when": "true", "set": {"n": "n+1"}}]}],
            "exports": {alias: "machine.counter.variables.n"}}


def workflow():
    def computation(name, ref, length):
        return {"id": name, "kind": "indicator", "implementation": {"name": name, "version": "1.0.0"},
                "inputs": {"source": {"type": "series", "ref": ref}}, "parameters": {"length": length},
                "condition": {"type": "always"}, "outputs": {"value": name}}
    return StrategyStudioWorkflowDefinition.model_validate({
        "workflowId": "mixed-warmup", "name": "Mixed warmup", "workflowConfig": {"evaluationMode": "stateful_bar", "stateful": True},
        "executionProfile": {"symbol": "QQQ", "timeframe": "5m"},
        "nodes": [{"nodeId": "bars", "type": "source.market_bars", "title": "Bars", "config": {"symbol": "QQQ", "timeframe": "5m"}},
                  {"nodeId": "boundary", "type": "feature.indicator_pack", "title": "Boundary", "config": {}},
                  {"nodeId": "upper", "type": "feature.state_machine", "title": "Upper", "config": machine("ci")},
                  {"nodeId": "lines", "type": "feature.computation_transform", "title": "Lines", "config": {"version": "computation_transform.v1", "computations": [computation("ema", "source.ci", 21), computation("sma", "feature.ema", 4)]}},
                  {"nodeId": "lower", "type": "feature.state_machine", "title": "Lower", "config": machine("ticks")}],
        "edges": [{"fromNodeId": a, "toNodeId": b, "toInputKey": "bars" if b == "boundary" else "features", "fromPath": "$"}
                  for a, b in [("bars", "boundary"), ("boundary", "upper"), ("upper", "lines"), ("lines", "lower")]],
        "outputNodeId": "lower"})


def rows(count=35):
    start = datetime(2026, 1, 2, 14, 30, tzinfo=UTC)
    return [{"symbol": "QQQ", "timeframe": "5m", "timestamp": start + timedelta(minutes=5*i),
             "open": 100+i, "high": 101+i, "low": 99+i, "close": 100 + i, "volume": 100, "is_closed": True} for i in range(count)]


def frame(data):
    return {"type": "feature_set", "data": {"featureRows": data, "latest": data[-1] if data else None, "rows": len(data)}, "meta": {}}


async def prime(w, data, before, initial=None):
    return await warmup.prime_state_machine_features(StrategyStudioWorkflowEngine(), w,
        precomputed_node_outputs={"boundary": frame(data)}, before=before, initial_state=initial)


@pytest.mark.asyncio
async def test_mixed_whole_paged_and_checkpoint_continuation_match(monkeypatch):
    w, data = workflow(), rows()
    before = data[-1]["timestamp"] + timedelta(minutes=5)
    engine = StrategyStudioWorkflowEngine()
    value = frame(data)
    for node in w.nodes[2:]:
        result = await engine.debug_node(node_type=node.type, config=node.config, resolved_inputs={"features": value})
        assert result.status == "completed", result.error
        value = result.output
    monkeypatch.setattr(warmup, "_WARMUP_PAGE_ROWS", 1000)
    whole = await prime(w, data, before)
    monkeypatch.setattr(warmup, "_WARMUP_PAGE_ROWS", 3)
    paged = await prime(w, data, before)
    prefix = await prime(w, data[:13], before)
    frozen = copy.deepcopy(prefix)
    continued = await prime(w, data[13:], before, prefix)
    assert prefix == frozen
    assert whole == paged == continued
    assert whole.previous_rows["lower"] == value["data"]["latest"]
    assert whole.previous_rows["lower"]["ticks"] == len(data)
    assert set(whole.checkpoints) == {"upper", "lower"}
    assert set(whole.computation_replay_states) == {"lines"}
    diagnostics = whole.diagnostics()
    assert {key: diagnostics[key] for key in ("policy", "primedNodes", "unprimedDependencyNodes", "noHistoryNodes")} == {"policy": "market_feature_prefix.v1", "primedNodes": ["lower", "upper"], "unprimedDependencyNodes": [], "noHistoryNodes": []}
    assert {item["nodeId"]: item["rowCount"] for item in diagnostics["prefixNodes"]} == {"upper": len(data), "lower": len(data)}
    assert not diagnostics["prefixNodesTruncated"]


@pytest.mark.asyncio
async def test_causal_scoring_boundary_filters_closed_available_and_future(monkeypatch):
    w, data = workflow(), rows(10)
    before = data[7]["timestamp"]
    data[3]["availableAt"] = before + timedelta(seconds=1)
    data[4]["is_closed"] = False
    data[5]["availableAt"] = before
    expected = [row for i, row in enumerate(data) if i in (0, 1, 2, 5, 6)]
    monkeypatch.setattr(warmup, "_WARMUP_PAGE_ROWS", 2)
    actual = await prime(w, data, before)
    canonical = await prime(w, expected, before)
    assert actual == canonical
    assert actual.previous_rows["lower"]["ticks"] == 5
    assert datetime.fromisoformat(actual.previous_rows["lower"]["timestamp"]) < before


@pytest.mark.asyncio
async def test_position_dependent_branch_never_primed():
    w, data = workflow(), rows()
    w.nodes[-1].config["executionPositionContext"] = "native_flat_pending.v1"
    result = await prime(w, data, data[-1]["timestamp"])
    assert set(result.checkpoints) == {"upper"}
    assert set(result.computation_replay_states) == {"lines"}
    assert result.unprimed_nodes == ["lower"]


@pytest.mark.asyncio
async def test_partial_native_checkpoint_fails_closed():
    w, data = workflow(), rows()
    before = data[-1]["timestamp"] + timedelta(minutes=5)
    initial = await prime(w, data[:10], before)
    initial.computation_replay_states.clear()
    with pytest.raises(ValueError, match="complete eligible closure"):
        await prime(w, data[10:], before, initial)


@pytest.mark.asyncio
async def test_mixed_multi_partition_fails_before_incorrect_batch_fallback():
    w, data = workflow(), rows()
    data[-1]["symbol"] = "SPY"
    with pytest.raises(ValueError, match="pageable single-boundary closure"):
        await prime(w, data, data[-1]["timestamp"] + timedelta(minutes=5))


@pytest.mark.asyncio
async def test_unsupported_transform_does_not_silently_prime_only_upper():
    w, data = workflow(), rows()
    w.nodes[3].config["computations"][1]["implementation"]["version"] = "99.0.0"
    with pytest.raises(ValueError, match="native computation replay for mixed dependencies"):
        await prime(w, data, data[-1]["timestamp"])


@pytest.mark.asyncio
async def test_no_history_does_not_create_cold_kernel_checkpoint():
    w, data = workflow(), rows()
    result = await prime(w, data, data[0]["timestamp"])
    assert result.checkpoints == result.previous_rows == result.computation_replay_states == {}
    assert result.no_history_nodes == ["lower", "upper"]


@pytest.mark.asyncio
@pytest.mark.parametrize('position_consumer', [False, True])
async def test_market_transform_tail_is_primed_and_matches_every_scored_value(position_consumer):
    w, data = workflow(), rows(35)
    if position_consumer:
        w.nodes[-1].config['executionPositionContext'] = 'native_flat_pending.v1'
    else:
        w.nodes = w.nodes[:-1]
        w.edges = w.edges[:-1]
        w.output_node_id = 'lines'
    before = data[20]['timestamp']
    state = await prime(w, data, before)
    assert set(state.checkpoints) == {'upper'}
    assert set(state.computation_replay_states) == {'lines'}
    assert state.unprimed_nodes == (['lower'] if position_consumer else [])

    # Only verify the market closure here: position consumers require their
    # genuine scored execution-owner snapshot, never a synthesized warmup one.
    market = w.model_copy(deep=True)
    market.nodes = [n for n in market.nodes if n.node_id not in {'lower', 'bars'}]
    market.edges = [e for e in market.edges if e.to_node_id != 'lower' and e.from_node_id != 'bars']
    market.output_node_id = 'lines'
    engine = StrategyStudioWorkflowEngine()
    reference = await engine.run(market, precomputed_node_outputs={'boundary': frame(data)},
                                 validate_workflow=False, emit_events=False, trusted_internal_replay=True)
    assert reference.status == 'completed', reference.error
    expected = next(n.output['data']['featureRows'] for n in reference.node_runs if n.node_id == 'lines')
    actual = []
    for row in data[20:]:
        result = await engine.run(market, precomputed_node_outputs={'boundary': frame([row])},
            variables={'__statefulIncrementalReplay__': True, 'stateMachineCheckpoints': state.checkpoints,
                       'stateMachinePreviousRows': state.previous_rows},
            computation_replay_states=state.computation_replay_states,
            validate_workflow=False, emit_events=False, trusted_internal_replay=True)
        assert result.status == 'completed', result.error
        for node in result.node_runs:
            if node.node_id == 'upper':
                state.checkpoints['upper'] = node.output['artifacts']['stateMachineCheckpoints']
                state.previous_rows['upper'] = node.output['data']['latest']
            elif node.node_id == 'lines':
                actual.append(node.output['data']['latest'])
    assert actual == expected[20:]


@pytest.mark.asyncio
async def test_transform_only_closure_before_position_owner_has_native_checkpoint():
    w, data = workflow(), rows(35)
    w.nodes = [n for n in w.nodes if n.node_id != 'upper']
    w.edges = [e for e in w.edges if e.to_node_id != 'upper']
    next(e for e in w.edges if e.to_node_id == 'lines').from_node_id = 'boundary'
    w.nodes[-1].config['executionPositionContext'] = 'native_flat_pending.v1'
    for index, row in enumerate(data):
        row['ci'] = index
    before = data[-1]['timestamp'] + timedelta(minutes=5)
    full = await prime(w, data, before)
    prefix = await prime(w, data[:13], before)
    resumed = await prime(w, data[13:], before, prefix)
    assert full == resumed
    assert full.checkpoints == full.previous_rows == {}
    assert full.computation_replay_states['lines']['count'] == 35
    assert full.unprimed_nodes == ['lower']
    changed = copy.deepcopy(data[13:])
    for row in changed:
        row['symbol'] = 'SPY'
    with pytest.raises(ValueError, match='single matching partition'):
        await prime(w, changed, before, prefix)


@pytest.mark.asyncio
async def test_unsupported_market_transform_tail_fails_closed():
    w, data = workflow(), rows()
    w.nodes = w.nodes[:-1]
    w.edges = w.edges[:-1]
    w.output_node_id = 'lines'
    w.nodes[-1].config['computations'][1]['implementation']['version'] = '99.0.0'
    with pytest.raises(ValueError, match='native computation replay for mixed dependencies'):
        await prime(w, data, data[-1]['timestamp'])

