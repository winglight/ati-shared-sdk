"""A multi-year declared calendar fits without relaxing sandbox/cost limits."""
import ast
import pytest

from ati_shared_sdk.common.workflow_runtime.formula_feature_engine import (
    FormulaFeatureCompilationError, FormulaFeatureLimits,
    analyze_formula_feature, evaluate_formula_features, get_formula_feature_dsl_contract,
)


def test_eighty_two_part_calendar_compiles_and_evaluates_original_boolean_union():
    names = [f'cashSessionPart{i}' for i in range(82)]
    expression = ' or '.join(names)
    config = {'featureTypes': {key: 'boolean' for key in names},
              'derivedFeatures': {'cashRth': expression}}
    analysis = analyze_formula_feature(config, 'cashRth', expression)
    assert len(analysis['dependencies']) == 82
    assert sum(1 for _ in ast.walk(ast.parse(expression, mode='eval'))) <= 256
    rows = evaluate_formula_features([
        dict.fromkeys(names, False), {**dict.fromkeys(names, False), names[-1]: True},
    ], config)
    assert [row['cashRth'] for row in rows] == [False, True]
    assert get_formula_feature_dsl_contract()['limits']['maxDependencies'] == 128


def test_explicit_operator_dependency_cap_is_still_enforced():
    names = [f'part{i}' for i in range(65)]
    with pytest.raises(FormulaFeatureCompilationError) as failure:
        analyze_formula_feature({'featureTypes': dict.fromkeys(names, 'boolean')},
            'cashRth', ' or '.join(names), limits=FormulaFeatureLimits(max_dependencies=64))
    assert failure.value.code == 'derived_feature_dependency_limit_exceeded'


def test_calendar_capacity_does_not_disable_ast_cost_cap():
    names = [f'part{i}' for i in range(128)]
    with pytest.raises(FormulaFeatureCompilationError) as failure:
        analyze_formula_feature({'featureTypes': dict.fromkeys(names, 'boolean')},
            'cashRth', ' or '.join(names))
    assert failure.value.code == 'derived_feature_cost_limit_exceeded'
