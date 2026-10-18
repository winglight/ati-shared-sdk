"""Historical event selections are causal and require their complete prefix."""
from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.strategy_semantics.state_machine import (
    compile_state_machine_config,
    scan_state_machine,
)
from ati_shared_sdk.common.strategy_semantics.window_dsl import (
    WindowDslError,
    compile_expression,
    compile_window_program,
    evaluate_window_program,
    expression_requires_unbounded_history,
)


def _rows(count=12, matches=(0, 3, 6)):
    origin = datetime(2026, 1, 1, tzinfo=UTC)
    return [
        {
            "symbol": "SYNTHETIC", "timestamp": (origin + timedelta(minutes=i)).isoformat(),
            "timeframe": "1m", "open": i + 1, "high": i + 2, "low": i,
            "close": i + 1, "volume": 1, "flag": i in matches,
        }
        for i in range(count)
    ]


def _config(windows=None, exports=None):
    return {
        "version": "feature_state_machine.v1", "partitionBy": ["symbol"],
        "orderBy": "timestamp", "windows": windows or {}, "exports": exports or {},
        "machines": [{"id": "test", "initialState": "TRACK", "variables": {}, "transitions": []}],
    }


def _chunks(rows, compiled, boundaries=(1, 4, 5, 8)):
    outputs, traces, checkpoint, start = [], [], None, 0
    for end in (*boundaries, len(rows)):
        if end <= start or end > len(rows):
            continue
        result = scan_state_machine(rows[start:end], compiled, checkpoints=checkpoint)
        outputs.extend(result.feature_rows)
        traces.extend(result.transition_trace)
        checkpoint = json.loads(json.dumps(result.checkpoints))
        start = end
    return outputs, traces, checkpoint


@pytest.mark.parametrize("occurrence, expected", [(1, [1, 2, 3, 4, 5, 6]), (2, [1, 1, 2, 2, 3, 3])])
def test_literal_positive_occurrence_is_historical_even_when_outputs_form_a_cycle(occurrence, expected):
    windows = {"a": f"value_when(flag, b, {occurrence})", "b": "a + 1 if a != None else 1"}
    rows = _rows(6, matches=range(6))
    for mapping in (windows, dict(reversed(list(windows.items())))):
        program = compile_window_program(mapping)
        assert list(program.outputs) == ["a", "b"]
        assert program.requires_unbounded_history
        assert program.requires_full_history
        assert [row["b"] for row in evaluate_window_program(rows, program)] == expected


def test_sparse_positive_occurrence_self_reference_survives_json_checkpoint_boundaries():
    windows = {"a": "1 if value_when(flag, a, 1) == None else value_when(flag, a, 1) + 1"}
    rows = _rows(8)
    before = copy.deepcopy(rows)
    compiled = compile_state_machine_config(_config(windows, {"result": "a"}))
    full = scan_state_machine(rows, compiled)
    assert compiled.requires_unbounded_history
    assert [row["result"] for row in full.feature_rows] == [1, 1, 1, 2, 2, 2, 3, 3]
    outputs, traces, checkpoint = _chunks(rows, compiled)
    assert outputs == full.feature_rows
    assert traces == full.transition_trace
    assert checkpoint == json.loads(json.dumps(full.checkpoints))
    assert rows == before


def test_sparse_mutual_historical_cycle_has_order_independent_batch_and_incremental_results():
    windows = {"a": "value_when(flag, b, 1)", "b": "a + 1 if a != None else 1"}
    expected = None
    for mapping in (windows, dict(reversed(list(windows.items())))):
        compiled = compile_state_machine_config(_config(mapping, {"result": "b"}))
        full = scan_state_machine(_rows(), compiled)
        if expected is None:
            expected = full.feature_rows
        assert full.feature_rows == expected
        outputs, traces, checkpoint = _chunks(_rows(), compiled)
        assert outputs == full.feature_rows
        assert traces == full.transition_trace
        assert checkpoint == json.loads(json.dumps(full.checkpoints))


@pytest.mark.parametrize("source", [
    "value_when(flag, a)", "value_when(flag, a, 0)", "value_when(flag, a, parameters.occurrence)",
])
def test_default_zero_and_dynamic_occurrences_retain_possible_current_value_dependency(source):
    with pytest.raises(WindowDslError) as error:
        compile_window_program({"a": source})
    assert error.value.code == "window_dependency_cycle"


@pytest.mark.parametrize("windows", [
    {"a": "value_when(b, close, 1)", "b": "a > 0"},
    {"a": "value_when(flag, close, b)", "b": "a + 1"},
    {"a": "value_when(a, close, 1)"},
])
def test_condition_and_occurrence_dependencies_remain_current(windows):
    with pytest.raises(WindowDslError) as error:
        compile_window_program(windows)
    assert error.value.code == "window_dependency_cycle"


@pytest.mark.parametrize("source", [
    "value_when(flag, rolling_sum(b, 2, 1), 2)",
    "shift(value_when(b > 0, b, 1), 1)",
    "value_when(flag, b[-1], 1)",
])
def test_nested_historical_selection_and_offsets_remain_causal(source):
    compiled = compile_state_machine_config(_config(
        {"a": source, "b": "a + 1 if a != None else 1"}, {"result": "b"},
    ))
    rows = _rows(12, matches=range(12))
    full = scan_state_machine(rows, compiled)
    outputs, traces, checkpoint = _chunks(rows, compiled)
    assert outputs == full.feature_rows
    assert traces == full.transition_trace
    assert checkpoint == json.loads(json.dumps(full.checkpoints))
    for end in (1, 4, 7, 10):
        assert scan_state_machine(rows[:end], compiled).feature_rows == full.feature_rows[:end]


