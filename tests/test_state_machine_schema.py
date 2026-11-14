from __future__ import annotations

import asyncio

import pytest

from ati_shared_sdk.common.strategy_semantics.state_machine import (
    StateMachineError,
    compile_state_machine_config,
    scan_state_machine,
)
from ati_shared_sdk.common.workflow_runtime.schemas import (
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowEdge,
    StrategyStudioWorkflowNode,
)
from ati_shared_sdk.common.workflow_runtime.builtin_nodes import FeatureStateMachineNode
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
    WorkflowExecutionContext,
)


def _valid_config() -> dict[str, object]:
    return {
        "version": "feature_state_machine.v1",
        "partitionBy": ["symbol"],
        "orderBy": "timestamp",
        "evaluation": {
            "trigger": "bar_close",
            "transitionPolicy": "first_match",
            "assignments": "simultaneous",
            "nullConditionPolicy": "false",
        },
        "machines": [
            {
                "id": "position",
                "initialState": "FLAT",
                "variables": {"entry_price": {"type": "number", "initial": None}},
                "stores": {"levels": {"type": "level_set", "maxItems": 5}},
                "transitions": [
                    {
                        "id": "enter",
                        "from": "FLAT",
                        "to": "LONG",
                        "when": "close > open",
                        "set": {"entry_price": "close"},
                    }
                ],
            }
        ],
        "exports": {"is_long": "machine.position.state == 'LONG'"},
    }


def test_state_machine_node_schema_matches_closed_evaluation_contract() -> None:
    union = FeatureStateMachineNode.DEFINITION.config_schema
    assert len(union["oneOf"]) == 2
    schema = union["oneOf"][0]  # Original DSL contract is unchanged.
    assert union["oneOf"][1]["properties"]["version"]["const"] == "feature_state_machine.registered.v1"
    evaluation = schema["properties"]["evaluation"]

    assert schema["additionalProperties"] is False
    assert evaluation["additionalProperties"] is False
    assert evaluation["required"] == [
        "trigger",
        "transitionPolicy",
        "assignments",
        "nullConditionPolicy",
    ]
    assert evaluation["properties"] == {
        "trigger": {"type": "string", "const": "bar_close"},
        "transitionPolicy": {"type": "string", "const": "first_match"},
        "assignments": {"type": "string", "const": "simultaneous"},
        "nullConditionPolicy": {"type": "string", "const": "false"},
    }


@pytest.mark.parametrize(
    ("mutate", "expected_path"),
    [
        (lambda config: config["machines"][0].update({"states": ["FLAT", "LONG"]}), "config.machines[0].states"),
        (
            lambda config: config["machines"][0]["transitions"][0].update(
                {"actions": [{"op": "emit_long_entry"}]}
            ),
            "config.machines[0].transitions[0].actions",
        ),
    ],
)
def test_state_machine_rejects_unknown_pseudo_dsl_fields(mutate, expected_path: str) -> None:
    config = _valid_config()
    mutate(config)

    with pytest.raises(StateMachineError) as exc_info:
        compile_state_machine_config(config)

    assert exc_info.value.code == "state_machine_unknown_field"
    assert exc_info.value.path == expected_path


def test_state_machine_rejects_bare_parameter_reference() -> None:
    config = _valid_config()
    config["parameters"] = {"threshold": 10}
    config["machines"][0]["transitions"][0]["when"] = "close > threshold"

    with pytest.raises(StateMachineError) as exc_info:
        compile_state_machine_config(config)

    assert exc_info.value.code == "state_machine_parameter_reference_invalid"
    assert exc_info.value.path == "config.machines[0].transitions[0].when"
    assert "parameters.threshold" in str(exc_info.value)


