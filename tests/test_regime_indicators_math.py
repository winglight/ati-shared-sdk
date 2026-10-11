"""Independent rational/Decimal reference and immutable public-contract goldens.

Run: PYTHONPATH=src python -m pytest tests/test_regime_indicators_math.py -q
The reference routines do not call any production numerical implementation.
"""
from __future__ import annotations

from decimal import Decimal, localcontext
from fractions import Fraction
import hashlib
import json
import math
import random
import sys

import pytest

from ati_shared_sdk.common.strategy_semantics.regime_indicators import (
    ACF_NAME, ALGORITHM_VERSION, CONTRACT_VERSION, DFA_NAME,
    MAX_HISTORY, NUMERIC_POLICY, REGIME_INDICATOR_DEFINITIONS, RETURN_DEFINITION,
    VR_NAME, RegimeParameterError, _dfa_scale_statistics, _ols_equal_weight,
    autocorrelation_common_mean, compute_regime_indicator, hurst_dfa1_returns,
    normalize_regime_params, safe_ln, semantic_parameter_hash, stable_log_return,
    variance_ratio_population,
)

# Original inputs and rational expected outputs, not serialized production results.
GOLDEN_FIXTURE = {
    "fixtureVersion": 1,
    "vr": {"returns": [0, 0, 0, 4], "n": 4, "q": 2, "valueFraction": [16, 27]},
    "acf": {"returns": [1, 2, 3, 4], "n": 4, "lag1Fraction": [1, 4], "lag2Fraction": [-3, 10]},
    "dfa": {"returns": [1, -1] * 60, "scales": [8, 12, 20, 30],
            "fSquaredFractions": [[5, 21], [35, 143], [33, 133], [224, 899]],
            "segmentCounts": [30, 20, 12, 8]},
    "prices": {"prices": [100, 110, 121], "expected": [None, "ln(11/10)", "ln(11/10)"]},
}
GOLDEN_SHA256 = "c870462beefc81bde5923e4cb361aa5ddb6049cd39dbee758c85e2dfd3f28f5d"


def _fraction(value):
    return value if isinstance(value, Fraction) else Fraction(value)


def _reference_vr(returns, q):
    r = list(map(_fraction, returns))
    n = len(r)
    average = sum(r) / n
    denominator = sum((value - average) ** 2 for value in r) / n
    sums = [sum(r[end - q:end]) for end in range(q, n + 1)]
    sum_mean = sum(sums) / len(sums)
    numerator = sum((value - sum_mean) ** 2 for value in sums) / len(sums)
    return numerator / (q * denominator)


def _reference_acf(returns, lag):
    r = list(map(_fraction, returns))
    mean = sum(r) / len(r)
    return sum((r[i] - mean) * (r[i - lag] - mean) for i in range(lag, len(r))) / sum((v - mean) ** 2 for v in r)


def _reference_dfa_squared(returns, scales):
    r = list(map(_fraction, returns))
    mean = sum(r) / len(r)
    profile = [sum(r[:j]) - j * mean for j in range(1, len(r) + 1)]
    results = []
    for s in scales:
        m = len(r) // s
        segment_errors = []
        for direction in ("forward", "reverse"):
            for v in range(m):
                start = v * s if direction == "forward" else len(r) - (v + 1) * s
                y = profile[start:start + s]
                x = list(map(Fraction, range(1, s + 1)))
                sx, sy = sum(x), sum(y)
                sxx, sxy = sum(a * a for a in x), sum(a * b for a, b in zip(x, y))
                b = (s * sxy - sx * sy) / (s * sxx - sx * sx)
                a = (sy - b * sx) / s
                segment_errors.append(sum((yi - a - b * xi) ** 2 for xi, yi in zip(x, y)) / s)
        results.append(sum(segment_errors) / len(segment_errors))
    return results


def _reference_fit(scales, fluctuation_squared):
    with localcontext() as context:
        context.prec = 70
        x = [Decimal(s).ln() for s in scales]
        y = [(Decimal(v.numerator) / Decimal(v.denominator)).ln() / 2 for v in fluctuation_squared]
        mean_x, mean_y = sum(x) / len(x), sum(y) / len(y)
        beta = sum((a - mean_x) * (b - mean_y) for a, b in zip(x, y)) / sum((a - mean_x) ** 2 for a in x)
        sst = sum((b - mean_y) ** 2 for b in y)
        sse = sum((b - mean_y - beta * (a - mean_x)) ** 2 for a, b in zip(x, y))
        return float(beta), None if not sst else float(1 - sse / sst)


