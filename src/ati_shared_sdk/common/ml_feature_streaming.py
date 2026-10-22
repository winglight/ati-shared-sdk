"""Incremental feature kernel shared by ML parity jobs and local runtimes.

The batch producer remains independently implemented with vectorized Strategy
Semantics primitives.  This module consumes closed bars one at a time so a
parity check compares two execution paths rather than invoking one function
twice.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from statistics import median
from typing import Any, Mapping, Sequence

from .h1_ml_features import H1_FEATURE_NAMES, stream_h1_candidate_features


class MlFeatureStreamingError(ValueError):
    """Raised when an input cannot be evaluated without inventing a fallback."""


SUPPORTED_ML_STREAMING_FEATURES = frozenset(
    {
        *H1_FEATURE_NAMES,
        "ivu_rth_open_volume_share",
        "rel_spread_close", "depth_imb", "microprice_dev", "signed_vol_share_15m",
        "atr_percentile_60",
        "trend_slope_24",
        "session_progress",
        "volume_surprise_20",
    }
)


def _parse_timestamp(value: Any) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise MlFeatureStreamingError("feature_sample_timestamp_invalid") from exc
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _timeframe_seconds(value: Any) -> int:
    timeframe = str(value or "").strip().lower()
    if (
        len(timeframe) < 2
        or not timeframe[:-1].isdigit()
        or timeframe[-1] not in "mhd"
    ):
        raise MlFeatureStreamingError("feature_sample_timeframe_invalid")
    return int(timeframe[:-1]) * {"m": 60, "h": 3600, "d": 86400}[
        timeframe[-1]
    ]


def stream_registered_ml_features(
    rows: Sequence[Mapping[str, Any]],
    *,
    members: Sequence[str],
    timeframe: str,
    candidates: Sequence[Mapping[str, Any]] | None = None,
    session_calendar: Sequence[Mapping[str, Any]] | None = None,
    source_ref: str | None = None,
    symbol: str | None = None,
    microstructure_adapter: Mapping[str, Any] | None = None,
) -> list[dict[str, float | None]]:
    """Evaluate registered causal features incrementally over closed bars."""

    normalized_members = [str(item) for item in members]
    if not normalized_members or len(set(normalized_members)) != len(
        normalized_members
    ):
        raise MlFeatureStreamingError("feature_streaming_members_invalid")
    unsupported = sorted(set(normalized_members) - SUPPORTED_ML_STREAMING_FEATURES)
    if unsupported:
        raise MlFeatureStreamingError(
            f"feature_streaming_members_unsupported:{','.join(unsupported)}"
        )
    from .microstructure_features import FEATURE_IDS, MicrostructureAdapter, feature_receipts as micro_receipts
    if set(normalized_members).intersection(FEATURE_IDS):
        adapter = MicrostructureAdapter.model_validate(microstructure_adapter)
        if tuple(normalized_members) != adapter.feature_ids or timeframe != "1m" or not session_calendar or symbol not in {"SPY","QQQ"}:
            raise MlFeatureStreamingError("microstructure_stream_context_not_frozen")
        return [r["featureValues"] if r.get("status") == "OK" and r.get("decisionTime") == r.get("sourceBarEndTime") else {name:None for name in normalized_members}
                for r in micro_receipts(rows,calendar=session_calendar,adapter=adapter,symbol=symbol)]
    if "ivu_rth_open_volume_share" in normalized_members:
        from .ivu_direction_adapter import FEATURE_ID, feature_receipts
        if normalized_members != [FEATURE_ID] or timeframe != "1m" or not session_calendar or not source_ref or symbol not in {"SPY","QQQ"}:
            raise MlFeatureStreamingError("ivu_stream_context_not_frozen")
        return [{FEATURE_ID:r["value"]} for r in feature_receipts(rows,calendar=session_calendar,source_ref=source_ref,symbol=symbol)]
    if set(normalized_members).intersection(H1_FEATURE_NAMES):
        if tuple(normalized_members) != H1_FEATURE_NAMES or timeframe != "1m":
            raise MlFeatureStreamingError("h1_feature_profile_contract_invalid")
        if candidates is None or session_calendar is None:
            raise MlFeatureStreamingError("h1_candidate_context_and_calendar_required")
        try:
            return stream_h1_candidate_features(rows, candidates=candidates, session_calendar=session_calendar)
        except (ValueError, KeyError, TypeError) as exc:
            raise MlFeatureStreamingError(str(exc)) from exc
    interval = _timeframe_seconds(timeframe)
    log_closes: list[float] = []
    volumes: list[float] = []
    atr_history: list[float] = []
    true_ranges: list[float] = []
    running_atr: float | None = None
    previous_close: float | None = None
    previous_timestamp: datetime | None = None
    outputs: list[dict[str, float | None]] = []
    for raw in rows:
        try:
            close = float(raw["close"])
            high = float(raw["high"])
            low = float(raw["low"])
            volume = float(raw["volume"])
        except (KeyError, TypeError, ValueError) as exc:
            raise MlFeatureStreamingError("feature_sample_ohlcv_invalid") from exc
        timestamp = _parse_timestamp(raw.get("timestamp"))
        if (
            close <= 0
            or high < low
            or volume < 0
            or not all(math.isfinite(item) for item in (close, high, low, volume))
            or (previous_timestamp is not None and timestamp <= previous_timestamp)
        ):
            raise MlFeatureStreamingError("feature_sample_ohlcv_invalid")
        log_closes.append(math.log(close))
        volumes.append(volume)
        if previous_close is None or (
            previous_timestamp is not None
            and interval < 86400
            and (timestamp - previous_timestamp).total_seconds() > interval * 2
        ):
            true_range = high - low
        else:
            true_range = max(
                high - low,
                abs(high - previous_close),
                abs(low - previous_close),
            )
        true_ranges.append(true_range)
        if len(true_ranges) == 14:
            running_atr = math.fsum(true_ranges[:14]) / 14.0
        elif len(true_ranges) > 14 and running_atr is not None:
            running_atr = ((running_atr * 13.0) + true_range) / 14.0
        atr_pct = None if running_atr is None else running_atr / abs(close)
        prior_atr = atr_history[-60:]
        atr_rank = None
        if atr_pct is not None and len(prior_atr) >= 60:
            below = sum(item < atr_pct for item in prior_atr)
            equal = sum(item == atr_pct for item in prior_atr)
            atr_rank = (below + 0.5 * equal) / len(prior_atr)
        if atr_pct is not None:
            atr_history.append(atr_pct)
        slope = None
        if len(log_closes) >= 24:
            window = log_closes[-24:]
            sum_x = 276.0
            sum_x2 = 4324.0
            sum_y = math.fsum(window)
            sum_xy = math.fsum(
                index * value for index, value in enumerate(window)
            )
            slope = (24.0 * sum_xy - sum_x * sum_y) / (
                24.0 * sum_x2 - sum_x * sum_x
            )
        volume_surprise = None
        if len(volumes) > 20:
            baseline = float(median(volumes[-21:-1]))
            volume_surprise = None if baseline == 0 else volume / baseline
        values = {
            "atr_percentile_60": atr_rank,
            "trend_slope_24": slope,
            "session_progress": (timestamp.hour * 60 + timestamp.minute) / 1440.0,
            "volume_surprise_20": volume_surprise,
        }
        outputs.append({member: values[member] for member in normalized_members})
        previous_close = close
        previous_timestamp = timestamp
    return outputs


__all__ = [
    "MlFeatureStreamingError",
    "SUPPORTED_ML_STREAMING_FEATURES",
    "stream_registered_ml_features",
]