@pytest.mark.parametrize("source, expected", [
    ("value_when(flag, close, 1)", [None, None, None, 1, 1, 1, 4, 4, 4, 4, 4, 4]),
    ("value_when(flag, close)", [1, 1, 1, 4, 4, 4, 7, 7, 7, 7, 7, 7]),
    ("bars_since(flag)", [0, 1, 2, 0, 1, 2, 0, 1, 2, 3, 4, 5]),
    ("cumulative_count(flag)", [1, 1, 1, 2, 2, 2, 3, 3, 3, 3, 3, 3]),
])
def test_all_prefix_search_functions_have_exact_sparse_batch_checkpoint_parity(source, expected):
    compiled = compile_state_machine_config(_config({"answer": source}, {"result": "answer"}))
    assert compiled.windows.requires_unbounded_history
    assert not compiled.requires_unbounded_history
    full = scan_state_machine(_rows(), compiled)
    assert [row["result"] for row in full.feature_rows] == expected
    outputs, traces, checkpoint = _chunks(_rows(), compiled)
    assert outputs == full.feature_rows
    assert traces == full.transition_trace
    assert checkpoint == json.loads(json.dumps(full.checkpoints))


@pytest.mark.parametrize("scope", ["when", "assignment", "export", "store_value", "store_when"])
def test_prefix_search_history_is_kept_for_every_state_machine_expression_scope(scope):
    config = _config(exports={"result": "machine.test.variables.saved"})
    machine = config["machines"][0]
    machine["variables"] = {"saved": {"type": "number", "initial": None}}
    machine["stores"] = {"samples": {"type": "level_set", "maxItems": 20}}
    transition = {"id": "advance", "from": "*", "to": "TRACK", "when": "True", "set": {"saved": "close"}}
    machine["transitions"] = [transition]
    source = "value_when(flag, close, 1)"
    if scope == "when":
        transition["when"] = f"{source} > 0"
    elif scope == "assignment":
        transition["set"] = {"saved": source}
    elif scope == "export":
        config["exports"]["past_match"] = source
    elif scope == "store_value":
        transition["storeOps"] = [{"store": "samples", "op": "insert", "value": f"{{'value': {source}}}"}]
    else:
        transition["storeOps"] = [
            {"store": "samples", "op": "insert", "value": "{'value': close}"},
            {"store": "samples", "op": "mark", "when": f"item.value <= {source}", "mark": "old"},
        ]
    compiled = compile_state_machine_config(config)
    assert not compiled.windows.requires_unbounded_history
    assert compiled.requires_unbounded_history
    full = scan_state_machine(_rows(), compiled)
    outputs, traces, checkpoint = _chunks(_rows(), compiled)
    assert outputs == full.feature_rows
    assert traces == full.transition_trace
    assert checkpoint == json.loads(json.dumps(full.checkpoints))


def test_fixed_lag_recurrence_does_not_start_retaining_an_unbounded_prefix():
    program = compile_window_program({"a": "1 if a[-1] == None else a[-1] + 1"})
    assert program.requires_full_history
    assert not program.requires_unbounded_history
    compiled = compile_state_machine_config(_config({"a": "1 if a[-1] == None else a[-1] + 1"}))
    assert not compiled.requires_unbounded_history
    full = scan_state_machine(_rows(), compiled)
    outputs, _, checkpoint = _chunks(_rows(), compiled)
    assert outputs == full.feature_rows
    assert checkpoint == json.loads(json.dumps(full.checkpoints))
    # The history codec may change its representation; the requirement is a
    # constant number of retained rows, not a particular serialized container.
    assert len(full.checkpoints["SYNTHETIC"]["historyRows"]) == compiled.required_lookback


def test_unbounded_detection_uses_function_calls_not_names():
    assert expression_requires_unbounded_history(compile_expression("shift(value_when(flag, close, 1), 2)"))
    assert not expression_requires_unbounded_history(compile_expression("value_when + 1"))
    assert not expression_requires_unbounded_history(compile_expression("rolling_sum(close, 4)"))


def test_positive_occurrence_still_orders_its_current_condition_producer_first():
    program = compile_window_program({
        "a": "value_when(condition, b, 1)", "b": "a + 1 if a != None else 1",
        "condition": "close > 0",
    })
    assert list(program.outputs) == ["condition", "a", "b"]
    assert [row["b"] for row in evaluate_window_program(_rows(6), program)] == [1, 2, 3, 4, 5, 6]


def test_dynamic_occurrence_without_a_dependency_cycle_has_exact_checkpoint_history():
    config = _config({"answer": "value_when(flag, close, parameters.occurrence)"}, {"result": "answer"})
    config["parameters"] = {"occurrence": 1}
    compiled = compile_state_machine_config(config)
    full = scan_state_machine(_rows(), compiled)
    assert compiled.requires_unbounded_history
    outputs, traces, checkpoint = _chunks(_rows(), compiled)
    assert outputs == full.feature_rows
    assert traces == full.transition_trace
    assert checkpoint == json.loads(json.dumps(full.checkpoints))