def test_state_machine_rejects_ambiguous_bare_machine_variable_export() -> None:
    config = _valid_config()
    config["exports"] = {"entry_price": "entry_price"}
    from copy import deepcopy
    other = deepcopy(config['machines'][0])
    other['id'] = 'other'
    config['machines'].append(other)

    with pytest.raises(StateMachineError) as exc_info:
        compile_state_machine_config(config)

    assert exc_info.value.code == "state_machine_export_reference_invalid"
    assert exc_info.value.path == "config.exports.entry_price"
    assert "machine.<machineId>.variables" in str(exc_info.value)


def test_workflow_validation_rejects_undeclared_state_machine_feature_reference() -> None:
    config = _valid_config()
    config["machines"][0]["transitions"][0]["when"] = "swing_direction == 'bullish'"
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="invalid-state-machine-feature-reference",
        name="Invalid state machine feature reference",
        nodes=[
            StrategyStudioWorkflowNode(
                nodeId="features",
                type="feature.indicator_pack",
                title="Features",
                config={
                    "version": "indicator_pack.v2",
                    "features": [
                        {
                            "id": "pivots",
                            "type": "pivot_high_low",
                            "params": {"pivLen": 5},
                            "outputs": ["pivotHigh", "pivotLow"],
                        }
                    ],
                },
            ),
            StrategyStudioWorkflowNode(
                nodeId="state",
                type="feature.state_machine",
                title="State",
                config=config,
            ),
        ],
        edges=[
            StrategyStudioWorkflowEdge(
                fromNodeId="features",
                toNodeId="state",
                toInputKey="features",
            )
        ],
        outputNodeId="state",
    )

    issues = StrategyStudioWorkflowEngine().validate(workflow)

    unknown = [issue for issue in issues if issue.code == "state_machine_expression_reference_unknown"]
    assert len(unknown) == 1
    assert "swing_direction" in unknown[0].message
    assert unknown[0].path.endswith("config.machines[0].transitions[0].when")


def test_state_machine_compiles_higher_numeric_priority_first() -> None:
    config = _valid_config()
    transitions = config["machines"][0]["transitions"]
    transitions[0]["priority"] = 10
    transitions.append(
        {
            "id": "specific_enter",
            "from": "FLAT",
            "to": "LONG",
            "priority": 100,
            "when": "close > open and volume > 0",
            "set": {"entry_price": "close"},
        }
    )

    compiled = compile_state_machine_config(config)

    assert [item.transition_id for item in compiled.machines[0].transitions] == [
        "specific_enter",
        "enter",
    ]


def test_state_machine_rejects_broader_transition_that_shadows_specific_transition() -> None:
    config = _valid_config()
    transitions = config["machines"][0]["transitions"]
    transitions[0]["id"] = "track"
    transitions[0]["priority"] = 100
    transitions.append(
        {
            "id": "specific_enter",
            "from": "FLAT",
            "to": "LONG",
            "priority": 10,
            "when": "close > open and volume > 0",
            "set": {"entry_price": "close"},
        }
    )

    with pytest.raises(StateMachineError) as exc_info:
        compile_state_machine_config(config)

    assert exc_info.value.code == "state_machine_shadowed_transition"
    assert exc_info.value.transition_id == "specific_enter"


def test_state_machine_consumes_decimal_string_features_as_numbers() -> None:
    config = _valid_config()
    config["parameters"] = {"alpha": 0.5}
    machine = config["machines"][0]
    machine["variables"] = {"smoothed": {"type": "number", "initial": None}}
    machine["transitions"] = [
        {
            "id": "initialize",
            "from": "FLAT",
            "to": "FLAT",
            "when": "rollingStdDevDecimal > 0 and zScoreDecimal != null",
            "set": {"smoothed": "parameters.alpha * zScoreDecimal"},
        }
    ]
    config["exports"] = {
        "smoothed": "machine.position.variables.smoothed",
        "targetPrice": "rollingMeanDecimal * assetSma",
    }

    result = scan_state_machine(
        [
            {
                "symbol": "SPY",
                "timestamp": "2026-08-21T00:00:00Z",
                "timeframe": "15m",
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 101.0,
                "volume": 1000.0,
                "rollingMeanDecimal": "1.01",
                "rollingStdDevDecimal": "0.25",
                "zScoreDecimal": "1.5",
                "assetSma": 100.0,
            }
        ],
        config,
    )

    assert result.feature_rows[0]["smoothed"] == pytest.approx(0.75)
    assert result.feature_rows[0]["targetPrice"] == pytest.approx(101.0)
    assert result.checkpoints["SPY"]["machines"]["position"]["variables"]["smoothed"] == pytest.approx(0.75)


