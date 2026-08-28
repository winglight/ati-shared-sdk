from __future__ import annotations

from copy import deepcopy

import pytest

from ati_shared_sdk.common.workflow_runtime.formula_feature_engine import (
    FormulaFeatureCompilationError,
    FormulaFeatureLimits,
    FormulaSessionContext,
    analyze_formula_feature,
    compile_formula_features,
    evaluate_formula_features,
    get_formula_feature_dsl_contract,
    list_formula_feature_fields,
    list_formula_feature_functions,
    mean_by_session_time,
)
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    _compile_derived_features,
    _evaluate_derived_feature_expression,
)


def test_registry_search_dtos_include_ui_metadata() -> None:
    fields = list_formula_feature_fields("vol")
    functions = list_formula_feature_functions("session")

    assert fields == [
        {
            "key": "volume",
            "name": "volume",
            "description": "Bar volume.",
            "resultType": "number",
            "isSeries": True,
        }
    ]
    assert len(functions) == 1
    assert {"key", "name", "description", "signature", "argumentTypes", "resultType"} <= functions[0].keys()
    assert get_formula_feature_dsl_contract()["schemaVersion"] == "formula_feature_expression.v1"
    assert get_formula_feature_dsl_contract()["languageVersion"] == "feature_formula.v2"


@pytest.mark.parametrize(
    "expression",
    (
        "__import__('os')",
        "bar.__class__",
        "(lambda value: value)(close)",
        "[value for value in close]",
        "(value := close)",
    ),
)
def test_formula_sandbox_rejects_escape_and_executable_syntax(expression: str) -> None:
    with pytest.raises(FormulaFeatureCompilationError) as error:
        analyze_formula_feature({}, "unsafe", expression)
    assert error.value.code == "derived_feature_expression_invalid"


def test_arithmetic_parentheses_types_missing_values_and_zero_division() -> None:
    config = {
        "derivedFeatures": {
            "mid": "(high + low) / 2",
            "ratio": "mid / volume",
        }
    }
    rows = evaluate_formula_features(
        [
            {"high": 12.0, "low": 8.0, "volume": 5.0},
            {"high": 14.0, "low": None, "volume": 0.0},
        ],
        config,
    )

    assert rows[0]["mid"] == 10.0
    assert rows[0]["ratio"] == 2.0
    assert rows[1]["mid"] is None
    assert rows[1]["ratio"] is None

    with pytest.raises(FormulaFeatureCompilationError) as error:
        compile_formula_features({"derivedFeatures": {"invalid": "symbol + 1"}})
    assert error.value.code == "derived_feature_type_invalid"


def test_floor_and_ceil_materialize_fixed_absolute_price_grids() -> None:
    rows = evaluate_formula_features(
        [{"close": 2347.8}, {"close": 2500.0}],
        {
            "derivedFeatures": {
                "lower100": "floor(close / 100) * 100",
                "upper100": "ceil(close / 100) * 100",
                "lower250": "floor(close / 250) * 250",
                "upper250": "ceil(close / 250) * 250",
            }
        },
    )

    assert rows[0] == {
        "close": 2347.8,
        "lower100": 2300,
        "upper100": 2400,
        "lower250": 2250,
        "upper250": 2500,
    }
    assert rows[1]["lower100"] == rows[1]["upper100"] == 2500
    assert rows[1]["lower250"] == rows[1]["upper250"] == 2500

    contract = get_formula_feature_dsl_contract()
    assert {"floor", "ceil"} <= {item["name"] for item in contract["functions"]}


def test_count_true_materializes_a_strict_boolean_match_count() -> None:
    rows = evaluate_formula_features(
        [{"close": 101.0, "open": 100.0, "volume": 10.0}],
        {
            "derivedFeatures": {
                "priceUp": "close > open",
                "hasVolume": "volume > 0",
                "isFlat": "close == open",
                "matchCount": "count_true(priceUp, hasVolume, isFlat, False)",
            }
        },
    )

    assert rows[0]["matchCount"] == 2
    definition = next(
        item
        for item in get_formula_feature_dsl_contract()["functions"]
        if item["name"] == "count_true"
    )
    assert definition["argumentTypes"] == ["boolean", "...boolean"]
    assert definition["resultType"] == "number"

    with pytest.raises(FormulaFeatureCompilationError) as error:
        compile_formula_features(
            {"derivedFeatures": {"invalid": "count_true(close > open, volume)"}}
        )
    assert error.value.code == "derived_feature_type_invalid"


