"""Half-open string range lookup must remain the scalar formula language."""

import ast
import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from ati_shared_sdk.common.strategy_semantics.indicator_kernels.base import KernelExecutionContext
from ati_shared_sdk.common.workflow_runtime import computation_executor
from ati_shared_sdk.common.workflow_runtime import formula_vectorized as vector
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.formula_feature_engine import (
    evaluate_formula_expression,
    evaluate_formula_expression_with_quality,
)


def parity(expression, values, count=None):
    tree = ast.parse(expression, mode="eval")
    original = ast.dump(tree, include_attributes=True)
    series = {"timestamp": values}
    count = len(values) if count is None else count
    expected = [evaluate_formula_expression(tree, {}, series=series, index=i) for i in range(count)]
    actual = vector.try_evaluate_formula_vectorized(tree, series, count)
    assert actual == expected
    assert all(type(value) is bool for value in actual)
    assert ast.dump(tree, include_attributes=True) == original
    return actual


@pytest.mark.parametrize(
    "expression",
    [
        "timestamp >= 'a' and timestamp < 'd'",
        "timestamp < 'd' and timestamp >= 'a'",
        "(timestamp >= 'a' and timestamp < 'd') or (timestamp >= 'f' and timestamp < 'h')",
        "(bar.timestamp >= 'f' and bar.timestamp < 'h') or (bar.timestamp >= 'a' and bar.timestamp < 'd')",
        "(timestamp >= 'a' and timestamp < 'g') or (timestamp >= 'c' and timestamp < 'd')",
        "(timestamp >= 'a' and timestamp < 'd') or (timestamp >= 'd' and timestamp < 'h')",
        "(timestamp >= 'a' and timestamp < 'd') or (timestamp >= 'a' and timestamp < 'd')",
        "(timestamp >= 'f' and timestamp < 'a') or (timestamp >= 'b' and timestamp < 'b')",
    ],
)
def test_bounds_reordering_overlap_adjacency_empty_ranges_and_missing_rows(expression):
    parity(expression, [None, "", "a", "aa", "b", "c", "d", "e", "f", "g", "h", "z"], 15)


def test_ranges_do_not_scan_each_comparison_for_every_row(monkeypatch):
    def forbidden(*_args):
        raise AssertionError("Pure string ranges must use a lookup, not per-bound row scans")

    monkeypatch.setitem(vector._COMPARISON_UFUNCS, ast.GtE, forbidden)
    monkeypatch.setitem(vector._COMPARISON_UFUNCS, ast.Lt, forbidden)
    expression = " or ".join(
        f"(timestamp >= '{i:03d}a' and timestamp < '{i:03d}z')" for i in range(40)
    )
    assert parity(expression, [None, "000a", "000z", "039b", "040a"], 7) == [
        False,
        True,
        False,
        True,
        False,
        False,
        False,
    ]


def test_random_unsorted_overlapping_ranges_match_scalar():
    randomizer = random.Random(20261022)
    values = [None, "", *[f"t{i:03d}" for i in range(65)]]
    for _ in range(30):
        ranges = [(randomizer.randrange(64), randomizer.randrange(64)) for _ in range(10)]
        expression = " or ".join(
            f"(timestamp >= 't{a:03d}' and timestamp < 't{b:03d}')" for a, b in ranges
        )
        parity(expression, values)


def test_585_session_boundaries_keep_exact_lexical_timestamp_semantics():
    start = datetime(2023, 9, 1, 13, 30, tzinfo=UTC)
    intervals = [
        (start + timedelta(days=i), start + timedelta(days=i, hours=6, minutes=30))
        for i in range(585)
    ]
    for offset in range(0, len(intervals), 10):
        block = intervals[offset : offset + 10]
        expression = " or ".join(
            f"(timestamp >= '{a.isoformat()}' and timestamp < '{b.isoformat()}')" for a, b in block
        )
        values = [None, "", "not a date", "2023-09-01T09:30:00-04:00"]
        for a, b in block:
            values.append((a - timedelta(microseconds=1)).isoformat())
            values.extend(
                [a.isoformat(), (b - timedelta(microseconds=1)).isoformat(), b.isoformat()]
            )
        parity(expression, values)


@pytest.mark.parametrize("value", [0, True, 1.0, float("nan"), float("inf"), Decimal(1), [], {}])
def test_non_string_values_keep_scalar_fallback(value):
    tree = ast.parse("timestamp >= 'a' and timestamp < 'z'", mode="eval")
    assert vector.try_evaluate_formula_vectorized(tree, {"timestamp": ["b", value]}, 2) is None


def test_custom_string_operators_are_not_executed_speculatively():
    class Custom(str):
        def __lt__(self, other):
            raise AssertionError("custom comparison executed")

        def __ge__(self, other):
            raise AssertionError("custom comparison executed")

    tree = ast.parse("timestamp >= 'a' and timestamp < 'z'", mode="eval")
    assert vector.try_evaluate_formula_vectorized(tree, {"timestamp": [Custom("b")]}, 1) is None


@pytest.mark.parametrize(
    "expression",
    [
        "timestamp > 'a' and timestamp < 'd'",
        "timestamp >= 'a' and timestamp <= 'd'",
        "'a' <= timestamp < 'd'",
        "timestamp[-1] >= 'a' and timestamp[-1] < 'd'",
        "timestamp >= 'a' and time < 'd'",
        "timestamp >= 'a' and timestamp >= 'b'",
        "timestamp >= 'a' and timestamp < 'd' and True",
        "count_true(timestamp >= 'a' and timestamp < 'd')",
        "timestamp >= 'a' and timestamp < 'd' or timestamp == 'z'",
        "timestamp >= 1 and timestamp < 3",
    ],
)
def test_other_ast_shapes_are_not_folded(expression):
    with pytest.raises(vector._UnsupportedFormula):
        vector._string_intervals(ast.parse(expression, mode="eval"))