def test_state_machine_window_can_lag_a_rolling_aggregate() -> None:
    config = _valid_config()
    config["windows"] = {
        "prior_low_3": {"expression": "rolling_min(low, 3)[-1]"},
    }
    config["machines"][0]["transitions"][0]["when"] = "prior_low_3 == 8"
    rows = [
        {
            "symbol": "SPY",
            "timestamp": f"2026-08-21T00:0{index}:00Z",
            "timeframe": "1m",
            "open": 10.0,
            "high": 11.0,
            "low": low,
            "close": 10.5,
            "volume": 1000.0,
        }
        for index, low in enumerate((10.0, 9.0, 8.0, 12.0))
    ]

    compiled = compile_state_machine_config(config)
    result = scan_state_machine(rows, compiled)

    assert compiled.required_lookback == 3
    assert result.feature_rows[-1]["is_long"] is True
    assert [item["transitionId"] for item in result.transition_trace] == ["enter"]


def test_chained_state_machines_consume_only_new_incremental_row() -> None:
    config = _valid_config()
    first = StrategyStudioWorkflowNode(
        nodeId="first-state",
        type="feature.state_machine",
        title="First state",
        config=config,
    )
    second = StrategyStudioWorkflowNode(
        nodeId="second-state",
        type="feature.state_machine",
        title="Second state",
        config=config,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="incremental-state-chain",
        name="Incremental state chain",
        nodes=[first, second],
        edges=[],
        outputNodeId=second.node_id,
    )
    engine = StrategyStudioWorkflowEngine()
    checkpoints: dict[str, object] = {}
    previous_rows: dict[str, object] = {}

    async def advance(row: dict[str, object]) -> tuple[dict[str, object], dict[str, object]]:
        context = WorkflowExecutionContext(
            workflow=workflow,
            inputs={},
            variables={
                "__statefulIncrementalReplay__": True,
                "stateMachineCheckpoints": checkpoints,
                "stateMachinePreviousRows": previous_rows,
            },
        )
        first_output = await engine._execute_feature_state_machine(
            first,
            {"features": {"data": {"featureRows": [row]}}},
            context,
        )
        second_output = await engine._execute_feature_state_machine(
            second,
            {"features": first_output},
            context,
        )
        for node, output in ((first, first_output), (second, second_output)):
            checkpoints[node.node_id] = output["artifacts"]["stateMachineCheckpoints"]
            previous_rows[node.node_id] = output["data"]["latest"]
        return first_output, second_output

    first_outputs = asyncio.run(
        advance(
            {
                "symbol": "SPY",
                "timestamp": "2026-08-21T00:00:00Z",
                "timeframe": "15m",
                "open": 100.0,
                "high": 102.0,
                "low": 99.0,
                "close": 101.0,
                "volume": 1000.0,
            }
        )
    )
    second_outputs = asyncio.run(
        advance(
            {
                "symbol": "SPY",
                "timestamp": "2026-08-21T00:15:00Z",
                "timeframe": "15m",
                "open": 101.0,
                "high": 103.0,
                "low": 100.0,
                "close": 102.0,
                "volume": 1200.0,
            }
        )
    )

    assert first_outputs[0]["meta"]["incrementalReplayContextRows"] == 0
    assert first_outputs[1]["stats"]["processedRows"] == 1
    assert second_outputs[0]["meta"]["incrementalReplayContextRows"] == 1
    assert second_outputs[1]["meta"]["incrementalReplayContextRows"] == 1
    assert second_outputs[1]["stats"]["processedRows"] == 1
    assert len(second_outputs[1]["data"]["featureRows"]) == 2


