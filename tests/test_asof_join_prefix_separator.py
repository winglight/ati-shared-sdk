from __future__ import annotations

import pytest

from ati_shared_sdk.common.strategy_semantics.asof_join import causal_asof_join
from ati_shared_sdk.common.strategy_semantics.feature_frame import FeatureFrameError


def test_asof_join_supports_identifier_safe_timeframe_prefixes() -> None:
    primary = [{"symbol": "TEST", "end": "2026-08-05T10:05:00Z", "close": 100.0}]
    context = [[{"symbol": "TEST", "end": "2026-08-05T10:00:00Z", "timeframe": "15m", "adx": 22.0}]]

    rows = causal_asof_join(
        primary,
        context,
        config={
            "version": "feature_asof_join.v1",
            "direction": "backward",
            "requireClosed": True,
            "prefixByTimeframe": True,
            "prefixLeading": "tf_",
            "prefixSeparator": "__",
        },
    )

    assert rows[0]["tf_15m__adx"] == 22.0


def test_asof_join_rejects_unsupported_prefix_separator() -> None:
    with pytest.raises(FeatureFrameError, match="prefixSeparator"):
        causal_asof_join(
            [{"symbol": "TEST", "end": "2026-08-05T10:05:00Z"}],
            [[]],
            config={
                "version": "feature_asof_join.v1",
                "direction": "backward",
                "requireClosed": True,
                "prefixSeparator": "/",
            },
        )


def test_asof_join_projects_declared_output_features() -> None:
    primary = [
        {
            "symbol": "TEST",
            "timeframe": "5m",
            "end": "2026-08-05T10:05:00Z",
            "open": 99.0,
            "close": 100.0,
            "fast_wma": 98.0,
            "unused_primary": 123.0,
        }
    ]
    context = [
        [
            {
                "symbol": "TEST",
                "end": "2026-08-05T10:00:00Z",
                "timeframe": "1d",
                "locked_rsi": 55.0,
                "unused_context": 456.0,
            }
        ]
    ]

    rows = causal_asof_join(
        primary,
        context,
        config={
            "version": "feature_asof_join.v1",
            "direction": "backward",
            "requireClosed": True,
            "prefixByTimeframe": True,
            "prefixSeparator": "__",
            "outputFeatures": ["fast_wma", "1d__locked_rsi"],
        },
    )

    assert rows == [
        {
            "symbol": "TEST",
            "timeframe": "5m",
            "end": "2026-08-05T10:05:00Z",
            "open": 99.0,
            "close": 100.0,
            "fast_wma": 98.0,
            "1d__locked_rsi": 55.0,
        }
    ]


def test_asof_join_projects_missing_declared_context_feature_to_null() -> None:
    rows = causal_asof_join(
        [{"symbol": "TEST", "end": "2026-08-05T09:55:00Z", "fast_wma": 98.0}],
        [[{"symbol": "TEST", "end": "2026-08-05T10:00:00Z", "timeframe": "1d", "locked_rsi": 55.0}]],
        config={
            "version": "feature_asof_join.v1",
            "direction": "backward",
            "requireClosed": True,
            "prefixByTimeframe": True,
            "prefixSeparator": "__",
            "outputFeatures": ["fast_wma", "1d__locked_rsi"],
        },
    )

    assert rows[0]["fast_wma"] == 98.0
    assert rows[0]["1d__locked_rsi"] is None
