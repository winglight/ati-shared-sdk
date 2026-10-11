import asyncio

import pytest

from ati_shared_sdk.common.strategy_semantics.rolling_statistics import (
    rolling_median,
    rolling_percentile_rank,
    rolling_quantile,
)
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def test_rolling_primitives_share_linear_quantile_and_midrank_semantics() -> None:
    values = [1.0, 2.0, 100.0, 4.0]

    assert rolling_median(values, window=3, minimum_periods=3, include_current=True) == [None, None, 2.0, 4.0]
    assert rolling_quantile(values, window=3, minimum_periods=3, include_current=True, quantile=0.5) == [None, None, 2.0, 4.0]
    ranks = rolling_percentile_rank(values, window=3, minimum_periods=3, include_current=True)
    assert ranks[2] == pytest.approx(2.5 / 3.0)


def test_session_time_quantile_kernel_uses_prior_sessions_only() -> None:
    bars = [
        {
            "timestamp": f"2026-08-{day:02d}T14:30:00Z",
            "symbol": "TEST", "timeframe": "1d",
            "open": value, "high": value, "low": value, "close": value, "volume": value,
        }
        for day, value in ((1, 10.0), (2, 20.0), (3, 30.0))
    ]
    config = {
        "version": "indicator_pack.v3",
        "computations": [
            {
                "id": "same_time_q50", "kind": "indicator",
                "implementation": {"name": "session_time_quantile", "version": "1.0.0"},
                "inputs": {
                    "source": {"type": "series", "ref": "bar.close"},
                    "timestamp": {"type": "series", "ref": "bar.timestamp"},
                },
                "parameters": {
                    "window": {"type": "session_time", "sessions": 2, "sessionTimezone": "America/New_York", "bucketMinutes": 5},
                    "minimumPeriods": 2, "includeCurrent": False, "quantile": 0.5, "interpolation": "linear",
                },
                "condition": {"type": "always"},
                "outputs": {"value": "sameTimeMedian"},
            }
        ],
    }

    run = asyncio.run(StrategyStudioWorkflowEngine().debug_node(
        node_type="feature.indicator_pack", config=config, resolved_inputs={"bars": bars}
    ))

    assert run.status == "completed", run.error
    assert [row["sameTimeMedian"] for row in run.output["data"]["featureRows"]] == [None, None, 15.0]
    required_history = run.output["meta"]["computationPlan"]["requiredHistory"]
    assert required_history["contractVersion"] == "history_requirement.v1"
    assert required_history["barWarmup"] == 0
    assert required_history["calendarWindows"] == [
        {
            "type": "session_time",
            "sessions": 2,
            "sessionTimezone": "America/New_York",
            "bucketMinutes": 5,
            "includeCurrent": False,
            "minimumComparableSessions": 2,
        }
    ]


def test_intraday_noise_area_uses_prior_sessions_and_gap_aware_anchors() -> None:
    bars = []
    for day, session_open, close_1000, close_1030 in (
        (1, 100.0, 101.0, 102.0),
        (2, 102.0, 103.02, 104.04),
        (3, 101.0, 102.01, 103.02),
    ):
        bars.extend(
            [
                {
                    "timestamp": f"2026-08-{day:02d}T12:00:00Z",
                    "open": 50.0,
                    "high": 50.0,
                    "low": 50.0,
                    "close": 200.0,
                    "volume": 1,
                },
                {
                    "timestamp": f"2026-08-{day:02d}T14:00:00Z",
                    "open": session_open,
                    "high": session_open,
                    "low": session_open,
                    "close": close_1000,
                    "volume": 1,
                },
                {
                    "timestamp": f"2026-08-{day:02d}T14:30:00Z",
                    "open": close_1000,
                    "high": close_1030,
                    "low": close_1000,
                    "close": close_1030,
                    "volume": 1,
                },
            ]
        )
    config = {
        "version": "indicator_pack.v3",
        "computations": [
            {
                "id": "noise",
                "kind": "indicator",
                "implementation": {"name": "intraday_noise_area", "version": "1.0.0"},
                "inputs": {
                    "open": {"type": "series", "ref": "bar.open"},
                    "close": {"type": "series", "ref": "bar.close"},
                    "timestamp": {"type": "series", "ref": "bar.timestamp"},
                },
                "parameters": {
                    "sessions": 2,
                    "minimumPeriods": 2,
                    "volatilityMultiplier": 1.0,
                    "sessionTimezone": "America/New_York",
                    "bucketMinutes": 5,
                    "sessionOpenTime": "09:30",
                    "sessionCloseTime": "16:00",
                },
                "condition": {"type": "always"},
                "outputs": {
                    "upper": "noiseUpper",
                    "lower": "noiseLower",
                    "averageMove": "noiseAverageMove",
                    "sessionOpen": "noiseSessionOpen",
                    "previousClose": "noisePreviousClose",
                },
            }
        ],
    }

    run = asyncio.run(
        StrategyStudioWorkflowEngine().debug_node(
            node_type="feature.indicator_pack", config=config, resolved_inputs={"bars": bars}
        )
    )

    assert run.status == "completed", run.error
    rows = run.output["data"]["featureRows"]
    assert rows[0]["noiseAverageMove"] is None
    assert rows[7]["noiseAverageMove"] == pytest.approx(0.01)
    assert rows[7]["noisePreviousClose"] == pytest.approx(104.04)
    assert rows[7]["noiseUpper"] == pytest.approx(104.04 * 1.01)
    assert rows[7]["noiseLower"] == pytest.approx(101.0 * 0.99)
    history = run.output["meta"]["computationPlan"]["requiredHistory"]
    assert history["barWarmup"] == 0
    assert history["calendarWindows"] == [{
        "type": "session_time",
        "sessions": 2,
        "sessionTimezone": "America/New_York",
        "bucketMinutes": 5,
        "includeCurrent": False,
        "minimumComparableSessions": 2,
    }]
