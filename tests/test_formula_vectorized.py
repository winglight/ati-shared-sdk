from __future__ import annotations

import ast
import random
import warnings
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from typing import Any

import numpy as np
import pytest

from ati_shared_sdk.common.workflow_runtime.formula_feature_engine import (
    compile_formula_features,
    evaluate_formula_expression,
)
from ati_shared_sdk.common.workflow_runtime.formula_vectorized import (
    try_evaluate_formula_vectorized,
)


def _scalar(expression: str, series: dict[str, Any], count: int) -> list[Any]:
    tree = ast.parse(expression, mode="eval")
    return [evaluate_formula_expression(tree, {}, series=series, index=index) for index in range(count)]


def _assert_exact(actual: list[Any], expected: list[Any]) -> None:
    assert len(actual) == len(expected)
    for index, (left, right) in enumerate(zip(actual, expected, strict=True)):
        assert type(left) is type(right), (index, left, right)
        if isinstance(right, float):
            # NaNs compare unequal; hex also checks signed zero and every float bit.
            assert left.hex() == right.hex(), (index, left, right)
        else:
            assert left == right, (index, left, right)


def _assert_parity(expression: str, series: dict[str, Any], count: int | None = None) -> list[Any]:
    count = max((len(values) for values in series.values()), default=7) if count is None else count
    actual = try_evaluate_formula_vectorized(ast.parse(expression, mode="eval"), series, count)
    assert actual is not None, expression
    _assert_exact(actual, _scalar(expression, series, count))
    return actual


@pytest.mark.parametrize(("expression", "expected"), [
    ("close != null and close > 0", [False, False, True]),
    ("null == close", [True, False, False]),
    ("close == None", [True, False, False]),
    ("close != open", [False, False, True]),
    ("null < close", [False, False, False]),
    ("close != null != open", [False, False, False]),
])
def test_explicit_null_tests_preserve_missing_comparison_policy(expression, expected):
    series = {"close": [None, 0, 3], "open": [None, None, 2]}
    assert _assert_parity(expression, series) == expected


def test_bound_null_feature_remains_an_ordinary_operand():
    assert _assert_parity("close != null", {"close": [3, 3], "null": [None, 2]}) == [False, True]


@pytest.fixture
def numeric_series() -> dict[str, list[Any]]:
    rng = random.Random(20261014)
    choices = [None, 0, -0.0, 0.0, True, False, 2**70, -(2**70), 1.0e-200, -1.0e-200]
    return {
        name: [rng.choice(choices) if rng.random() < 0.4 else rng.uniform(-1e10, 1e10) for _ in range(257)]
        for name in ("open", "high", "low", "close", "volume")
    }


@pytest.mark.parametrize("expression", [
    "None", "null", "True", "False", "0", "-0.0",
    "9007199254740993", "'10:41:00'", "close", "bar.close", "+close", "-close", "not close",
    "close + open", "close - open", "close * open", "close / open",
    "(high + low + close) / 3", "close / close[-1] - 1", "close / close[-10] - 1",
    "(close + open)[-3]", "close[-2][-4]", "(close + open[-2])[-4]",
    "(1 + 2)[-999]", "(not close)[-999]", "(close > 0)[-3]", "(1 < 2)[-999]",
    "close[0]", "close[-999]", "null[-2]", "not null[-3]",
    "close and open", "close or open", "not (close > 0 and open < 0)",
    "close < open", "close <= open", "close > open", "close >= open", "close == open", "close != open",
    "low <= close <= high", "close != None", "null == null", "True == 1",
    "abs(close)", "abs(close[-3])", "floor(close)", "ceil(close)",
    "min(close)", "max(close)", "min(close, open, high)", "max(close, open, low)",
    "min(close, open, null)", "clamp(close, low, high)",
    "count_true(close > 0, open > 0, False, True)", "count_true(close, open)",
])
def test_random_numeric_exact_parity(expression: str, numeric_series: dict[str, list[Any]]) -> None:
    _assert_parity(expression, numeric_series)


