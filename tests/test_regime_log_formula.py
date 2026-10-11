"""R01 independent formula/security/quality golden cases and R02 precision boundary.

Expected log values use Python Decimal at 100 decimal digits, independently of
production safe_ln; tiny-return tolerances use ULPs rather than absolute epsilon.
"""
from __future__ import annotations

import json
import math
from decimal import Decimal, localcontext

import pytest

from ati_shared_sdk.common.strategy_semantics.regime_indicators import stable_log_return
from ati_shared_sdk.common.workflow_runtime.formula_feature_engine import (
    FORMULA_SAFE_LOG_DEFINITION_VERSION,
    FORMULA_SAFE_LOG_EXPRESSION_VERSION,
    FormulaFeatureCompilationError,
    FormulaFeatureInputError,
    FormulaFeatureLimits,
    analyze_formula_feature,
    compile_formula_features,
    evaluate_formula_expression,
    evaluate_formula_expression_with_quality,
    evaluate_formula_features,
    get_formula_feature_dsl_contract,
    list_formula_feature_functions,
)


@pytest.mark.parametrize("value", [1.0, math.e, 100.0, math.nextafter(1.0, 0.0), math.nextafter(1.0, math.inf), 5e-324, 1.7976931348623157e308])
def test_ln_and_log_share_independent_high_precision_goldens(value: float) -> None:
    with localcontext() as context:
        context.prec = 100
        expected = float(Decimal.from_float(value).ln())
    results = [evaluate_formula_expression_with_quality(f"{name}(close)", {"close": value}) for name in ("ln", "log")]
    assert results[0] == results[1]
    assert results[0]["status"] == "valid"
    assert results[0]["reason"] is None
    assert results[0]["value"] == pytest.approx(expected, abs=2 * math.ulp(expected), rel=0)
    assert math.isfinite(results[0]["value"])
    json.dumps(results[0], allow_nan=False)


@pytest.mark.parametrize("value,reason", [(None, "missing_input"), (0, "domain_error"), (-0.0, "domain_error"), (-1, "domain_error"), (math.nan, "non_finite_input"), (math.inf, "non_finite_input"), (-math.inf, "non_finite_input"), (10**1000, "non_finite_input")])
def test_bad_data_is_row_quality_not_a_batch_exception(value: object, reason: str) -> None:
    diagnostics: dict = {}
    rows = evaluate_formula_features(
        [{"close": 1.0}, {"close": value}, {"close": math.e}],
        {"derivedFeatures": {"a": "ln(close)", "b": "log(close)"}},
        diagnostics=diagnostics,
    )
    assert [row["a"] for row in rows] == [0.0, None, 1.0]
    assert [row["b"] for row in rows] == [0.0, None, 1.0]
    assert diagnostics["a"] == diagnostics["b"]
    assert diagnostics["a"][1]["status"] == "invalid"
    assert diagnostics["a"][1]["reasons"] == [reason]
    json.dumps(diagnostics, allow_nan=False)


@pytest.mark.parametrize("expression", ["ln(null)", "log(null)", "ln(None)"])
def test_null_literal_has_no_dependency_and_propagates(expression: str) -> None:
    analysis = analyze_formula_feature({}, "x", expression)
    assert analysis["dependencies"] == []
    assert analysis["requiredBars"] == 1
    assert evaluate_formula_expression_with_quality(expression, {})["reason"] == "missing_input"


def test_missing_declared_raw_input_is_missing_input() -> None:
    result = evaluate_formula_expression_with_quality("ln(close)", {})
    assert result["value"] is None
    assert result["reason"] == "missing_input"


@pytest.mark.parametrize("expression", ["ln()", "ln(1, 2)", "log(1, 10)", "ln(value=1)", "log(*[1])"])
def test_arity_and_keyword_arguments_fail_at_compile_with_path(expression: str) -> None:
    with pytest.raises(FormulaFeatureCompilationError) as error:
        compile_formula_features({"derivedFeatures": {"x": expression}})
    assert error.value.code == "derived_feature_expression_invalid"
    assert error.value.path == "derivedFeatures.x"


@pytest.mark.parametrize("expression", ["ln('1')", "log(True)", "ln(False)", "ln(symbol)", "ln(close > 0)", "ln(True + 1)"])
def test_static_non_numeric_arguments_are_rejected(expression: str) -> None:
    with pytest.raises(FormulaFeatureCompilationError) as error:
        analyze_formula_feature({}, "x", expression)
    assert error.value.code == "derived_feature_type_invalid"