def test_mutating_ast_cannot_reuse_a_stale_interval_table():
    tree = ast.parse("timestamp >= 'a' and timestamp < 'd'", mode="eval")
    assert vector.try_evaluate_formula_vectorized(tree, {"timestamp": ["c"]}, 1) == [True]
    tree.body.values[1].comparators[0].value = "b"
    assert vector.try_evaluate_formula_vectorized(tree, {"timestamp": ["c"]}, 1) == [False]


@pytest.fixture
def compiled_interval_formula():
    config = {
        "version": "indicator_pack.v3",
        "computations": [
            {
                "id": "cash_session",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {"timestamp": {"type": "series", "ref": "bar.timestamp"}},
                "parameters": {
                    "language": "feature_formula.v2",
                    "expression": "input.timestamp >= '2023-09-01T13:30:00+00:00' and input.timestamp < '2023-09-01T20:00:00+00:00'",
                },
                "outputs": {"value": "cashSession"},
                "condition": {"type": "always"},
            }
        ],
    }
    return config, ComputationCompiler().compile(config).computations[0]


def test_compiled_input_timestamp_alias_keeps_exact_interval_results(
    compiled_interval_formula, monkeypatch
):
    config, computation = compiled_interval_formula
    original = ast.dump(computation.formula_tree, include_attributes=True)
    values = [
        "2023-09-01T13:29:59+00:00",
        "2023-09-01T13:30:00+00:00",
        "2023-09-01T19:59:59+00:00",
        "2023-09-01T20:00:00+00:00",
        None,
    ]
    series = {"__input_timestamp": values}
    expected = [
        evaluate_formula_expression(computation.formula_tree, {}, series=series, index=i)
        for i in range(len(values))
    ]
    assert expected == [False, True, True, False, False]
    assert vector._string_intervals(computation.formula_tree)[0] == "__input_timestamp"

    def forbidden(*_args):
        raise AssertionError("Compiled interval aliases must not scan each bound")

    monkeypatch.setitem(vector._COMPARISON_UFUNCS, ast.GtE, forbidden)
    monkeypatch.setitem(vector._COMPARISON_UFUNCS, ast.Lt, forbidden)
    rows = [{"timestamp": value} for value in values]
    context = KernelExecutionContext(rows=rows, variables={}, node_config=config)
    actual = ComputationExecutor._execute_formula(
        computation, context, {"timestamp": values}, {"timestamp": values}, rows
    )
    assert actual == {"value": expected}
    assert all(type(value) is bool for value in actual["value"])
    assert ast.dump(computation.formula_tree, include_attributes=True) == original


def test_quality_aware_intervals_bypass_vectorization_and_preserve_evidence(
    compiled_interval_formula, monkeypatch
):
    config, computation = compiled_interval_formula
    original = ast.dump(computation.formula_tree, include_attributes=True)
    values = ["2023-09-01T13:30:00+00:00", "2023-09-01T20:00:00+00:00", None]
    available = "2023-09-01T20:01:00+00:00"
    rows = [{"timestamp": value, "availableAt": available} for value in values]
    series = {
        "timestamp": values,
        "__input_timestamp": values,
        "availableAt": [available] * len(values),
        "revisionAvailableAt": [None] * len(values),
    }
    expected = [
        evaluate_formula_expression_with_quality(
            computation.formula_tree, row, series=series, index=i, source_quality={}
        )
        for i, row in enumerate(rows)
    ]

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Quality-aware formulas must retain scalar diagnostics")

    monkeypatch.setattr(computation_executor, "try_evaluate_formula_vectorized", forbidden)
    context = KernelExecutionContext(
        rows=rows, variables={}, node_config=config, _cache={("causal_output_clocks",): {}}
    )
    actual = ComputationExecutor._execute_formula(
        computation, context, {"timestamp": values}, {"timestamp": values}, rows
    )
    assert actual == {"value": [evidence["value"] for evidence in expected]}
    assert [row["formulaEvidence"][computation.computation_id] for row in rows] == expected
    assert context.cached(("feature_source_quality",))["cashSession"] == expected
    assert ast.dump(computation.formula_tree, include_attributes=True) == original


@pytest.mark.parametrize(
    "expression",
    [
        "timestamp >= 'z' and timestamp < 'a'",
        "timestamp >= 'b' and timestamp < 'b'",
        "(timestamp >= 'z' and timestamp < 'a') or (timestamp >= 'b' and timestamp < 'b')",
    ],
)
@pytest.mark.parametrize("value", [0, True, 1.0, float("nan"), float("inf")])
def test_empty_or_reversed_ranges_do_not_hide_numeric_type_errors(expression, value):
    tree = ast.parse(expression, mode="eval")
    original = ast.dump(tree, include_attributes=True)
    assert vector._string_intervals(tree)[1:] == ((), ())
    series = {"timestamp": [None, "c", value]}
    assert vector.try_evaluate_formula_vectorized(tree, series, 3) is None
    with pytest.raises(TypeError):
        evaluate_formula_expression(tree, {}, series=series, index=2)
    assert ast.dump(tree, include_attributes=True) == original