def test_time_window_formula_uses_json_safe_single_quoted_literals() -> None:
    expression = (
        "(time >= '09:40' and time <= '11:30') or "
        "(time >= '13:30' and time <= '15:45')"
    )

    rows = evaluate_formula_features(
        [{"time": "10:15"}, {"time": "12:15"}, {"time": "14:00"}],
        {"derivedFeatures": {"validTradingSession": expression}},
    )

    assert [row["validTradingSession"] for row in rows] == [True, False, True]


def test_bar_index_is_a_causal_formula_field_and_is_materialized_for_each_row() -> None:
    result = evaluate_formula_features(
        [{"close": 100.0} for _ in range(51)],
        {"derivedFeatures": {"hasWarmup": "barIndex >= 49"}},
    )

    assert result[48]["barIndex"] == 48
    assert result[48]["hasWarmup"] is False
    assert result[49]["barIndex"] == 49
    assert result[49]["hasWarmup"] is True
    analysis = analyze_formula_feature({}, "hasWarmup", "barIndex >= 49")
    assert analysis["outputType"] == "boolean"
    assert any(
        field["name"] == "barIndex"
        for field in get_formula_feature_dsl_contract()["fields"]
    )


def test_complete_rolling_window_functions_replace_manual_history_expansion() -> None:
    rows = [{"close": value} for value in (1.0, 2.0, 3.0, 4.0, 5.0)]
    result = evaluate_formula_features(
        rows,
        {
            "derivedFeatures": {
                "squared": "close * close",
                "sum3": "rolling_sum(close, 3)",
                "mean3": "rolling_mean(close, 3)",
                "std3": "rolling_std(close, 3)",
                "wma3": "rolling_wma(close, 3)",
                "squareSum3": "rolling_sum(squared, 3)",
            }
        },
    )

    assert result[1]["sum3"] is None
    assert result[-1]["sum3"] == pytest.approx(12.0)
    assert result[-1]["mean3"] == pytest.approx(4.0)
    assert result[-1]["std3"] == pytest.approx((2.0 / 3.0) ** 0.5)
    assert result[-1]["wma3"] == pytest.approx((3.0 + 8.0 + 15.0) / 6.0)
    assert result[-1]["squareSum3"] == pytest.approx(50.0)

    contract = get_formula_feature_dsl_contract()
    function_names = {item["name"] for item in contract["functions"]}
    assert {"rolling_sum", "rolling_mean", "rolling_std", "rolling_wma"} <= function_names
    analysis = analyze_formula_feature({}, "sum65", "rolling_sum(close, 65)")
    assert analysis["minimumWarmupBars"] == 64
    assert compile_formula_features({"derivedFeatures": {"sum65": "rolling_sum(close, 65)"}})[0].analysis.ast_nodes < 10


def test_dependency_topological_order_and_cycle_path() -> None:
    compiled = compile_formula_features(
        {"derivedFeatures": {"c": "b + 1", "a": "close + 1", "b": "a + 1"}}
    )
    assert [item.name for item in compiled] == ["a", "b", "c"]

    with pytest.raises(FormulaFeatureCompilationError) as error:
        compile_formula_features({"derivedFeatures": {"a": "b + 1", "b": "c + 1", "c": "a + 1"}})
    assert error.value.code == "derived_feature_dependency_cycle"
    assert "a -> b -> c -> a" in str(error.value)


def _session_rows(session_count: int = 21) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for day in range(1, session_count + 1):
        session_id = f"2026-03-{day:02d}"
        rows.extend(
            (
                {"sessionId": session_id, "sessionBucket": "09:35", "sessionCumVolume": day * 100.0},
                {"sessionId": session_id, "sessionBucket": "09:40", "sessionCumVolume": day * 150.0},
            )
        )
    return rows