@pytest.mark.parametrize("value", [True, False, "1", [], {}, 1 + 2j])
def test_malformed_runtime_numbers_are_not_silently_coerced(value: object) -> None:
    with pytest.raises(FormulaFeatureInputError) as error:
        evaluate_formula_features([{"close": value}], {"derivedFeatures": {"x": "ln(close)"}})
    assert error.value.code == "derived_feature_input_type_invalid"
    assert error.value.path == "rows[0].close"


@pytest.mark.parametrize("expression", [
    "ln(unknown)", "ln(close)[1]", "ln(close)[-True]", "ln(close)[-1.0]", "ln(close)[0:1]",
    "ln(__import__('os').getcwd())", "ln(open('/etc/passwd'))", "ln(bar.__class__)",
    "ln(close.__class__)", "ln((lambda: 1)())", "ln([x for x in close])", "ln((x := 1))",
    "math.log(close)", "ln(close ** 2)", "ln(close // 2)", "ln({'x': 1})",
])
def test_log_extension_does_not_expand_the_ast_sandbox(expression: str) -> None:
    with pytest.raises(FormulaFeatureCompilationError):
        analyze_formula_feature({}, "x", expression)


@pytest.mark.parametrize("expression", ["ln()", "ln(1, 2)", "ln(x=1)", "ln(close ** 2)", "ln(bar.__class__)", "ln(__import__('os'))"])
def test_uncompiled_evaluator_rejects_invalid_call_and_operator_syntax(expression: str) -> None:
    with pytest.raises(ValueError):
        evaluate_formula_expression(expression, {"close": 1.0})


def test_lagged_completed_log_keeps_source_dependency_and_availability() -> None:
    times = ["2026-10-09T09:31:00Z", "2026-10-09T09:32:00Z", "2026-10-09T09:33:00Z"]
    rows = [{"close": value, "availableAt": time} for value, time in zip((1.0, math.e, 100.0), times)]
    diagnostics: dict = {}
    result = evaluate_formula_features(rows, {"derivedFeatures": {"x": "ln(close)[-1]"}}, diagnostics=diagnostics)
    assert [row["x"] for row in result] == [None, 0.0, 1.0]
    assert [item["availableAt"] for item in diagnostics["x"]] == [None, times[0], times[1]]
    assert diagnostics["x"][0]["reason"] == "insufficient_history"
    assert diagnostics["x"][0]["status"] == "warmup"
    event = diagnostics["x"][2]["functionDiagnostics"][0]
    assert event["sourceIndex"] == 1
    assert event["sourceIndices"] == [1]
    assert event["dependencies"] == ["close"]
    analysis = analyze_formula_feature({}, "x", "ln(close)[-1]")
    assert analysis["dependencies"] == ["close"]
    assert analysis["requiredBars"] == 2
    assert analysis["expressionVersion"] == FORMULA_SAFE_LOG_EXPRESSION_VERSION


def test_constant_log_has_no_result_before_the_beginning_of_history() -> None:
    rows = evaluate_formula_features([{}, {}], {"derivedFeatures": {"x": "ln(1)[-1]"}})
    assert [row["x"] for row in rows] == [None, 0.0]


def test_cumulative_history_and_transitive_budget_are_exact_for_new_extension() -> None:
    config = {"derivedFeatures": {"a": "close[-2][-3]", "x": "ln(a)[-4]", "y": "rolling_mean(x, 3)[-1]"}}
    compiled = {item.name: item.analysis.as_dict() for item in compile_formula_features(config)}
    assert compiled["x"]["requiredBars"] == 10
    assert compiled["y"]["requiredBars"] == 13
    assert analyze_formula_feature({}, "x", "ln(rolling_mean(close, 5))[-3]")["requiredBars"] == 8
    with pytest.raises(FormulaFeatureCompilationError) as error:
        compile_formula_features({"derivedFeatures": {"x": "ln(close[-5])[-5]"}}, limits=FormulaFeatureLimits(max_lookback_bars=10))
    assert error.value.code == "derived_feature_lookback_limit_exceeded"
    assert analyze_formula_feature({}, "x", "ln(close)[-9999]")["requiredBars"] == 10000
    with pytest.raises(FormulaFeatureCompilationError):
        analyze_formula_feature({}, "x", "ln(close)[-10000]")