def _assert_close(actual, expected):
    assert actual == pytest.approx(float(expected), abs=1e-10, rel=1e-8)


def test_fixture_checksum_and_frozen_contract():
    encoded = json.dumps(GOLDEN_FIXTURE, sort_keys=True, separators=(",", ":"))
    assert hashlib.sha256(encoded.encode()).hexdigest() == GOLDEN_SHA256
    assert CONTRACT_VERSION == "regime_indicators.v1"
    assert ALGORITHM_VERSION == "1.0.0"
    assert RETURN_DEFINITION == "log_close_difference_v1"
    assert NUMERIC_POLICY == "regime_numeric_policy_v1"


@pytest.mark.parametrize("value,expected,reason", [
    (1, 0, None), (math.e, 1, None), (100, 4.605170185988092, None),
    (None, None, "missing_input"), (0, None, "domain_error"),
    (-1, None, "domain_error"), (float("nan"), None, "non_finite_input"),
    (float("inf"), None, "non_finite_input"), (-float("inf"), None, "non_finite_input"),
    ("1", None, "invalid_input_type"), (True, None, "invalid_input_type"),
])
def test_safe_natural_log(value, expected, reason):
    result = safe_ln(value)
    assert result["reason"] == reason
    if expected is None:
        assert result["value"] is None
    else:
        _assert_close(result["value"], expected)


def test_price_fixture_and_invalid_price_chain():
    with localcontext() as ctx:
        ctx.prec = 70
        expected = float((Decimal(11) / 10).ln())
    assert stable_log_return(None, 100) == {"value": None, "reason": "insufficient_history"}
    assert stable_log_return(100, 110)["value"] == pytest.approx(expected, rel=1e-15)
    assert stable_log_return(110, 121)["value"] == pytest.approx(expected, rel=1e-15)
    assert stable_log_return(100, 0) == {"value": None, "reason": "non_positive_price"}
    assert stable_log_return(0, 110) == {"value": None, "reason": "previous_price_invalid"}
    assert stable_log_return(float("nan"), 110)["reason"] == "previous_price_invalid"
    assert stable_log_return(100, None)["reason"] == "missing_input"
    assert stable_log_return(100, float("inf"))["reason"] == "non_finite_input"


def test_large_price_real_one_ulp_change_is_not_rounded_to_zero():
    prior, current = float(2 ** 60), float(2 ** 60 + 2 ** 8)
    expected = math.log1p(2 ** -52)
    actual = stable_log_return(prior, current)["value"]
    assert actual > 0
    assert abs(actual - expected) <= math.ulp(expected)
    falling = stable_log_return(current, prior)["value"]
    assert falling < 0
    assert abs(falling + expected) <= math.ulp(expected)


def test_log_ratio_extreme_normal_and_subnormal_prices():
    smallest = math.ulp(0.0)
    biggest = sys.float_info.max
    for prior, current in [(smallest, biggest), (biggest, smallest), (smallest, 2 * smallest), (2 * smallest, smallest)]:
        with localcontext() as ctx:
            ctx.prec = 90
            expected = float(Decimal.from_float(current).ln() - Decimal.from_float(prior).ln())
        result = stable_log_return(prior, current)
        assert result["reason"] is None
        assert abs(result["value"] - expected) <= 2 * math.ulp(expected)


def test_vr_hand_calculation_own_aggregate_mean_population_variance():
    r = GOLDEN_FIXTURE["vr"]["returns"]
    result = variance_ratio_population(r, n=4, q=2)
    _assert_close(result["value"], Fraction(16, 27))
    assert result["value"] != pytest.approx(float(Fraction(2, 3)))
    assert result["status"] == "valid"
    assert result["aggregateN"] == 3
    assert result["validN"] == result["requiredN"] == 4
    assert result["algorithmVersion"] == VR_NAME


@pytest.mark.parametrize("lag,expected", [(1, Fraction(1, 4)), (2, Fraction(-3, 10))])
def test_acf_common_full_window_mean_and_denominator(lag, expected):
    result = autocorrelation_common_mean([1, 2, 3, 4], n=4, lag=lag)
    _assert_close(result["value"], expected)
    assert result["pairN"] == 4 - lag
    assert result["value"] != 1