def test_rvol_20_session_fixture_and_pending_history_policy() -> None:
    rows = _session_rows()
    context = FormulaSessionContext.from_rows(rows)
    result = evaluate_formula_features(
        rows,
        {
            "featureOutputs": ["sessionCumVolume"],
            "derivedFeatures": {
                "rvol20": "sessionCumVolume / mean_by_session_time(sessionCumVolume, 20)"
            },
        },
        session_context=context,
    )

    assert all(row["rvol20"] is None for row in result[:40])
    assert result[40]["rvol20"] == pytest.approx(2100.0 / 1050.0)
    assert result[41]["rvol20"] == pytest.approx(3150.0 / 1575.0)

    analysis = analyze_formula_feature(
        {"featureOutputs": ["sessionCumVolume"]},
        "rvol20",
        "sessionCumVolume / mean_by_session_time(sessionCumVolume, 20)",
    )
    assert analysis["requiredLookbackSessions"] == 20


def test_session_mean_uses_exchange_bucket_and_skips_noncomparable_early_close() -> None:
    values = [100.0, 200.0, 300.0, 400.0]
    context = FormulaSessionContext(
        session_ids=("regular-1", "early-close", "regular-2", "current"),
        bucket_keys=("15:55", "12:55", "15:55", "15:55"),
        timezone="America/New_York",
    )

    assert mean_by_session_time(values, 2, context=context, index=3) == 200.0
    assert mean_by_session_time(values, 3, context=context, index=3) is None


def test_session_mean_is_dst_safe_when_calendar_bucket_is_stable() -> None:
    context = FormulaSessionContext(
        session_ids=("2026-03-06", "2026-03-09", "2026-03-10"),
        bucket_keys=("09:35", "09:35", "09:35"),
        timezone="America/New_York",
    )
    assert mean_by_session_time([100.0, 200.0, 300.0], 2, context=context, index=2) == 150.0


def test_workflow_compatibility_aliases_and_screener_consumer_have_parity() -> None:
    config = {"derivedFeatures": {"range": "high - low", "scaled": "range / 2"}}
    rows = [{"high": 12.0, "low": 8.0}, {"high": 15.0, "low": 9.0}]
    screener_rows = evaluate_formula_features(rows, config)

    series = {"high": [12.0, 15.0], "low": [8.0, 9.0]}
    workflow_rows = deepcopy(rows)
    for compiled in _compile_derived_features(config):
        computed = []
        for index, row in enumerate(workflow_rows):
            value = _evaluate_derived_feature_expression(
                compiled.arithmetic_code or compiled.tree,
                row,
                series=series,
                index=index,
            )
            row[compiled.name] = value
            computed.append(value)
        series[compiled.name] = computed

    assert workflow_rows == screener_rows


def test_cost_and_lookback_budgets_are_rejected_with_stable_codes() -> None:
    with pytest.raises(FormulaFeatureCompilationError) as error:
        compile_formula_features(
            {"derivedFeatures": {"tooLong": "close + 1"}},
            limits=FormulaFeatureLimits(max_expression_length=5),
        )
    assert error.value.code == "derived_feature_expression_too_long"

    with pytest.raises(FormulaFeatureCompilationError) as error:
        compile_formula_features(
            {"derivedFeatures": {"tooDeep": "close + close + close"}},
            limits=FormulaFeatureLimits(max_ast_nodes=4),
        )
    assert error.value.code == "derived_feature_cost_limit_exceeded"

    with pytest.raises(FormulaFeatureCompilationError) as error:
        compile_formula_features(
            {"featureOutputs": ["sessionCumVolume"], "derivedFeatures": {"tooMany": "mean_by_session_time(sessionCumVolume, 21)"}},
            limits=FormulaFeatureLimits(max_lookback_sessions=20),
        )
    assert error.value.code == "derived_feature_lookback_limit_exceeded"
