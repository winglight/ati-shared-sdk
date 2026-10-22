"""Long source prefixes must not change a rolling window's OLS estimate."""
import math

import pytest

from ati_shared_sdk.common.strategy_semantics.indicators import linear_regression_series


def reference(window):
    n = len(window)
    center = (n - 1) / 2
    origin = window[0]
    offsets = [value - origin for value in window]
    mean = math.fsum(offsets) / n
    covariance = math.fsum((i - center) * (value - mean) for i, value in enumerate(offsets))
    variance_x = math.fsum((i - center) ** 2 for i in range(n))
    variance_y = math.fsum((value - mean) ** 2 for value in offsets)
    slope = covariance / variance_x
    correlation = covariance / math.sqrt(variance_x * variance_y) if variance_y else 0.0
    return (origin + mean + slope * center, slope, origin + mean - slope * center,
            correlation * correlation, correlation)


@pytest.mark.parametrize('period,origin', [(24, 10.0), (97, 1e12)])
def test_long_history_matches_independent_centered_window_ols(period, origin):
    values = [origin + .0001 * i + .1 * math.sin(i / 9) for i in range(180_000)]
    outputs = linear_regression_series(values, period)
    assert all(value is None for value in outputs[1][:period - 1])
    for index in range(period - 1, len(values), 89):
        expected = reference(values[index - period + 1:index + 1])
        actual = [column[index] for column in outputs]
        assert actual[1] == pytest.approx(expected[1], rel=1e-8, abs=1e-12)
        assert actual[0] == pytest.approx(expected[0], abs=2 * math.ulp(expected[0]), rel=0)
        assert actual[2] == pytest.approx(expected[2], abs=2 * math.ulp(expected[2]), rel=0)
        assert actual[3:] == pytest.approx(expected[3:], abs=1e-10, rel=1e-8)


def test_constant_and_missing_window_reset_have_no_spurious_trend():
    values = [1e12] * 10_000 + [None] + [3.0 + i * .25 for i in range(100)]
    fitted, slopes, intercepts, r2, correlations = linear_regression_series(values, 24)
    assert slopes[23:10_000] == [0.0] * (10_000 - 23)
    assert r2[23:10_000] == [0.0] * (10_000 - 23)
    assert slopes[10_000:10_024] == [None] * 24
    assert slopes[-1] == .25
    assert fitted[-1] == values[-1]
    assert intercepts[-1] == values[-24]
    assert r2[-1] == correlations[-1] == 1.0
