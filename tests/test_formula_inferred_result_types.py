from copy import deepcopy

import pytest

from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_contracts import ComputationConfigError
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.formula_feature_engine import (
    FormulaFeatureCompilationError,
    analyze_formula_feature,
    compile_formula_features,
    evaluate_formula_features,
)


def _boji_config(expression="input.selected"):
    # Original rejected computation: the selected band arrives from a state
    # machine via row_merge, not a raw bar field with a static type entry.
    return {
        "version": "computation_transform.v1",
        "computations": [{
            "id": "boji_level", "kind": "formula",
            "implementation": {"name": "feature_formula", "version": "2.0.0"},
            "inputs": {"selected": {"type": "series", "ref": "source.bojiSelectedValue"}},
            "parameters": {"expression": expression, "language": "feature_formula.v2"},
            "condition": {"type": "always"},
            "outputs": {"value": "bojiLevelValue"},
        }],
    }


def test_original_boji_selected_nullable_source_is_preserved_without_coercion():
    config = _boji_config()
    original = deepcopy(config)
    plan = ComputationCompiler().compile(config)
    values = [None, 20123.25, 20117.5, None, 0.0]
    rows = [{"bojiSelectedValue": value} for value in values]
    result = ComputationExecutor().execute(plan, rows, variables={}, node_config=config)
    actual = [row["bojiLevelValue"] for row in result.feature_rows]
    assert actual == values
    assert [type(value) for value in actual] == [type(value) for value in values]
    assert config == original == plan.canonical_config


@pytest.mark.parametrize(("expression", "expected_type"), [
    ("selected", "unknown"), ("selected[-1]", "unknown"),
    ("close", "number"), ("flag and close > 0", "boolean"),
])
def test_unknown_result_type_is_not_a_proven_type_conflict(expression, expected_type):
    config = {"features": [{"outputs": ["selected", "flag"]}],
              "featureTypes": {"selected": "unknown", "flag": "boolean"}}
    assert analyze_formula_feature(config, "result", expression)["outputType"] == expected_type


def test_derived_boolean_alias_chain_retains_type_and_values():
    config = {"derivedFeatures": {"copyFlag": "positive and volume > 0", "positive": "close > 0", "ready": "copyFlag and volume > 0"}}
    plan = compile_formula_features(config)
    assert all(item.analysis.output_type == "boolean" for item in plan)
    rows = evaluate_formula_features([{"close": 2, "volume": 10}, {"close": -1, "volume": 10}], config)
    assert [row["ready"] for row in rows] == [True, False]


def test_unknown_identity_alias_chain_does_not_invent_a_type():
    config = {"features": [{"outputs": ["selected"]}],
              "featureTypes": {"selected": "unknown"},
              "derivedFeatures": {"second": "first", "first": "selected"}}
    plan = compile_formula_features(config)
    assert all(item.analysis.output_type == "unknown" for item in plan)
    rows = evaluate_formula_features([{"selected": None}, {"selected": 12.5}], config)
    assert [row["second"] for row in rows] == [None, 12.5]


@pytest.mark.parametrize("expression", ["flag + 1", "not close", "symbol + 1", "flag > close", "count_true(close)", "symbol", "True", "None"])
def test_known_invalid_operand_types_still_fail(expression):
    config = {"features": [{"outputs": ["flag"]}], "featureTypes": {"flag": "boolean"}}
    with pytest.raises(FormulaFeatureCompilationError) as error:
        analyze_formula_feature(config, "invalid", expression)
    assert error.value.code == "derived_feature_type_invalid"


def test_unknown_source_identity_does_not_become_boolean_condition():
    config = _boji_config()
    config["computations"][0]["condition"] = {"type": "expression", "expression": "input.selected"}
    with pytest.raises(ComputationConfigError, match="must return boolean"):
        ComputationCompiler().compile(config)


def test_original_boji_transform_config_compiles_without_changes():
    import json
    from pathlib import Path
    config = json.loads((Path(__file__).parent / "fixtures" / "boji_selected_transform.json").read_text())
    plan = ComputationCompiler().compile(config)
    assert [item.computation_id for item in plan.computations] == ["boji_level", "ema_cross_exclusion"]
    assert plan.canonical_config == config