@pytest.mark.parametrize("expression", [
    "close + open", "close - open", "close * open", "close / open", "+close", "not close",
    "close == open", "close != open", "close and open", "close or open",
    "count_true(close, open)", "floor(close)", "ceil(close)",
])
def test_mixed_types_match_null_and_python_type_policies(expression: str) -> None:
    _assert_parity(expression, {
        "close": [None, "1", "", True, False, 1, 1.0, "ab", "z", -0.0],
        "open": ["x", 2, 0, 0, True, True, "z", 3, "b", 0],
    })


@pytest.mark.parametrize("expression", [
    "time >= '10:41:00' and time <= '15:29:00'",
    "bar.timestamp >= '2022-01-01T00:00:00Z' and bar.timestamp < '2023-01-01T00:00:00Z'",
    "bar.symbol == 'SPY'", "bar.timeframe != '1m'", "time[-1] < time", "time <= time <= time",
    "min(time, '12:00:00')", "max(time, '12:00:00')", "clamp(time, '10:00:00', '15:00:00')",
])
def test_string_time_and_raw_bar_fields(expression: str) -> None:
    _assert_parity(expression, {
        "time": [None, "09:30:00", "10:41:00", "12:20:00", "15:29:00", "16:00:00"],
        "timestamp": [None, "2021-12-31T23:59:59Z", "2022-01-01T00:00:00Z", "2022-05-11T12:00:00Z", "2022-12-31T23:59:59Z", "2023-01-01T00:00:00Z"],
        "symbol": [None, "SPY", "QQQ", "SPY", "SPY", "QQQ"],
        "timeframe": [None, "1m", "5m", "1m", "1m", "1d"],
    })


@pytest.mark.parametrize("expression", [
    "close + open", "close - open", "close * open", "close / open", "-close", "abs(close)",
    "floor(close)", "ceil(close)", "min(close, open)", "max(close, open)", "clamp(close, open, 1)",
    "close == open", "close != open", "close < open", "close and open", "count_true(close, open)",
])
def test_non_finite_nan_argument_order_and_signed_zero(expression: str) -> None:
    _assert_parity(expression, {
        "close": [float("nan"), 1.0, -0.0, 0.0, float("inf"), -float("inf"), None, True],
        "open": [1.0, float("nan"), 0.0, -0.0, -float("inf"), float("inf"), 0.0, False],
    })


def test_count_true_uses_identity_not_truthiness() -> None:
    actual = _assert_parity("count_true(close, True)", {"close": [True, False, 1, 1.0, "x", 0, None]})
    assert actual == [2, 1, 1, 1, 1, 1, None]


def test_unary_plus_is_identity_even_on_non_numeric_values() -> None:
    actual = _assert_parity("+close", {"close": [True, False, "x", None, 1, -0.0]})
    assert actual[:3] == [True, False, "x"]


def test_constants_at_negative_indices_are_not_missing_series_values() -> None:
    actual = _assert_parity("count_true((1 < 2)[-99], (not close)[-99])", {"close": [1, 2, 3]})
    assert actual == [2, 2, 2]


def test_null_name_may_be_an_actual_series() -> None:
    _assert_parity("null + close", {"null": [1, 2, 3], "close": [4, 5, 6]})


@pytest.mark.parametrize("series", [
    {"close": []}, {"close": [1, 2]}, {"close": (1, None, 3)},
    {"close": np.array([1, None, 3], dtype=object)},
])
def test_short_series_are_padded_with_none(series: dict[str, Any]) -> None:
    _assert_parity("close[-1] / 2", series, 7)


@pytest.mark.parametrize("expression", [
    "0 > close > -bad", "close < 0 < -bad", "close == None == -bad", "close < 0 < missing",
])
def test_chained_comparisons_do_not_evaluate_rejected_rows(expression: str) -> None:
    _assert_parity(expression, {"close": [0, 1, None, 2], "bad": ["x"] * 4})


def test_chained_comparison_only_evaluates_remaining_rows() -> None:
    _assert_parity("close < 0 < -bad", {"close": [0, -1, None, -2], "bad": ["x", -2, "x", -3]})


