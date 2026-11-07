"""Batch dispatch must preserve the scalar DSL, errors and checkpoint protocol."""
import ast
import copy
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from ati_shared_sdk.common.strategy_semantics import window_dsl as dsl
from ati_shared_sdk.common.strategy_semantics.state_machine import scan_state_machine


def outcome(evaluate):
    try:
        value = evaluate()
        return ("value", type(value), value)
    except Exception as error:
        return ("error", type(error), error.args)


@pytest.mark.parametrize("expression", [
    "close", "null", "true", "parameters.threshold", "missing.value",
    "close[-1]", "shift(close, 2)", "shift(close, True)",
    "shift(close, 0) + shift(close, 1)", "close - '2'", "close * 2",
    "close / 0", "close // 2", "close % 2", "close ** 2",
    "-close", "+close", "not close", "null + close", "true + close",
    "close > '2'", "close == '3'", "close != null", "null < close",
    "close < 'bad'", "'a' in ['a', 'b']", "'a' not in {'b': 1}",
    "0 < close < 9", "0 > close < 'bad'",
    "false and ('bad' < 1)", "true or ('bad' < 1)",
    "close if close > 0 else 'bad' < 1", "true if true else 'bad' < 1",
    "parameters['threshold']", "parameters[missing]",
    "min(close, 2)", "round(close, 2)", "abs(-close)",
    "rolling_min(close, 3, 1)", "rolling_max(close, 3)",
    "rolling_sum(close, 2, 1)", "rolling_any(close > 2, 2, 1)",
    "bars_since(close > 2)", "cumulative_count(close > 2)",
    "value_when(close > 2, close, 1)",
])
def test_bound_scalar_matches_interpreter_values_and_exception_order(expression):
    compiled = dsl.compile_expression(expression)
    evaluator = dsl._prepare_scalar_expression(compiled.tree.body)
    rows = [{"close": value} for value in (None, True, 1, 3., "4", Decimal("5"), "bad")]
    extra = {"parameters": {"threshold": 2}}
    for index in range(len(rows)):
        assert outcome(lambda: evaluator(rows, index, extra)) == outcome(
            lambda: dsl.evaluate_expression(compiled, rows, index, extra=extra))


def scalar_windows(rows, program, start_index=0, parameters=None):
    result = copy.deepcopy(rows)
    for index in range(start_index, len(result)):
        for name, expression in program.outputs.items():
            result[index][name] = dsl.evaluate_expression(
                expression, result, index, extra={"parameters": dict(parameters or {})})
    return result


def test_batch_dependency_order_recurrence_and_cached_history_are_unchanged():
    rows = [{"close": str(index % 7 + 1)} for index in range(96)]
    program = dsl.compile_window_program({
        "prior": "shift(close, 2)",
        "total": "(shift(total, 1) if shift(total, 1) != null else 0) + close",
        "ready": "prior != null and close > parameters.threshold",
        "selected": "prior if ready else null",
    })
    expected = scalar_windows(rows, program, parameters={"threshold": 3})
    assert dsl.evaluate_window_program(rows, program, parameters={"threshold": 3}) == expected
    retained = [*expected[30:40], *rows[40:]]
    assert dsl.evaluate_window_program(retained, program, start_index=10,
                                     parameters={"threshold": 3}) == expected[30:]
    assert all(set(row) == {"close"} for row in rows)


def test_plans_are_call_local_and_do_not_hide_public_ast_changes():
    rows = [{"close": 1} for _ in range(40)]
    program = dsl.compile_window_program({"answer": "close + 2"})
    assert dsl.evaluate_window_program(rows, program)[0]["answer"] == 3
    program.outputs["answer"].tree.body.right = ast.Constant(value=9)
    assert dsl.evaluate_window_program(rows, program)[0]["answer"] == 10
    assert dsl.evaluate_window_program(rows, program, parameters={"close": 20})[0]["answer"] == 10