def test_q_one_and_zero_aggregate_variance_are_valid():
    assert variance_ratio_population([1, -1] * 8, n=16, q=1)["value"] == pytest.approx(1)
    result = variance_ratio_population([1, -1] * 8, n=16, q=2)
    assert result["value"] == 0
    assert result["status"] == "valid"
    assert result["reason"] is None


def test_dfa_public_alternating_exact_golden():
    fixture = GOLDEN_FIXTURE["dfa"]
    fractions = [Fraction(*v) for v in fixture["fSquaredFractions"]]
    assert _reference_dfa_squared(fixture["returns"], fixture["scales"]) == fractions
    result = hurst_dfa1_returns(fixture["returns"])
    expected, r2 = _reference_fit(fixture["scales"], fractions)
    _assert_close(result["value"], expected)
    _assert_close(result["rSquared"], r2)
    assert result["status"] == "valid"
    assert result["scaleCount"] == 4
    assert [s["segmentCount"] for s in result["scales"]] == fixture["segmentCounts"]
    for actual, fraction in zip(result["scales"], fractions):
        _assert_close(actual["fluctuation"] ** 2, fraction)
    assert result["value"] not in (0, 0.5, 1)


def test_dfa_internal_remainder_segments_and_mse_divisor():
    r = [0, 1, 0, -1, 2, 0, -2, 1, 0, 3, -1]
    mean = Fraction(sum(r), len(r))
    profile = [float(Fraction(sum(r[:i])) - i * mean) for i in range(1, len(r) + 1)]
    expected_squared = [Fraction(23, 40), Fraction(33, 50)]
    expected_mses = [[Fraction(1, 4), Fraction(3, 8), Fraction(27, 40), Fraction(1)],
                     [Fraction(19, 50), Fraction(67, 50), Fraction(27, 50), Fraction(19, 50)]]
    assert _reference_dfa_squared(r, [4, 5]) == expected_squared
    stats = [_dfa_scale_statistics(profile, s) for s in [4, 5]]
    assert stats[0]["forwardStarts"] == [0, 4]
    assert stats[0]["reverseStarts"] == [7, 3]
    assert stats[1]["forwardStarts"] == [0, 5]
    assert stats[1]["reverseStarts"] == [6, 1]
    for stat, squared, mses in zip(stats, expected_squared, expected_mses):
        _assert_close(stat["fluctuation"] ** 2, squared)
        for actual, expected in zip(stat["segmentMSE"], mses):
            _assert_close(actual, expected)
    h, _ = _ols_equal_weight([math.log(4), math.log(5)], [math.log(stat["fluctuation"]) for stat in stats])
    _assert_close(h, math.log(132 / 115) / (2 * math.log(5 / 4)))
    with pytest.raises(RegimeParameterError):
        hurst_dfa1_returns(r, n=11, scales=[4, 5])


