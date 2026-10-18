"""Window declaration order is not strategy semantics.

The score fixture is the original published score node, reduced to that node's
configuration. All feature rows below are synthetic causal inputs; there is no
market-performance inference and no change to the strategy's formula.
"""
from __future__ import annotations

import copy
import hashlib
import itertools
import json
from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.strategy_semantics import window_dsl
from ati_shared_sdk.common.strategy_semantics.state_machine import (
    StateMachineError,
    compile_state_machine_config,
    scan_state_machine,
)
from ati_shared_sdk.common.strategy_semantics.window_dsl import (
    WindowDslError,
    compile_expression,
    compile_window_program,
    evaluate_window_program,
)


_SCORE_CONFIG = {'version': 'feature_state_machine.v1',
 'partitionBy': ['symbol'],
 'orderBy': 'timestamp',
 'evaluation': {'trigger': 'bar_close',
                'transitionPolicy': 'first_match',
                'assignments': 'simultaneous',
                'nullConditionPolicy': 'false'},
 'windows': {'dailyMean': '((cashClose0+cashClose1+cashClose2+cashClose3+cashClose4+cashClose5+cashClose6+cashClose7+cashClose8+cashClose9+cashClose10+cashClose11+cashClose12+cashClose13+cashClose14+cashClose15+cashClose16+cashClose17+cashClose18+cashClose19+cashClose20+cashClose21+cashClose22+cashClose23+cashClose24+cashClose25+cashClose26+cashClose27+cashClose28+cashClose29)/30) '
                          'if (completedCashSessions >= 30) else None',
             'variancePart0': '(((cashClose0-dailyMean)**2+(cashClose1-dailyMean)**2+(cashClose2-dailyMean)**2+(cashClose3-dailyMean)**2+(cashClose4-dailyMean)**2+(cashClose5-dailyMean)**2+(cashClose6-dailyMean)**2+(cashClose7-dailyMean)**2+(cashClose8-dailyMean)**2+(cashClose9-dailyMean)**2)) '
                              'if (dailyMean > 0) else None',
             'variancePart1': '(((cashClose10-dailyMean)**2+(cashClose11-dailyMean)**2+(cashClose12-dailyMean)**2+(cashClose13-dailyMean)**2+(cashClose14-dailyMean)**2+(cashClose15-dailyMean)**2+(cashClose16-dailyMean)**2+(cashClose17-dailyMean)**2+(cashClose18-dailyMean)**2+(cashClose19-dailyMean)**2)) '
                              'if (dailyMean > 0) else None',
             'variancePart2': '(((cashClose20-dailyMean)**2+(cashClose21-dailyMean)**2+(cashClose22-dailyMean)**2+(cashClose23-dailyMean)**2+(cashClose24-dailyMean)**2+(cashClose25-dailyMean)**2+(cashClose26-dailyMean)**2+(cashClose27-dailyMean)**2+(cashClose28-dailyMean)**2+(cashClose29-dailyMean)**2)) '
                              'if (dailyMean > 0) else None',
             'dailyStd': '(((variancePart0+variancePart1+variancePart2)/30)**0.5) if (variancePart0 >= 0) '
                         'else None',
             'dailyScore': '((cashClose0-dailyMean)/dailyStd) if (dailyStd > 0) else None',
             'entryLong': 'scoredEntryWindow == True and cashRth == True and entryDecision == True and '
                          'dailyScore <= -2',
             'entryShort': 'scoredEntryWindow == True and cashRth == True and entryDecision == True and '
                           'dailyScore >= 2'},
 'machines': [{'id': 'score',
               'initialState': 'TRACK',
               'variables': {},
               'transitions': [{'id': 'pass', 'from': '*', 'to': 'TRACK', 'when': 'False'}]}],
 'exports': {'dailyMean': 'dailyMean',
             'variancePart0': 'variancePart0',
             'variancePart1': 'variancePart1',
             'variancePart2': 'variancePart2',
             'dailyStd': 'dailyStd',
             'dailyScore': 'dailyScore',
             'entryLong': 'entryLong',
             'entryShort': 'entryShort'}}


def _rows(count: int = 16) -> list[dict[str, object]]:
    origin = datetime(2026, 1, 1, tzinfo=UTC)
    return [
        {
            "symbol": "SYNTHETIC", "timestamp": (origin + timedelta(minutes=i)).isoformat(),
            "timeframe": "1m", "open": float(i), "high": float(i + 2),
            "low": float(i), "close": float(i + 1), "volume": 1,
        }
        for i in range(count)
    ]