def test_state_machine_allows_carried_context_only_at_chunk_boundary() -> None:
    config = _valid_config()
    node = StrategyStudioWorkflowNode(
        nodeId="state",
        type="feature.state_machine",
        title="State",
        config=config,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="chunk-boundary-state",
        name="Chunk boundary state",
        nodes=[node],
        edges=[],
        outputNodeId=node.node_id,
    )
    carried = {
        "symbol": "MNQ",
        "timestamp": "2026-08-21T00:00:00Z",
        "timeframe": "1h",
        "open": 100.0,
        "high": 102.0,
        "low": 99.0,
        "close": 101.0,
        "volume": 1000.0,
    }
    context = WorkflowExecutionContext(
        workflow=workflow,
        inputs={},
        variables={
            "__statefulIncrementalReplay__": True,
            "stateMachineCheckpoints": {node.node_id: {"MNQ": {}}},
            "stateMachinePreviousRows": {node.node_id: carried},
        },
    )
    output = asyncio.run(
        StrategyStudioWorkflowEngine()._execute_feature_state_machine(
            node,
            {
                "features": {
                    "data": {"featureRows": [carried]},
                    "meta": {"incrementalReplayContextRows": 1},
                }
            },
            context,
        )
    )

    assert output["data"]["featureRows"] == [carried]
    assert output["stats"]["processedRows"] == 0
    assert output["meta"]["incrementalReplayContextRows"] == 1


def test_state_machine_boundary_uses_carried_row_when_previous_row_map_is_missing() -> None:
    config = _valid_config()
    node = StrategyStudioWorkflowNode(
        nodeId="state",
        type="feature.state_machine",
        title="State",
        config=config,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="chunk-boundary-checkpoint-only",
        name="Chunk boundary checkpoint only",
        nodes=[node],
        edges=[],
        outputNodeId=node.node_id,
    )
    carried = {
        "symbol": "MNQ",
        "timestamp": "2026-08-21T00:00:00Z",
        "timeframe": "1h",
        "open": 100.0,
        "high": 102.0,
        "low": 99.0,
        "close": 101.0,
        "volume": 1000.0,
    }
    context = WorkflowExecutionContext(
        workflow=workflow,
        inputs={},
        variables={
            "__statefulIncrementalReplay__": True,
            "stateMachineCheckpoints": {node.node_id: {}},
        },
    )
    output = asyncio.run(
        StrategyStudioWorkflowEngine()._execute_feature_state_machine(
            node,
            {
                "features": {
                    "data": {"featureRows": [carried]},
                    "meta": {"incrementalReplayContextRows": 1},
                }
            },
            context,
        )
    )

    assert output["data"]["featureRows"] == [carried]
    assert output["stats"]["processedRows"] == 0


def test_state_machine_accepts_direct_feature_payload_from_data_edge() -> None:
    config = _valid_config()
    node = StrategyStudioWorkflowNode(
        nodeId="state",
        type="feature.state_machine",
        title="State",
        config=config,
    )
    workflow = StrategyStudioWorkflowDefinition(
        workflowId="direct-feature-payload",
        name="Direct feature payload",
        nodes=[node],
        edges=[],
        outputNodeId=node.node_id,
    )
    row = {
        "symbol": "MNQ",
        "timestamp": "2026-08-21T00:00:00Z",
        "timeframe": "1h",
        "open": 100.0,
        "high": 102.0,
        "low": 99.0,
        "close": 101.0,
        "volume": 1000.0,
    }
    context = WorkflowExecutionContext(workflow=workflow, inputs={}, variables={})
    output = asyncio.run(
        StrategyStudioWorkflowEngine()._execute_feature_state_machine(
            node,
            {"features": {"latest": row, "featureRows": [row], "rows": 1}},
            context,
        )
    )

    assert output["data"]["featureRows"][0].items() >= row.items()
    assert output["stats"]["processedRows"] == 1