def test_lagged_expression_is_prefix_invariant_and_does_not_read_future_revision() -> None:
    rows = [{"close": v, "availableAt": f"2026-10-09T09:{i+31}:00Z"} for i, v in enumerate([1.0, 2.0, 3.0, 4.0])]
    rows[2]["revisionAvailableAt"] = "2026-10-09T10:00:00Z"
    config = {"derivedFeatures": {"x": "ln(close)[-1]"}}
    complete = evaluate_formula_features(rows, config)
    assert evaluate_formula_features(rows[:3], config) == complete[:3]
    evidence: dict = {}
    evaluate_formula_features(rows, config, diagnostics=evidence)
    assert evidence["x"][2]["availableAt"] == rows[1]["availableAt"]
    assert evidence["x"][3]["availableAt"] == "2026-10-09T10:00:00Z"


@pytest.mark.parametrize("expression", ["not (ln(close) > 0)", "ln(close) > 0 or True", "not ln(close) == 0"])
def test_invalid_log_never_satisfies_filters_even_when_negated(expression: str) -> None:
    rows = [{"close": 0}]
    config = {"derivedFeatures": {"x": expression}}
    assert evaluate_formula_features(rows, config)[0]["x"] is False
    assert evaluate_formula_features(rows, config, diagnostics={})[0]["x"] is False


def test_all_quality_reasons_are_retained_with_deterministic_priority() -> None:
    evidence = evaluate_formula_expression_with_quality("ln(close) + log(open)", {"close": 0, "open": math.inf})
    assert evidence["value"] is None
    assert evidence["reason"] == "non_finite_input"
    assert evidence["reasons"] == ["non_finite_input", "domain_error"]


def test_discovery_includes_alias_signature_history_domain_and_version() -> None:
    catalog = {item["name"]: item for item in list_formula_feature_functions()}
    for name in ("ln", "log"):
        assert catalog[name]["signature"] == f"{name}(value)"
        assert catalog[name]["argumentTypes"] == ["number"]
        assert catalog[name]["resultType"] == "number"
        assert catalog[name]["canonicalName"] == "ln"
        assert catalog[name]["definitionVersion"] == FORMULA_SAFE_LOG_DEFINITION_VERSION
        assert catalog[name]["history"]["additionalBars"] == 0
        assert catalog[name]["nullable"] is True
    contract = get_formula_feature_dsl_contract()
    assert contract["languageVersion"] == "feature_formula.v2"
    assert contract["schemaVersion"] == "formula_feature_expression.v1"
    assert any(item["version"] == FORMULA_SAFE_LOG_EXPRESSION_VERSION for item in contract["expressionExtensions"])
    assert any(item["expression"] == "ln(close)" for item in contract["examples"])


def test_ordinary_formula_is_not_rewritten_as_a_stable_return() -> None:
    previous = float(2**60)
    current = previous + 2**8
    expected = math.log1p(2**-52)
    ordinary = evaluate_formula_expression("ln(close) - ln(open)", {"open": previous, "close": current})
    stable = stable_log_return(previous, current)["value"]
    assert ordinary == math.log(current) - math.log(previous) == 0.0
    assert stable != 0.0
    assert abs(stable - expected) <= math.ulp(expected)


def test_legacy_arithmetic_null_filter_and_metadata_are_unchanged() -> None:
    config = {"derivedFeatures": {"x": "not (close > 0)", "y": "rolling_sum(close, 2)", "z": "abs(close) + 1"}}
    rows = [{"close": None}, {"close": 2.0}]
    assert evaluate_formula_features(rows, config) == [
        {"close": None, "x": True, "y": None, "z": None},
        {"close": 2.0, "x": False, "y": None, "z": 3.0},
    ]
    assert "expressionVersion" not in analyze_formula_feature({}, "z", "abs(close) + 1")


def test_overflow_evaluating_numeric_argument_is_row_numeric_failure() -> None:
    expression = "ln(" + str(10**1000) + " + close)"
    compile_formula_features({"derivedFeatures": {"x": expression}})
    evidence = evaluate_formula_expression_with_quality(expression, {"close": 1.0})
    assert evidence["value"] is None
    assert evidence["reason"] == "numeric_failure"


def test_availability_accounts_for_non_log_dependencies_of_expression() -> None:
    times = ["2026-10-09T09:31:00Z", "2026-10-09T09:32:00Z"]
    evidence = evaluate_formula_expression_with_quality(
        "ln(close[-1]) + open", {"close": 100, "open": 100},
        series={"close": [1, 100], "open": [1, 100], "availableAt": times}, index=1,
    )
    assert evidence["value"] == 100
    assert evidence["functionDiagnostics"][0]["availableAt"] == times[0]
    assert evidence["availableAt"] == times[1]