def _config(windows=None, exports=None) -> dict[str, object]:
    return {
        "version": "feature_state_machine.v1", "partitionBy": ["symbol"],
        "orderBy": "timestamp", "windows": windows or {},
        "machines": [{"id": "test", "initialState": "TRACK", "variables": {}, "transitions": []}],
        "exports": exports or {},
    }


def _scan_chunks(rows, compiled, sizes=(1, 2, 1, 4, 3, 5)):
    checkpoint = None
    outputs = []
    traces = []
    start = 0
    for size in sizes:
        end = min(len(rows), start + size)
        if end == start:
            continue
        part = scan_state_machine(rows[start:end], compiled, checkpoints=checkpoint)
        outputs.extend(part.feature_rows)
        traces.extend(part.transition_trace)
        checkpoint = json.loads(json.dumps(part.checkpoints))
        start = end
    if start < len(rows):
        part = scan_state_machine(rows[start:], compiled, checkpoints=checkpoint)
        outputs.extend(part.feature_rows)
        traces.extend(part.transition_trace)
        checkpoint = json.loads(json.dumps(part.checkpoints))
    return outputs, traces, checkpoint


def test_original_score_node_is_identical_after_canonical_json_roundtrip():
    rows = _rows(4)
    for row in rows:
        row.update({f"cashClose{i}": 100.0 for i in range(30)})
        row.update(completedCashSessions=30, scoredEntryWindow=True, cashRth=True, entryDecision=True)
    rows[0]["cashClose0"] = 130.0
    rows[1]["cashClose0"] = 70.0
    rows[3]["completedCashSessions"] = 29
    original = copy.deepcopy(_SCORE_CONFIG)
    original_rows = copy.deepcopy(rows)
    variants = [
        original,
        json.loads(json.dumps(original, sort_keys=True)),
        {**original, "windows": dict(reversed(list(original["windows"].items())))},
    ]
    scans = [scan_state_machine(rows, compile_state_machine_config(config)) for config in variants]
    assert scans[0].feature_rows == scans[1].feature_rows == scans[2].feature_rows
    assert scans[0].checkpoints == scans[1].checkpoints == scans[2].checkpoints
    assert scans[0].feature_rows[0]["dailyScore"] == pytest.approx(5.385164807134505)
    assert scans[0].feature_rows[0]["entryShort"] is True
    assert scans[0].feature_rows[0]["entryLong"] is False
    assert scans[0].feature_rows[1]["dailyScore"] == pytest.approx(-5.385164807134505)
    assert scans[0].feature_rows[1]["entryLong"] is True
    for row in scans[0].feature_rows[2:]:
        assert row["dailyScore"] is None
        assert row["entryShort"] is False
        assert row["entryLong"] is False
    assert rows == original_rows
    assert _SCORE_CONFIG == original


def test_all_dag_declaration_permutations_produce_identical_rows():
    windows = {"root": "close + 1", "twice": "root * 2", "total": "twice + root", "signal": "total > 8"}
    expected = None
    for order in itertools.permutations(windows):
        program = compile_window_program({name: windows[name] for name in order})
        actual = evaluate_window_program(_rows(3), program)
        if expected is None:
            expected = actual
        assert actual == expected
        assert actual[0]["total"] == 6
        assert actual[1]["signal"] is True
        assert program.required_lookback == 0
        assert not program.requires_full_history


@pytest.mark.parametrize("windows", [
    {"a": "a + 1"},
    {"a": "b", "b": "a"},
    {"a": "shift(a, 0)"},
    {"a": "a[0]"},
    {"a": "rolling_sum(a, 2, 1)"},
    {"a": "rolling_sum(close, 2, b)", "b": "a"},
])
def test_same_row_cycles_are_actionable_compile_errors(windows):
    with pytest.raises(WindowDslError) as error:
        compile_window_program(windows)
    assert error.value.code == "window_dependency_cycle"
    assert error.value.path.startswith("windows.")
    assert "a" in str(error.value)


@pytest.mark.parametrize("expression", [
    "1 if shift(a, 1) == None else shift(a, 1) + 1",
    "1 if a[-1] == None else a[-1] + 1",
])
def test_historical_self_reference_matches_fixed_origin_checkpoint_continuation(expression):
    program = compile_window_program({"a": expression})
    assert program.requires_full_history
    assert [row["a"] for row in evaluate_window_program(_rows(8), program)] == list(range(1, 9))
    config = _config({"a": expression}, {"result": "a"})
    compiled = compile_state_machine_config(config)
    full = scan_state_machine(_rows(8), compiled)
    assert [row["result"] for row in full.feature_rows] == list(range(1, 9))
    outputs, traces, checkpoint = _scan_chunks(_rows(8), compiled)
    assert outputs == full.feature_rows
    assert traces == full.transition_trace
    assert checkpoint == json.loads(json.dumps(full.checkpoints))
    assert checkpoint["SYNTHETIC"]["historyRows"][-1]["a"] == 8


