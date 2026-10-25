"""Exact continuation of the unchanged saved Noise Band graph."""

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import (
    FeatureCheckpointReplay,
    supports_native_computation_replay,
    supports_noise_feature_graph_replay,
)


def graph():
    return StrategyStudioWorkflowDefinition.model_validate_json(
        (Path(__file__).parent / "fixtures/jilly_noise_band.json").read_text()
    )


def source_rows(days=25):
    rows = []
    day = datetime(2025, 2, 17, 9, 30, tzinfo=ZoneInfo("America/New_York"))
    for index in range(days):
        while day.weekday() >= 5:
            day += timedelta(days=1)
        for i in range(79):
            price = 6000 + 3 * index + math.sin(i / 9 + index) * (10 + index % 7)
            stamp = (day + timedelta(minutes=i * 5)).astimezone(UTC)
            rows.append(
                dict(
                    symbol="MES",
                    timeframe="5m",
                    timestamp=stamp.isoformat(),
                    open=6000 + 3 * index,
                    close=price,
                    high=max(price, 6000 + 3 * index) + 2,
                    low=min(price, 6000 + 3 * index) - 2,
                    volume=100 + i,
                    is_closed=True,
                )
            )
        day += timedelta(days=1)
    return rows


def inputs(rows):
    return {"bars": rows, "market_source": {"bars": rows}}


VARIABLES = {
    "symbol": "MES",
    "timeframe": "5m",
    "runtimeMode": "backtest",
    "timezone": "America/New_York",
    "__replayIntervalSeconds__": 300,
}


@pytest.mark.asyncio
async def test_saved_graph_features_signals_and_checkpoints_match_arbitrary_pages():
    w = graph()
    rows = source_rows()
    engine = StrategyStudioWorkflowEngine()
    assert supports_noise_feature_graph_replay(w) and supports_native_computation_replay(w)
    expected = await engine.run(w, inputs=inputs(rows), variables=VARIABLES)
    assert expected.status == "completed", expected.error
    expected_features = next(
        n.output["data"]["featureRows"]
        for n in expected.node_runs
        if n.node_id == "strategy_features"
    )
    continuation = FeatureCheckpointReplay(w, {"source": "immutable-fixture"})
    states = {}
    actual = []
    signal_rows = []
    for a, b in zip([0, 1, 77, 80, 1101, 1500], [1, 77, 80, 1101, 1500, len(rows)]):
        result = await continuation.run(
            engine,
            w,
            inputs=inputs(rows[a:b]),
            variables=VARIABLES,
            primary_bars=rows[a:b],
            source_identity=continuation.source_identity,
            trusted_internal_replay=True,
            computation_replay_states=states,
            emit_events=False,
        )
        assert result.status == "completed", result.error
        fresh = {r["timestamp"] for r in rows[a:b]}
        features = next(
            n.output["data"]["featureRows"]
            for n in result.node_runs
            if n.node_id == "strategy_features"
        )
        actual.extend(r for r in features if r["timestamp"] in fresh)
        signal_rows.extend(r for r in result.output["data"]["signals"] if r["timestamp"] in fresh)
        saved = continuation.export_state(states)
        replacement = FeatureCheckpointReplay(w, continuation.source_identity)
        states = replacement.restore_state(json.loads(json.dumps(saved)))
        continuation = replacement
    assert actual == expected_features
    assert signal_rows == expected.output["data"]["signals"]
    noise = states["strategy_features"]["kernels"]["noise_band"]
    assert all(len(values) <= 14 for values in noise["history"].values())
    assert states["strategy_features"]["count"] == len(rows)


@pytest.mark.asyncio
async def test_downstream_failure_does_not_commit_upstream_state():
    w = graph()
    rows = source_rows(2)
    engine = StrategyStudioWorkflowEngine()
    replay = FeatureCheckpointReplay(w)
    states = {}
    original = engine.run

    async def fail(workflow, **kwargs):
        result = await original(workflow, **kwargs)
        if workflow.output_node_id == w.output_node_id:
            result.status = "failed"
        return result

    engine.run = fail
    result = await replay.run(
        engine,
        w,
        inputs=inputs(rows),
        variables=VARIABLES,
        primary_bars=rows,
        trusted_internal_replay=True,
        computation_replay_states=states,
    )
    assert result.status == "failed"
    assert states == {} and replay.checkpoints == {} and replay.owner is None
    engine.run = original
    result = await replay.run(
        engine,
        w,
        inputs=inputs(rows),
        variables=VARIABLES,
        primary_bars=rows,
        trusted_internal_replay=True,
        computation_replay_states=states,
    )
    assert result.status == "completed", result.error
    assert states["strategy_features"]["count"] == len(rows)


@pytest.mark.asyncio
async def test_saved_graph_future_prices_do_not_change_causal_prefix():
    w = graph()
    rows = source_rows()
    cutoff = 17 * 79 + 37
    changed = [dict(row) for row in rows]
    for row in changed[cutoff:]:
        row.update(open=100000, close=100001, high=100002, low=99999)
    engine = StrategyStudioWorkflowEngine()
    prefix = await engine.run(w, inputs=inputs(rows[:cutoff]), variables=VARIABLES)
    future = await engine.run(w, inputs=inputs(changed), variables=VARIABLES)
    assert prefix.status == future.status == "completed"
    expected = next(n.output["data"]["featureRows"] for n in prefix.node_runs
                    if n.node_id == "strategy_features")
    actual = next(n.output["data"]["featureRows"] for n in future.node_runs
                  if n.node_id == "strategy_features")
    assert actual[:cutoff] == expected


@pytest.mark.parametrize("change", ["join", "condition", "kernel", "mode", "disabled"])
def test_unproven_graphs_keep_full_history_path(change):
    w = graph()
    if change == "join":
        next(n for n in w.nodes if n.type == "feature.row_merge").config["missingRowPolicy"] = (
            "drop"
        )
    elif change == "condition":
        w.edges[0].when = {"expression": "true"}
    elif change == "kernel":
        next(n for n in w.nodes if n.node_id == "strategy_features").config["computations"][0][
            "implementation"
        ]["name"] = "unknown"
    elif change == "mode":
        w.workflow_config.evaluation_mode = "stateful_bar"
    else:
        w.nodes[0].enabled = False
    assert not supports_noise_feature_graph_replay(w)
