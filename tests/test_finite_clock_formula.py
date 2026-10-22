"""Finite suffix proof must reject anything with unproved history/side effects."""

import ast
from dataclasses import replace

import pytest

from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.finite_clock_formula import finite_clock_formula_history


def config(expression="input.time < input.time[-1]"):
    return {
        "version": "indicator_pack.v3",
        "computations": [
            {
                "id": "clock",
                "kind": "formula",
                "implementation": {"name": "feature_formula", "version": "2.0.0"},
                "inputs": {"time": {"type": "series", "ref": "bar.time"}},
                "parameters": {"language": "feature_formula.v2", "expression": expression},
                "outputs": {"value": "newDay"},
                "condition": {"type": "always"},
            }
        ],
    }


@pytest.mark.parametrize(
    "expression,history",
    [
        ("input.time == '09:30:00'", 0),
        ("input.time < input.time[-1]", 1),
        ("input.time[-2] < input.time[-4]", 4),
        ("not (input.time >= '09:30:00' and input.time < '16:00:00')", 0),
        ("(input.time == '09:30:00')[-4] == True", 4),
        ("input.time[-64] == input.time", 64),
        ("True or False", 0),
    ],
)
def test_admits_exact_clock_and_boolean_dependencies(expression, history):
    plan = ComputationCompiler().compile(config(expression))
    original = ast.dump(plan.computations[0].formula_tree, include_attributes=True)
    assert finite_clock_formula_history(plan) == history
    assert ast.dump(plan.computations[0].formula_tree, include_attributes=True) == original


@pytest.mark.parametrize(
    "expression",
    [
        "input.time[-65]",
        "input.time[1]",
        "input.time[-1.0]",
        "rolling_mean(close, 3)",
        "barIndex > 3",
        "bar.barIndex > 3",
        "input.time + 'x'",
        "input.time < True",
        "input.time < 42",
        "ln(close)",
        "close > 1",
        "frame",
        "unknown == 'x'",
        "count_true(input.time == 'x')",
        "input.time.__class__",
    ],
)
def test_unproved_or_numeric_syntax_declines(expression):
    plan = ComputationCompiler().compile(config())
    plan = replace(
        plan,
        computations=(
            replace(plan.computations[0], formula_tree=ast.parse(expression, mode="eval")),
        ),
    )
    assert finite_clock_formula_history(plan) is None


@pytest.mark.parametrize("lag,expected", [(1, 2), (63, 64), (64, None)])
def test_feature_alias_lags_compose_in_raw_row_coordinates(lag, expected):
    cfg = config()
    cfg["computations"].append(
        {
            "id": "lagged",
            "kind": "formula",
            "implementation": {"name": "feature_formula", "version": "2.0.0"},
            "inputs": {"previous": {"type": "series", "ref": "feature.newDay"}},
            "parameters": {
                "language": "feature_formula.v2",
                "expression": f"input.previous[-{lag}] == True",
            },
            "outputs": {"value": "laggedDay"},
            "condition": {"type": "always"},
        }
    )
    assert finite_clock_formula_history(ComputationCompiler().compile(cfg)) == expected


def test_recursive_indicators_nonclock_inputs_and_conditions_decline():
    plan = ComputationCompiler().compile(config())
    item = plan.computations[0]
    assert finite_clock_formula_history(replace(plan, source_version="indicator_pack.v2")) is None
    assert finite_clock_formula_history(replace(plan, computations=())) is None
    for mutated in (
        replace(item, kind="indicator", implementation_name="ema"),
        replace(item, implementation_version="future"),
        replace(item, condition=replace(item.condition, condition_type="expression")),
        replace(item, inputs={"time": replace(item.inputs["time"], refs=("bar.barIndex",))}),
        replace(item, inputs={"time": replace(item.inputs["time"], refs=("bar.close",))}),
    ):
        assert finite_clock_formula_history(replace(plan, computations=(mutated,))) is None