def test_mixed_current_and_historical_cycle_is_causal_in_batch():
    windows = {"a": "b + 1", "b": "1 if a[-1] == None else a[-1]"}
    for mapping in (windows, dict(reversed(list(windows.items())))):
        program = compile_window_program(mapping)
        assert program.requires_full_history
        rows = evaluate_window_program(_rows(5), program)
        assert [row["a"] for row in rows] == [2, 3, 4, 5, 6]
        assert [row["b"] for row in rows] == [1, 2, 3, 4, 5]
        compiled = compile_state_machine_config(_config(mapping, {"result": "a"}))
        full = scan_state_machine(_rows(), compiled)
        outputs, traces, checkpoint = _scan_chunks(_rows(), compiled)
        assert outputs == full.feature_rows
        assert traces == full.transition_trace
        assert checkpoint == json.loads(json.dumps(full.checkpoints))


def test_nested_delayed_rolling_self_reference_has_no_current_cycle():
    program = compile_window_program({"a": "1 if a[-1] == None else rolling_sum(a[-1], 2, 1)"})
    assert program.requires_full_history
    rows = evaluate_window_program(_rows(5), program)
    assert [row["a"] for row in rows] == [1, 1, 2, 3, 5]
    compiled = compile_state_machine_config(_config({"a": "1 if a[-1] == None else rolling_sum(a[-1], 2, 1)"}))
    full = scan_state_machine(_rows(), compiled)
    outputs, _, checkpoint = _scan_chunks(_rows(), compiled)
    assert outputs == full.feature_rows
    assert checkpoint == json.loads(json.dumps(full.checkpoints))


def test_incremental_window_evaluation_keeps_cached_history_unchanged():
    program = compile_window_program({"a": "1 if a[-1] == None else a[-1] + 1", "b": "a * 2"})
    initial = evaluate_window_program(_rows(3), program)
    combined = [initial[-1], *_rows(5)[3:]]
    before = copy.deepcopy(combined)
    resumed = evaluate_window_program(combined, program, start_index=1)
    assert resumed[0] == initial[-1]
    assert [row["a"] for row in resumed] == [3, 4, 5]
    assert [row["b"] for row in resumed] == [6, 8, 10]
    assert combined == before


def test_function_callees_are_not_data_dependencies_but_same_spelling_data_is():
    program = compile_window_program({"result": "min + min(close, 2)", "min": "abs(close)"})
    assert [row["result"] for row in evaluate_window_program(_rows(3), program)] == [2, 4, 5]
    assert compile_expression("min + min(close, 2)").names == frozenset({"min", "close"})
    assert compile_expression("abs(close)").names == frozenset({"close"})
    # A built-in spelling must still be usable as an output declaration.
    program = compile_window_program({"abs": "abs(close)"})
    assert evaluate_window_program(_rows(1), program)[0]["abs"] == 1


def test_function_callee_does_not_collide_with_parameters_or_machine_variables():
    config = _config({"value": "abs(close)"}, {"result": "abs(value)"})
    config["parameters"] = {"abs": 9}
    config["machines"][0]["variables"] = {"abs": 7}
    assert scan_state_machine(_rows(1), compile_state_machine_config(config)).feature_rows[0]["result"] == 1


def test_parameter_namespace_and_literals_are_not_window_dependencies():
    config = _config({"parameters": "parameters.k + 1", "value": "parameters.k", "true": "true"}, {"result": "value"})
    config["parameters"] = {"k": 3}
    compiled = compile_state_machine_config(config)
    row = scan_state_machine(_rows(1), compiled).feature_rows[0]
    assert row["parameters"] == 4
    assert row["result"] == 3
    assert row["true"] is True


def test_mapping_attributes_and_dynamic_keys_resolve_output_dependencies():
    windows = {"result": "payload[key] + payload.value", "key": "'value'", "payload": "{'value': close}"}
    result = evaluate_window_program(_rows(2), compile_window_program(windows))
    assert [row["result"] for row in result] == [2, 4]