def test_independent_reference_nondivisible_window_and_all_three_statistics():
    r = [((17 * i * i + 31 * i + 19) % 53) - 26 for i in range(123)]
    scales = [4, 7, 15, 30]
    _assert_close(variance_ratio_population(r, n=123, q=8)["value"], _reference_vr(r, 8))
    _assert_close(autocorrelation_common_mean(r, n=123, lag=3)["value"], _reference_acf(r, 3))
    squares = _reference_dfa_squared(r, scales)
    expected, r2 = _reference_fit(scales, squares)
    result = hurst_dfa1_returns(r, n=123, scales=scales)
    _assert_close(result["value"], expected)
    _assert_close(result["rSquared"], r2)
    for item, value in zip(result["scales"], squares):
        _assert_close(item["fluctuation"] ** 2, value)
        assert item["segmentCount"] == 2 * (123 // item["scale"])


@pytest.mark.parametrize("name", [VR_NAME, ACF_NAME, DFA_NAME])
@pytest.mark.parametrize("scale", [1e-300, 1e-150, 1e-20, 1.0, 1e150])
def test_amplitude_invariance_and_no_fixed_epsilon(name, scale):
    source = [((i * 73) % 29) - 14 for i in range(120)]
    baseline = compute_regime_indicator(name, source)
    actual = compute_regime_indicator(name, [v * scale for v in source])
    assert actual["status"] == "valid"
    assert actual["value"] == pytest.approx(baseline["value"], abs=1e-12, rel=1e-12)
    if name == DFA_NAME:
        for original, scaled in zip(baseline["scales"], actual["scales"]):
            assert scaled["fluctuation"] / scale == pytest.approx(original["fluctuation"], rel=1e-12)


def test_representable_tiny_variation_on_large_drift_is_not_constant():
    r = [1.0 + (i % 7) * math.ulp(1.0) for i in range(120)]
    for name in (VR_NAME, ACF_NAME, DFA_NAME):
        result = compute_regime_indicator(name, r)
        assert result["status"] == "valid"
    _assert_close(compute_regime_indicator(VR_NAME, r)["value"], _reference_vr(r, 8))


@pytest.mark.parametrize("name", [VR_NAME, ACF_NAME, DFA_NAME])
@pytest.mark.parametrize("constant", [0, 1e-300, 0.001, 1e100])
def test_exact_constant_returns_null(name, constant):
    result = compute_regime_indicator(name, [constant] * 120)
    assert result["value"] is None
    assert result["status"] == "invalid"
    assert result["reason"] == "zero_variance"
    assert result["validN"] == 120
    if name == DFA_NAME:
        assert len(result["scales"]) == 4
        assert all(stat["fluctuation"] == 0 for stat in result["scales"])


def test_warmup_invalid_window_and_no_time_axis_compression():
    result = variance_ratio_population([0, 1, 0], n=4, q=2)
    assert result["status"] == "warmup"
    assert result["reason"] == "insufficient_history"
    assert result["validN"] == 3
    result = variance_ratio_population([1, None, 2, 3], n=4, q=2)
    assert result["value"] is None
    assert result["status"] == "invalid"
    assert result["validN"] == 2
    assert result["reason"] == "missing_input"
    result = variance_ratio_population([None, float("inf"), 3], n=4, q=2)
    assert result["reason"] == "non_finite_input"
    assert result["reasons"] == ["non_finite_input", "missing_input", "insufficient_history"]


def test_dfa_slopes_are_not_clipped_and_low_quality_is_advisory():
    # Smoothly growing returns generate a finite DFA slope greater than one.
    result = hurst_dfa1_returns(list(range(120)))
    assert result["value"] > 1
    assert result["status"] == "valid"
    assert "slope_outside_unit_interval" in result["warnings"]
    periodic = [0, 1, 0, -1] * 30
    negative = hurst_dfa1_returns(periodic)
    expected, reference_r2 = _reference_fit([8, 12, 20, 30], _reference_dfa_squared(periodic, [8, 12, 20, 30]))
    assert negative["value"] < 0
    assert negative["status"] == "valid"
    assert set(negative["warnings"]) == {"slope_outside_unit_interval", "low_fit_r_squared"}
    assert negative["value"] == pytest.approx(expected, rel=1e-9, abs=1e-15)
    _assert_close(negative["rSquared"], reference_r2)
    # Equal log fluctuations have undefined R2, not an invented zero or one.
    slope, r2 = _ols_equal_weight([1, 2, 3, 4], [5, 5, 5, 5])
    assert slope == 0
    assert r2 is None


def test_dfa_unreliable_scale_invalidates_entire_fit_without_dropping_scale():
    # Profile consists of straight runs, each short scale aligned with a run;
    # longer scales remain curved.  One F=0 must invalidate the entire result.
    r = [1.0] * 30 + [-1.0] * 30 + [1.0] * 30 + [-1.0] * 30
    result = hurst_dfa1_returns(r, scales=[4, 5, 6, 30])
    assert result["value"] is None
    assert result["reason"] == "invalid_fluctuation"
    assert len(result["scales"]) == 4


@pytest.mark.parametrize("name,params,path,code", [
    (VR_NAME, {"n": True}, "parameters.n", "invalid_type"),
    (VR_NAME, {"n": 120.0}, "parameters.n", "invalid_type"),
    (VR_NAME, {"q": False}, "parameters.q", "invalid_type"),
    (VR_NAME, {"n": 4, "q": 4}, "parameters.q", "out_of_range"),
    (VR_NAME, {"n": 3, "q": 1}, "parameters.n", "out_of_range"),
    (ACF_NAME, {"n": 4, "lag": 3}, "parameters.lag", "out_of_range"),
    (ACF_NAME, {"lagBars": -1}, "parameters.lagBars", "out_of_range"),
    (ACF_NAME, {"n": 9999, "lagBars": 1}, "parameters.n", "out_of_range"),
    (DFA_NAME, {"order": 2}, "parameters.order", "unknown_field"),
    (DFA_NAME, {"scales": [4, 8, 8, 30]}, "parameters.scales", "invalid_order"),
    (DFA_NAME, {"scales": [8, 4, 12, 30]}, "parameters.scales", "invalid_order"),
    (DFA_NAME, {"scales": [4, 8, 12]}, "parameters.scales", "out_of_range"),
    (DFA_NAME, {"scales": [4, 8, 12, 31]}, "parameters.scales[3]", "out_of_range"),
    (DFA_NAME, {"scales": [4, 8, 12, 20.0]}, "parameters.scales[3]", "invalid_type"),
    (DFA_NAME, {"scales": [4, 8, 12, True]}, "parameters.scales[3]", "invalid_type"),
    (VR_NAME, {"unexpectedGapPolicy": "carry"}, "parameters.unexpectedGapPolicy", "unsupported_value"),
    (VR_NAME, {"numericPolicy": "v2"}, "parameters.numericPolicy", "unsupported_value"),
    ("variance_ratio_population_v2", {}, "name", "unknown_indicator_version"),
])
def test_strict_parameter_validation_stable_paths_and_codes(name, params, path, code):
    with pytest.raises(RegimeParameterError) as exc:
        normalize_regime_params(name, params)
    assert exc.value.path == path
    assert exc.value.code == code
    assert exc.value.as_dict()["path"] == path


def test_published_resource_limits_and_minimum_dfa_configuration():
    assert normalize_regime_params(VR_NAME, {"n": 9999})["n"] + 1 == MAX_HISTORY
    assert normalize_regime_params(VR_NAME, {"n": 9998, "lagBars": 1})["n"] + 2 == MAX_HISTORY
    assert normalize_regime_params(DFA_NAME, {"n": 76, "scales": list(range(4, 20))})["scales"] == list(range(4, 20))
    result = hurst_dfa1_returns([1, -1] * 14, n=28, scales=[4, 5, 6, 7])
    assert result["status"] == "valid"
    with pytest.raises(RegimeParameterError):
        normalize_regime_params(DFA_NAME, {"scales": list(range(4, 21))})
    for descriptor in REGIME_INDICATOR_DEFINITIONS.values():
        assert descriptor["parameters"]["additionalProperties"] is False
        assert descriptor["requiredBars"] == "n + 1 + lagBars"


def test_semantic_hash_defaults_aliases_order_data_policy_and_build_separation():
    first = semantic_parameter_hash(VR_NAME)
    assert first == semantic_parameter_hash("vr", {"q": 8, "n": 120})
    assert first == semantic_parameter_hash(VR_NAME, normalize_regime_params(VR_NAME))
    assert first != semantic_parameter_hash(VR_NAME, {"sessionBoundary": "carry"})
    assert first != semantic_parameter_hash(VR_NAME, {"lagBars": 1})
    assert semantic_parameter_hash(VR_NAME, data_config={"session": "ETH", "version": "v1"}) == semantic_parameter_hash(VR_NAME, data_config={"version": "v1", "session": "ETH"})
    assert semantic_parameter_hash(VR_NAME, data_config={"session": "ETH"}) != semantic_parameter_hash(VR_NAME, data_config={"session": "RTH"})
    with pytest.raises(RegimeParameterError):
        semantic_parameter_hash(VR_NAME, data_config={"value": float("nan")})


def test_seeded_processes_have_broad_ensemble_sanity_not_single_window_targets():
    # CPython random.Random MT19937, fixed seed, Gaussian Box-Muller gauss().
    rng = random.Random(302_405)
    summaries = {}
    for correlation in (-0.6, 0.0, 0.6):
        vr, acf, dfa = [], [], []
        for _ in range(32):
            value = 0.0
            series = []
            for i in range(320):
                value = correlation * value + rng.gauss(0, 1)
                if i >= 200:
                    series.append(value)
            vr.append(variance_ratio_population(series)["value"])
            acf.append(autocorrelation_common_mean(series, lag=1)["value"])
            dfa.append(hurst_dfa1_returns(series)["value"])
        summaries[correlation] = tuple(sum(values) / len(values) for values in (vr, acf, dfa))
    assert 0.6 < summaries[0.0][0] < 1.4
    assert -0.12 < summaries[0.0][1] < 0.12
    assert 0.35 < summaries[0.0][2] < 0.75
    assert summaries[-0.6][0] < summaries[0.0][0] < summaries[0.6][0]
    assert summaries[-0.6][1] < -0.4 < 0.4 < summaries[0.6][1]