@pytest.mark.parametrize("expression", ["False and -close", "True or -close"])
def test_boolean_operands_remain_eager(expression: str) -> None:
    series = {"close": ["bad"]}
    assert try_evaluate_formula_vectorized(ast.parse(expression, mode="eval"), series, 1) is None
    with pytest.raises(TypeError):
        _scalar(expression, series, 1)


@pytest.mark.parametrize("expression", [
    "-close", "abs(close)", "close < 1", "min(close, 1)", "max(close, 1)", "clamp(close, 0, 1)",
])
def test_scalar_type_errors_request_fallback(expression: str) -> None:
    series = {"close": ["bad", None, 1]}
    assert try_evaluate_formula_vectorized(ast.parse(expression, mode="eval"), series, 3) is None
    with pytest.raises(TypeError):
        _scalar(expression, series, 3)


def test_overflow_is_not_silently_mapped_to_null() -> None:
    series = {"close": [10**1000]}
    assert try_evaluate_formula_vectorized(ast.parse("close / 0.5", mode="eval"), series, 1) is None
    with pytest.raises(OverflowError):
        _scalar("close / 0.5", series, 1)


@pytest.mark.parametrize("expression", [
    "ln(close)", "log(close)", "not (ln(close) > 0)", "highest(close, 3)", "lowest(close, 3)",
    "rolling_sum(close, 3)", "rolling_mean(close, 3)", "rolling_std(close, 3)",
    "rolling_wma(close, 3)", "mean_by_session_time(close, 3)", "sqrt(close)",
    "close ** 2", "close % 2", "close // 2", "close[1]", "close[-1.0]", "close[True]",
    "close[-close]", "close[::1]", "bar.unknown", "input.close", "close.real",
    "abs(close, 1)", "abs(value=close)", "min()", "unknown(close)", "close if True else 0",
    "[close]", "{'close': close}", "__import__('os')", "close in [1, 2]", "close is None",
])
def test_unsupported_syntax_and_quality_or_stateful_functions_fall_back(expression: str) -> None:
    assert try_evaluate_formula_vectorized(ast.parse(expression, mode="eval"), {"close": [1, 2, 3]}, 3) is None


@pytest.mark.parametrize("value", [
    Decimal("1.5"), Fraction(1, 2), complex(1, 2), datetime(2022, 1, 1),
    np.int64(1), np.float64(1.0), np.bool_(True), [], {}, object(),
])
def test_unproven_non_builtin_source_types_fall_back(value: Any) -> None:
    assert try_evaluate_formula_vectorized(ast.parse("close + 1", mode="eval"), {"close": [value]}, 1) is None


def test_subclass_operators_are_not_called_speculatively() -> None:
    calls = []

    class SpecialInt(int):
        def __add__(self, other: Any) -> int:
            calls.append(other)
            return 42

    assert try_evaluate_formula_vectorized(ast.parse("close + 1", mode="eval"), {"close": [SpecialInt(1)]}, 1) is None
    assert calls == []


def test_bad_series_container_falls_back() -> None:
    assert try_evaluate_formula_vectorized(ast.parse("close", mode="eval"), {"close": {0: 1}}, 1) is None
    assert try_evaluate_formula_vectorized(ast.parse("close", mode="eval"), {"close": np.ones((2, 2))}, 1) is None


def test_empty_rows_and_invalid_row_count() -> None:
    tree = ast.parse("close + 1", mode="eval")
    assert try_evaluate_formula_vectorized(tree, {}, 0) == []
    for count in (-1, 1.0, True):
        assert try_evaluate_formula_vectorized(tree, {}, count) is None
    assert try_evaluate_formula_vectorized("close + 1", {}, 1) is None


def test_missing_source_requests_scalar_fallback() -> None:
    assert try_evaluate_formula_vectorized(ast.parse("missing + 1", mode="eval"), {}, 3) is None
    with pytest.raises(ValueError, match="Unknown feature"):
        _scalar("missing + 1", {}, 3)


