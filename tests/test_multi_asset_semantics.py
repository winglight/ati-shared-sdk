from __future__ import annotations

import pytest

from ati_shared_sdk.common.strategy_semantics import (
    causal_multi_asset_align,
    compute_rolling_statistics,
    compute_synthetic_spread,
)


def _row(event_time: str, available_at: str, close: str) -> dict[str, str]:
    return {
        "eventTime": event_time,
        "availableAt": available_at,
        "close": close,
    }


def _align_config(**overrides: object) -> dict[str, object]:
    config: dict[str, object] = {
        "version": "feature_multi_asset_align.v1",
        "anchorInput": "mnq",
        "direction": "backward",
        "eventTimeField": "eventTime",
        "availableAtField": "availableAt",
        "freshnessLimitSeconds": {"mes": "300"},
        "onMissing": "null",
    }
    config.update(overrides)
    return config


def test_multi_asset_alignment_obeys_event_and_available_clock() -> None:
    aligned = causal_multi_asset_align(
        {
            "mnq": [
                _row("2026-08-02T00:05:00Z", "2026-08-02T00:05:01Z", "100"),
                _row("2026-08-02T00:10:00Z", "2026-08-02T00:10:01Z", "102"),
            ],
            "mes": [
                _row("2026-08-02T00:04:00Z", "2026-08-02T00:05:02Z", "50"),
                _row("2026-08-02T00:09:00Z", "2026-08-02T00:09:01Z", "51"),
            ],
        },
        config=_align_config(),
    )

    assert aligned[0]["inputs"]["mes"] is None
    assert aligned[0]["missingAliases"] == ["mes"]
    assert aligned[1]["inputs"]["mes"]["close"] == "51"


def test_multi_asset_alignment_rejects_stale_or_forward_data() -> None:
    frames = {
        "mnq": [_row("2026-08-02T00:10:00Z", "2026-08-02T00:10:01Z", "102")],
        "mes": [_row("2026-08-02T00:00:00Z", "2026-08-02T00:00:01Z", "49")],
    }
    aligned = causal_multi_asset_align(frames, config=_align_config())
    assert aligned[0]["inputs"]["mes"] is None
    assert aligned[0]["staleAliases"] == ["mes"]

    with pytest.raises(ValueError, match="Missing or stale"):
        causal_multi_asset_align(frames, config=_align_config(onMissing="error"))


def test_spread_and_rolling_statistics_are_decimal_deterministic() -> None:
    aligned = [
        {
            "eventTime": f"2026-08-02T00:{minute:02d}:00Z",
            "availableAt": f"2026-08-02T00:{minute:02d}:01Z",
            "inputs": {
                "mnq": {"close": mnq},
                "mes": {"close": mes},
            },
        }
        for minute, mnq, mes in (
            (0, "100", "50"),
            (5, "102", "50"),
            (10, "106", "51"),
        )
    ]
    spread = compute_synthetic_spread(
        aligned,
        config={
            "version": "feature_synthetic_spread.v1",
            "legs": [
                {"inputAlias": "mnq", "priceField": "close", "weightDecimal": "1"},
                {"inputAlias": "mes", "priceField": "close", "weightDecimal": "-2"},
            ],
        },
    )
    statistics = compute_rolling_statistics(
        spread,
        config={
            "version": "feature_rolling_statistics.v1",
            "valueField": "spreadDecimal",
            "window": 3,
            "minimumPeriods": 2,
        },
    )

    assert [row["spreadDecimal"] for row in spread] == ["0", "2", "4"]
    assert statistics[0]["zScoreDecimal"] is None
    assert statistics[1]["rollingMeanDecimal"] == "1"
    assert statistics[1]["zScoreDecimal"] == "1"
    assert statistics[2]["rollingMeanDecimal"] == "2"
    assert statistics[2]["zScoreDecimal"].startswith("1.224744871")


def test_synthetic_spread_rejects_binary_float_inputs() -> None:
    with pytest.raises(ValueError, match="Decimal-safe"):
        compute_synthetic_spread(
            [{"inputs": {"mnq": {"close": 100.0}, "mes": {"close": "50"}}}],
            config={
                "version": "feature_synthetic_spread.v1",
                "legs": [
                    {"inputAlias": "mnq", "weightDecimal": "1"},
                    {"inputAlias": "mes", "weightDecimal": "-1"},
                ],
            },
        )