@pytest.mark.parametrize("call, expected", [
    ("bars_since(flag)", [0, 0, 0]),
    ("cumulative_count(flag)", [1, 2, 3]),
    ("value_when(flag, value)", [2, 3, 4]),
])
def test_prefix_functions_depend_on_current_row_outputs(call, expected):
    program = compile_window_program({"answer": call, "flag": "close > 0", "value": "close + 1"})
    assert [row["answer"] for row in evaluate_window_program(_rows(3), program)] == expected


def test_nested_lag_and_rolling_chain_has_transitive_lookback_and_batch_parity():
    config = _config({
        "c": "rolling_sum(b, 4)[-1]", "b": "shift(a, 2)",
        "d": "shift(rolling_sum(a, 3), 2)[-1]", "a": "rolling_sum(close, 3)",
    }, {"result": "c"})
    compiled = compile_state_machine_config(config)
    assert compiled.required_lookback == 8
    assert compiled.windows.required_lookback == 8
    assert window_dsl.expression_required_lookback(compile_expression("d"), compiled.windows) == 7
    rows = _rows()
    full = scan_state_machine(rows, compiled)
    assert full.required_warmup == 8
    assert [row["result"] for row in full.feature_rows[:8]] == [None] * 8
    assert full.feature_rows[8]["result"] == 42
    outputs, traces, checkpoint = _scan_chunks(rows, compiled)
    assert outputs == full.feature_rows
    assert traces == full.transition_trace
    assert checkpoint == json.loads(json.dumps(full.checkpoints))
    assert len(checkpoint["SYNTHETIC"]["historyRows"]) == 8
    for length in (1, 4, 8, 9, 12):
        assert scan_state_machine(rows[:length], compiled).feature_rows == full.feature_rows[:length]


def test_partial_rolling_windows_keep_full_dependency_history():
    compiled = compile_state_machine_config(_config({
        "b": "rolling_sum(a, 4, 1)", "a": "rolling_sum(close, 3, 1)",
    }, {"result": "b"}))
    assert compiled.required_lookback == 5
    full = scan_state_machine(_rows(), compiled)
    assert [row["result"] for row in full.feature_rows[:4]] == [1, 4, 10, 19]
    outputs, _, checkpoint = _scan_chunks(_rows(), compiled)
    assert outputs == full.feature_rows
    assert checkpoint == json.loads(json.dumps(full.checkpoints))


@pytest.mark.parametrize("scope", ["when", "assignment", "export", "store_value", "store_when"])
def test_every_executed_expression_scope_contributes_transitive_lookback(scope):
    config = _config({"history": "rolling_sum(close, 4)"}, {"result": "machine.test.variables.saved"})
    machine = config["machines"][0]
    machine["variables"] = {"saved": {"type": "number", "initial": None}}
    machine["stores"] = {"samples": {"type": "level_set", "maxItems": 20}}
    transition = {"id": "advance", "from": "*", "to": "TRACK", "when": "True", "set": {"saved": "close"}}
    machine["transitions"] = [transition]
    if scope == "when":
        transition["when"] = "history[-2] > 0"
    elif scope == "assignment":
        transition["set"] = {"saved": "history[-2]"}
    elif scope == "export":
        config["exports"]["lagged"] = "history[-2]"
    elif scope == "store_value":
        transition["storeOps"] = [{"store": "samples", "op": "insert", "value": "{'value': history[-2]}"}]
    else:
        transition["storeOps"] = [
            {"store": "samples", "op": "insert", "value": "{'value': close}"},
            {"store": "samples", "op": "mark", "when": "item.value < history[-2]", "mark": "old"},
        ]
    compiled = compile_state_machine_config(config)
    assert compiled.required_lookback == 5
    full = scan_state_machine(_rows(), compiled)
    outputs, traces, checkpoint = _scan_chunks(_rows(), compiled)
    assert outputs == full.feature_rows
    assert traces == full.transition_trace
    assert checkpoint == json.loads(json.dumps(full.checkpoints))


def test_raw_feature_export_lookback_is_not_omitted():
    compiled = compile_state_machine_config(_config(exports={"lagged": "close[-2]"}))
    assert compiled.required_lookback == 2
    full = scan_state_machine(_rows(), compiled)
    outputs, _, checkpoint = _scan_chunks(_rows(), compiled)
    assert outputs == full.feature_rows
    assert checkpoint == json.loads(json.dumps(full.checkpoints))


