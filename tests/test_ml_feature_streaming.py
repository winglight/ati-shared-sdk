from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.ml_feature_streaming import (
    MlFeatureStreamingError,
    stream_registered_ml_features,
)


def _bars(count: int = 100) -> list[dict[str, object]]:
    start = datetime(2026, 1, 2, 14, 30, tzinfo=UTC)
    return [
        {
            "timestamp": (start + timedelta(minutes=5 * index)).isoformat(),
            "open": 100 + index * 0.1,
            "high": 101 + index * 0.1,
            "low": 99 + index * 0.1,
            "close": 100.5 + index * 0.1,
            "volume": 1000 + index,
        }
        for index in range(count)
    ]


def test_stream_registered_ml_features_is_incremental_and_causal() -> None:
    outputs = stream_registered_ml_features(
        _bars(),
        members=(
            "trend_slope_24",
            "atr_percentile_60",
            "session_progress",
            "volume_surprise_20",
        ),
        timeframe="5m",
    )

    assert len(outputs) == 100
    assert outputs[22]["trend_slope_24"] is None
    assert outputs[23]["trend_slope_24"] is not None
    assert outputs[19]["volume_surprise_20"] is None
    assert outputs[20]["volume_surprise_20"] is not None
    assert outputs[-1]["atr_percentile_60"] is not None


def test_stream_registered_ml_features_rejects_unknown_or_out_of_order_input() -> None:
    with pytest.raises(
        MlFeatureStreamingError,
        match="feature_streaming_members_unsupported:future_feature",
    ):
        stream_registered_ml_features(
            _bars(), members=("future_feature",), timeframe="5m"
        )

    bars = _bars()
    bars[-1]["timestamp"] = bars[-2]["timestamp"]
    with pytest.raises(MlFeatureStreamingError, match="feature_sample_ohlcv_invalid"):
        stream_registered_ml_features(
            bars, members=("session_progress",), timeframe="5m"
        )