def test_log_of_window_reads_all_source_availability_and_reports_warmup() -> None:
    times = ["2026-10-09T09:31:00Z", "2026-10-09T09:32:00Z"]
    series = {"close": [1, 100], "availableAt": times}
    early = evaluate_formula_expression_with_quality("ln(rolling_mean(close, 2))", {"close": 1}, series=series, index=0)
    final = evaluate_formula_expression_with_quality("ln(rolling_mean(close, 2))", {"close": 100}, series=series, index=1)
    assert early["reason"] == "insufficient_history"
    assert final["availableAt"] == times[1]
    assert final["functionDiagnostics"][0]["sourceIndices"] == [0, 1]


def test_derived_log_quality_propagates_through_lagged_aliases_and_negation() -> None:
    times = ["2026-10-09T09:31:00Z", "2026-10-09T09:32:00Z", "2026-10-09T09:33:00Z"]
    rows = [{"close": value, "availableAt": time} for value, time in zip((0, math.e, 100), times)]
    config = {"derivedFeatures": {"x": "ln(close)[-1]", "allowed": "not(x > 0)", "lagged": "x[-1] + 1"}}
    evidence: dict = {}
    result = evaluate_formula_features(rows, config, diagnostics=evidence)
    assert [row["allowed"] for row in result] == [False, False, False]
    assert result == evaluate_formula_features(rows, config)
    assert evidence["allowed"][1]["reason"] == "domain_error"
    assert evidence["allowed"][2]["availableAt"] == times[1]
    assert evidence["lagged"][2]["availableAt"] == times[0]
    assert evidence["lagged"][2]["reason"] == "domain_error"


def test_zero_float_history_offset_is_not_an_integer_literal() -> None:
    with pytest.raises(FormulaFeatureCompilationError) as error:
        analyze_formula_feature({}, "x", "ln(close)[0.0]")
    assert error.value.code == "derived_feature_history_offset_invalid"


def test_availability_normalizes_timezones_before_comparison() -> None:
    evidence = evaluate_formula_expression_with_quality(
        "ln(close) + open[-1]", {"close": 1, "open": 1},
        series={"close": [1, 1], "open": [1, 1], "availableAt": ["2026-10-09T04:00:00-05:00", "2026-10-09T08:30:00Z"]}, index=1,
    )
    assert evidence["availableAt"] == "2026-10-09T09:00:00Z"


def test_rolling_log_alias_preserves_underlying_domain_reason() -> None:
    diagnostics: dict = {}
    evaluate_formula_features(
        [{"close": 0}, {"close": math.e}],
        {"derivedFeatures": {"x": "ln(close)", "y": "ln(rolling_mean(x, 2))"}},
        diagnostics=diagnostics,
    )
    assert diagnostics["y"][1]["reason"] == "domain_error"
    assert diagnostics["y"][1]["reasons"] == ["domain_error", "missing_input"]


@pytest.mark.parametrize("reason", ["zero_variance", "discontinuity_reset", "invalid_fluctuation", "future_custom_reason"])
def test_generic_regime_source_quality_is_inherited_without_log_attribution(reason: str) -> None:
    source = {"x": [{"value": None, "status": "invalid", "reason": reason, "reasons": [reason], "definitionVersion": "variance_ratio_population_v1", "availableAt": "2026-10-09T09:31:00Z"}]}
    evidence = evaluate_formula_expression_with_quality("not(x > 0)", {"x": None}, index=0, source_quality=source)
    assert evidence["value"] is False
    assert evidence["reason"] == reason
    assert evidence["status"] == "invalid"
    assert evidence["functionVersions"] == ["variance_ratio_population_v1"]
    assert evidence["functionDiagnostics"][0]["function"] == "source_feature"


def test_generic_null_without_log_evidence_reports_warmup() -> None:
    evidence = evaluate_formula_expression_with_quality("close[-1]", {"close": 100}, index=0)
    assert evidence["value"] is None
    assert evidence["status"] == "warmup"
    assert evidence["reason"] == "insufficient_history"


def test_invalid_source_evidence_cannot_leak_a_stale_numeric_value() -> None:
    evidence = evaluate_formula_expression_with_quality(
        "x + 1", {"x": 100.0}, index=0,
        source_quality={"x": [{"status": "invalid", "reason": "zero_variance", "reasons": ["zero_variance"]}]},
    )
    assert evidence["value"] is None
    assert evidence["reason"] == "zero_variance"