def test_batch_keeps_custom_numeric_string_conversion_protocol():
    class ChangingString(str):
        calls = 0

        def strip(self):
            self.calls += 1
            return str(self.calls)

    scalar, batch = ChangingString("x"), ChangingString("x")
    program = dsl.compile_window_program({"answer": "close + close"})
    # Exercise independently owned custom values through the live scalar path.
    expected = []
    for index in range(40):
        expected.append(dsl.evaluate_expression(program.outputs["answer"], [{"close": scalar}], 0))
    actual = dsl.evaluate_window_program([{"close": batch}] * 40, program)
    assert [row["answer"] for row in actual] == expected
    assert batch.calls == scalar.calls


def test_wide_pivot_scan_matches_scalar_checkpoint_and_incremental_continuation(monkeypatch):
    windows = {"pivot": "shift(low, 2) if shift(low, 2) < low and shift(low, 2) < shift(low, 1) else null"}
    for index in range(48):
        windows[f"valid{index}"] = (
            f"shift(pivot, {index}) != null and shift(pivot, {index}) > 0 "
            f"and epoch - shift(epoch, {index + 2}) <= 14400")
    select = "".join(f"shift(pivot, {index}) if valid{index} else " for index in range(48)) + "null"
    config = {"version": "feature_state_machine.v1", "windows": windows,
              "machines": [{"id": "p", "initialState": "scan", "variables": {"level": None},
                            "transitions": [{"id": "select", "from": "scan", "to": "scan",
                                             "when": "true", "set": {"level": select}}]}],
              "exports": {"level": "machine.p.variables.level"}}
    start = datetime(2024, 11, 1, tzinfo=UTC)
    rows = [{"symbol": "MNQ", "timeframe": "5m",
             "timestamp": (start + timedelta(minutes=index * 5 + (90 if index >= 70 else 0))).isoformat(),
             "epoch": (start + timedelta(minutes=index * 5 + (90 if index >= 70 else 0))).timestamp(),
             "open": 100., "high": 101., "low": float(90 + index % 7), "close": 100., "volume": 10.}
            for index in range(160)]
    fast = scan_state_machine(rows, config)
    part = scan_state_machine(rows[:81], config)
    continued = scan_state_machine(rows[81:], config, checkpoints=json.loads(json.dumps(part.checkpoints)))
    assert part.feature_rows + continued.feature_rows == fast.feature_rows
    assert continued.checkpoints == fast.checkpoints
    monkeypatch.setattr(dsl, "_prepare_scalar_expression",
                        lambda node: lambda rows, index, extra: dsl._eval(node, rows, index, extra))
    from ati_shared_sdk.common.strategy_semantics import state_machine, window_numeric_batch
    monkeypatch.setattr(state_machine, "_prepare_scalar_expression",
                        lambda node: lambda rows, index, extra: dsl._eval(node, rows, index, extra))
    monkeypatch.setattr(window_numeric_batch, "evaluate_numeric_windows", lambda *args: False)
    scalar = scan_state_machine(rows, config)
    assert fast == scalar


def test_numeric_columns_preserve_exact_types_precision_nulls_and_retained_history():
    rows = [{"close": value, "epoch": index * 300} for index, value in enumerate(
        [None, True, False, 2**80, 1.25, -0.0, float("inf"), -3.] * 8)]
    program = dsl.compile_window_program({
        "prior": "shift(close, 2)", "difference": "close - prior",
        "guard": "prior != null and prior > 0 and epoch - shift(epoch, 2) <= 14400",
        "selected": "prior if guard else null",
        "all_missing": "null == shift(close, 200)",
    })
    expected = scalar_windows(rows, program)
    actual = dsl.evaluate_window_program(rows, program)
    assert actual == expected
    for left, right in zip(actual, expected):
        for name in program.outputs:
            assert type(left[name]) is type(right[name])
    resumed = dsl.evaluate_window_program([*expected[20:32], *rows[32:]], program, start_index=12)
    assert resumed == expected[20:]