def test_machine_variables_shadow_window_names_in_assignment_history_analysis():
    config = _config({"history": "rolling_sum(close, 4)"}, {"result": "machine.test.variables.saved"})
    machine = config["machines"][0]
    machine["variables"] = {"history": 7, "saved": None}
    machine["transitions"] = [{
        "id": "advance", "from": "*", "to": "TRACK", "when": "True", "set": {"saved": "history[-2]"},
    }]
    compiled = compile_state_machine_config(config)
    assert compiled.required_lookback == 3
    expression = compile_expression("history[-2]")
    assert window_dsl.expression_required_lookback(expression, compiled.windows) == 5
    assert window_dsl.expression_required_lookback(expression, compiled.windows, excluded_names={"history"}) == 2
    full = scan_state_machine(_rows(), compiled)
    assert [row["result"] for row in full.feature_rows] == [None, None] + [7] * 14
    assert _scan_chunks(_rows(), compiled)[0] == full.feature_rows


def test_new_semantics_fingerprint_rejects_legacy_checkpoint_even_when_config_is_identical():
    config = _config({"b": "a + 1", "a": "close"}, {"result": "b"})
    legacy_hash = hashlib.sha256(json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    compiled = compile_state_machine_config(config)
    assert window_dsl.WINDOW_DSL_VERSION == "window_dsl.v3"
    assert compiled.config_hash != legacy_hash
    assert compile_state_machine_config(json.loads(json.dumps(config, sort_keys=True))).config_hash == compiled.config_hash
    first = scan_state_machine(_rows(2)[:1], compiled)
    first.checkpoints["SYNTHETIC"]["configHash"] = legacy_hash
    with pytest.raises(StateMachineError) as error:
        scan_state_machine(_rows(2)[1:], compiled, checkpoints=first.checkpoints)
    assert error.value.code == "state_machine_replay_required"
    # A new replay from the same fixed source origin rebuilds valid state;
    # never silently reset a stale checkpoint at the middle of the source.
    rebuilt = scan_state_machine(_rows(2)[:1], compiled)
    resumed = scan_state_machine(_rows(2)[1:], compiled, checkpoints=rebuilt.checkpoints)
    assert rebuilt.feature_rows + resumed.feature_rows == scan_state_machine(_rows(2), compiled).feature_rows


@pytest.mark.parametrize("source", ["close[1]", "shift(close, -1)"])
def test_future_references_remain_forbidden(source):
    with pytest.raises(WindowDslError) as error:
        compile_expression(source)
    assert error.value.code == "window_future_reference"


def test_rolling_min_periods_expression_retains_its_own_raw_history():
    compiled = compile_state_machine_config(_config({
        "sum": "rolling_sum(close, 2, rolling_count(close > 0, 5, 1))",
    }, {"result": "sum"}))
    assert compiled.required_lookback == 4
    full = scan_state_machine(_rows(), compiled)
    assert [row["result"] for row in full.feature_rows] == [1, 3] + [None] * 14
    outputs, _, checkpoint = _scan_chunks(_rows(), compiled)
    assert outputs == full.feature_rows
    assert checkpoint == json.loads(json.dumps(full.checkpoints))


def test_checkpoint_preserves_window_values_before_export_name_overwrites():
    compiled = compile_state_machine_config(_config({
        "a": "1 if a[-1] == None else a[-1] + 1",
    }, {"a": "-a"}))
    full = scan_state_machine(_rows(), compiled)
    assert [row["a"] for row in full.feature_rows] == list(range(-1, -17, -1))
    assert full.checkpoints["SYNTHETIC"]["historyRows"][-1]["a"] == 16
    outputs, _, checkpoint = _scan_chunks(_rows(), compiled)
    assert outputs == full.feature_rows
    assert checkpoint == json.loads(json.dumps(full.checkpoints))


def test_recursive_window_checkpoints_remain_partition_isolated():
    compiled = compile_state_machine_config(_config({
        "running": "close if running[-1] == None else running[-1] + close",
    }, {"result": "running"}))
    first_symbol = [{**row, "symbol": "A"} for row in _rows(8)]
    second_symbol = [{**row, "symbol": "B", "close": row["close"] * 10} for row in _rows(8)]
    rows = [item for pair in zip(first_symbol, second_symbol, strict=True) for item in pair]
    full = scan_state_machine(rows, compiled)
    first = scan_state_machine(rows[:6], compiled)
    second = scan_state_machine(rows[6:], compiled, checkpoints=json.loads(json.dumps(first.checkpoints)))
    def keyed(values):
        return {(row["symbol"], row["timestamp"]): row for row in values}
    assert keyed(first.feature_rows + second.feature_rows) == keyed(full.feature_rows)
    assert second.checkpoints == full.checkpoints
    assert second.checkpoints["A"]["historyRows"][-1]["running"] == 36
    assert second.checkpoints["B"]["historyRows"][-1]["running"] == 360