def test_compiled_arithmetic_ast_and_derived_dependencies_match() -> None:
    config = {"derivedFeatures": {
        "priorReturn": "bar.close / bar.close[-1] - 1",
        "priorReturnLag": "priorReturn[-1]",
        "positive": "priorReturn > 0 and priorReturnLag > 0",
        "count": "count_true(positive, priorReturn > 0)",
    }}
    scalar_series = {"close": [100.0, 102.0, 103.0, None, 101.0, 0.0, 100.0]}
    batched_series = dict(scalar_series)
    for feature in compile_formula_features(config):
        expected = _scalar(feature.expression, scalar_series, 7)
        actual = try_evaluate_formula_vectorized(feature.arithmetic_code, batched_series, 7)
        assert actual is not None
        _assert_exact(actual, expected)
        scalar_series[feature.name] = expected
        batched_series[feature.name] = actual


def test_many_random_arithmetic_trees_match_without_float_reassociation(numeric_series: dict[str, list[Any]]) -> None:
    rng = random.Random(20261014)
    leaves = ["close", "open", "high[-1]", "low[-3]", "1.0", "3", "-0.0", "null"]

    def expression(depth: int) -> str:
        if not depth or rng.random() < 0.3:
            return rng.choice(leaves)
        left, right = expression(depth - 1), expression(depth - 1)
        return f"({left} {rng.choice(['+', '-', '*', '/'])} {right})"

    for _ in range(100):
        _assert_parity(expression(4), numeric_series)


def test_numpy_float_error_policy_does_not_change_python_results() -> None:
    with np.errstate(all="raise"), warnings.catch_warnings():
        warnings.simplefilter("error")
        _assert_parity("close + open", {"close": [float("inf"), 1e308], "open": [-float("inf"), 1e308]})
        _assert_parity("close / open", {"close": [float("inf"), 1.0], "open": [float("inf"), 0.0]})


def test_random_mixed_type_trees_preserve_results_and_exception_fallbacks() -> None:
    rng = random.Random(42)
    choices = [None, 0, 1, -1, 2, True, False, "a", "", float("nan"), float("inf")]
    series = {name: [rng.choice(choices) for _ in range(25)] for name in ("close", "open", "high")}
    leaves = ["close", "open", "high[-1]", "None", "True", "False", "1", "2", "'a'"]

    def expression(depth: int) -> str:
        if not depth or rng.random() < 0.25:
            return rng.choice(leaves)
        kind = rng.randrange(7)
        if kind == 0:
            left = expression(depth - 1)
            op = rng.choice(["+", "-", "*", "/"])
            return f"({left} {op} {expression(depth - 1)})"
        if kind == 1:
            return f"({rng.choice(['not ', '-', '+'])}{expression(depth - 1)})"
        if kind == 2:
            left = expression(depth - 1)
            op = rng.choice(["<", "<=", ">", ">=", "==", "!="])
            return f"({left} {op} {expression(depth - 1)})"
        if kind == 3:
            left = expression(depth - 1)
            op = rng.choice(["and", "or"])
            return f"({left} {op} {expression(depth - 1)})"
        if kind == 4:
            return f"{rng.choice(['abs', 'floor', 'ceil'])}({expression(depth - 1)})"
        if kind == 5:
            name = rng.choice(["min", "max", "count_true"])
            args = ",".join(expression(depth - 1) for _ in range(3))
            return f"{name}({args})"
        return f"({expression(depth - 1)})[-{rng.randrange(1, 5)}]"

    matched = rejected = 0
    for _ in range(1000):
        formula = expression(4)
        actual = try_evaluate_formula_vectorized(ast.parse(formula, mode="eval"), series, 25)
        try:
            expected = _scalar(formula, series, 25)
        except (TypeError, ValueError, OverflowError):
            assert actual is None, formula
            rejected += 1
        else:
            assert actual is not None, formula
            _assert_exact(actual, expected)
            matched += 1
    assert matched > 500
    assert rejected > 100
