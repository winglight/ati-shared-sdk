"""Shared batch Volume Profile semantics built on the price-distribution kernel."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
import math
from typing import Any, Mapping, Sequence

from ati_shared_sdk.common.market_data.read_semantics import DATABENTO_TRADE_BARS_FIELD, DATABENTO_TRADE_BARS_VERSION
from ati_shared_sdk.common.workflow_timeframes import (
    normalize_workflow_timeframe_token,
    workflow_timeframe_seconds,
)

from .price_distribution import (
    PriceBinningSpec,
    PriceDistributionError,
    compute_profile_metrics,
    contribution_for_bar,
    merge_distributions,
)


VOLUME_PROFILE_VERSION = "volume_profile.v1"
VOLUME_PROFILE_OUTPUTS = (
    "poc", "vah", "val", "profileHigh", "profileLow", "totalVolume", "pocVolume",
    "pocVolumeShare", "valueAreaVolume", "valueAreaWidth", "weightedMeanPrice",
    "weightedStdPrice", "upperVolumeShare", "lowerVolumeShare", "insideValueArea",
    "distanceToPoc", "distanceToVah", "distanceToVal",
)
VOLUME_PROFILE_DIAGNOSTICS = (
    "profileReady", "profileQuality", "profileObservationCount", "distributionCoverageRatio",
)


@dataclass(frozen=True)
class CompiledVolumeProfileSpec:
    distribution_input_mode: str
    binning: PriceBinningSpec
    window_bars: int
    minimum_periods: int
    include_current: bool
    allocation_mode: str
    minimum_coverage_ratio: float
    volume_tolerance_pct: float
    value_area_percentage: float
    outputs: tuple[str, ...]
    artifact_mode: str
    max_active_bins: int = 4096
    max_dense_cells: int = 20_000_000

    @property
    def required_anchor_bars(self) -> int:
        return self.window_bars + (0 if self.include_current else 1)


@dataclass(frozen=True)
class VolumeProfileEvaluation:
    feature_rows: tuple[dict[str, Any], ...]
    artifact: Mapping[str, Any] | None
    required_anchor_bars: int
    required_distribution_bars: int | None


def compile_volume_profile_config(config: Mapping[str, Any]) -> CompiledVolumeProfileSpec:
    _closed_fields(config, {"version", "distributionInputMode", "priceBinning", "window", "allocation", "valueArea", "outputs", "artifactPolicy"}, "config")
    if config.get("version") != VOLUME_PROFILE_VERSION:
        raise PriceDistributionError("volume_profile_config_invalid", f"version must be `{VOLUME_PROFILE_VERSION}`.", path="version")
    mode = str(config.get("distributionInputMode") or "")
    if mode not in {"anchor_bars", "distribution_bars"}:
        raise PriceDistributionError("volume_profile_input_mode_invalid", "distributionInputMode must be anchor_bars or distribution_bars.", path="distributionInputMode")

    price = _mapping(config.get("priceBinning"), "priceBinning")
    _closed_fields(price, {"mode", "tickSizeDecimal", "ticksPerBin", "alignment", "levelPriceConvention", "offGridPricePolicy"}, "priceBinning")
    required_constants = {
        "mode": "ticks", "alignment": "instrument_tick_grid",
        "levelPriceConvention": "bin_center", "offGridPricePolicy": "error",
    }
    for key, expected in required_constants.items():
        if price.get(key) != expected:
            raise PriceDistributionError("volume_profile_config_invalid", f"priceBinning.{key} must be `{expected}`.", path=f"priceBinning.{key}")
    try:
        tick_size = Decimal(str(price.get("tickSizeDecimal")))
    except (InvalidOperation, ValueError) as exc:
        raise PriceDistributionError("volume_profile_tick_size_invalid", "tickSizeDecimal must be a positive decimal string.", path="priceBinning.tickSizeDecimal") from exc
    if not tick_size.is_finite() or tick_size <= 0:
        raise PriceDistributionError("volume_profile_tick_size_invalid", "tickSizeDecimal must be positive.", path="priceBinning.tickSizeDecimal")
    ticks_per_bin = _integer(price.get("ticksPerBin"), "priceBinning.ticksPerBin", minimum=1)

    window = _mapping(config.get("window"), "window")
    _closed_fields(window, {"type", "bars", "minimumPeriods", "includeCurrentAnchorBar"}, "window")
    if window.get("type") != "rolling_bars":
        raise PriceDistributionError("volume_profile_window_invalid", "Only rolling_bars is supported.", path="window.type")
    window_bars = _integer(window.get("bars"), "window.bars", minimum=1)
    minimum_periods = _integer(window.get("minimumPeriods"), "window.minimumPeriods", minimum=1)
    if minimum_periods > window_bars:
        raise PriceDistributionError("volume_profile_window_invalid", "minimumPeriods cannot exceed bars.", path="window.minimumPeriods")
    include_current = window.get("includeCurrentAnchorBar")
    if not isinstance(include_current, bool):
        raise PriceDistributionError("volume_profile_window_invalid", "includeCurrentAnchorBar must be boolean.", path="window.includeCurrentAnchorBar")

    allocation = _mapping(config.get("allocation"), "allocation")
    _closed_fields(allocation, {"mode", "coveragePolicy", "minimumCoverageRatio", "volumeReconciliationTolerancePct"}, "allocation")
    allocation_mode = str(allocation.get("mode") or "")
    if allocation_mode not in {"uniform_range", "close", "typical_price"}:
        raise PriceDistributionError("volume_profile_allocation_invalid", "Unknown allocation mode.", path="allocation.mode")
    if allocation.get("coveragePolicy") != "require_complete":
        raise PriceDistributionError("volume_profile_coverage_invalid", "V1 coveragePolicy must be require_complete.", path="allocation.coveragePolicy")
    minimum_coverage = _number(allocation.get("minimumCoverageRatio"), "allocation.minimumCoverageRatio", minimum=0.0, maximum=1.0)
    volume_tolerance = _number(allocation.get("volumeReconciliationTolerancePct"), "allocation.volumeReconciliationTolerancePct", minimum=0.0)

    value_area = _mapping(config.get("valueArea"), "valueArea")
    _closed_fields(value_area, {"enabled", "percentage", "method", "pocTieBreak", "expansionTieBreak"}, "valueArea")
    constants = {
        "enabled": True,
        "method": "contiguous_from_poc",
        "pocTieBreak": "closest_to_weighted_mean_then_lower",
        "expansionTieBreak": "include_both",
    }
    for key, expected in constants.items():
        if value_area.get(key) != expected:
            raise PriceDistributionError("volume_profile_value_area_invalid", f"valueArea.{key} must be {expected!r}.", path=f"valueArea.{key}")
    percentage = _number(value_area.get("percentage"), "valueArea.percentage", minimum=0.0, maximum=1.0, exclusive_minimum=True)

    raw_outputs = config.get("outputs")
    if not isinstance(raw_outputs, Sequence) or isinstance(raw_outputs, (str, bytes)) or not raw_outputs:
        raise PriceDistributionError("volume_profile_output_invalid", "outputs must be a non-empty array.", path="outputs")
    outputs = tuple(str(item) for item in raw_outputs)
    unknown_outputs = sorted(set(outputs) - set(VOLUME_PROFILE_OUTPUTS))
    if unknown_outputs or len(set(outputs)) != len(outputs):
        raise PriceDistributionError("volume_profile_output_invalid", f"Unknown or duplicate outputs: {', '.join(unknown_outputs) or 'duplicate field'}.", path="outputs")

    artifact = _mapping(config.get("artifactPolicy"), "artifactPolicy")
    _closed_fields(artifact, {"mode"}, "artifactPolicy")
    artifact_mode = str(artifact.get("mode") or "")
    if artifact_mode not in {"none", "latest"}:
        raise PriceDistributionError("volume_profile_artifact_invalid", "artifactPolicy.mode must be none or latest.", path="artifactPolicy.mode")
    return CompiledVolumeProfileSpec(
        distribution_input_mode=mode,
        binning=PriceBinningSpec(tick_size, ticks_per_bin),
        window_bars=window_bars,
        minimum_periods=minimum_periods,
        include_current=include_current,
        allocation_mode=allocation_mode,
        minimum_coverage_ratio=minimum_coverage,
        volume_tolerance_pct=volume_tolerance,
        value_area_percentage=percentage,
        outputs=outputs,
        artifact_mode=artifact_mode,
    )


def _complete_databento_trade_distribution(anchor, members, anchor_end, member_ends):
    if not members or anchor_end.microsecond or int(anchor_end.timestamp()) % 300:
        return False
    traded = (anchor, *members)
    volumes = [row.get("volume") for row in traded]
    if (any(row.get(DATABENTO_TRADE_BARS_FIELD) != DATABENTO_TRADE_BARS_VERSION for row in traded)
            or any(end.microsecond or int(end.timestamp()) % 60 for end in member_ends)
            or any(type(volume) not in (int, float) or not (0 < volume <= 2**53 and int(volume) == volume)
                   for volume in volumes)):
        return False
    return (members[0].get("open") == anchor.get("open")
            and members[-1].get("close") == anchor.get("close")
            and max(row["high"] for row in members) == anchor.get("high")
            and min(row["low"] for row in members) == anchor.get("low")
            and sum(int(volume) for volume in volumes[1:]) == volumes[0])


def evaluate_volume_profile(
    anchor_bars: Sequence[Mapping[str, Any]],
    distribution_bars: Sequence[Mapping[str, Any]] | None,
    spec: CompiledVolumeProfileSpec,
) -> VolumeProfileEvaluation:
    anchors = [dict(row) for row in anchor_bars]
    if not anchors:
        raise PriceDistributionError("volume_profile_anchor_missing", "anchorBars must not be empty.", path="anchorBars")
    anchor_seconds = _timeframe_seconds(anchors, "anchorBars")
    anchor_symbol = _single_symbol(anchors, "anchorBars")
    anchor_ends = [_bar_end(row, anchor_seconds, path=f"anchorBars[{index}]") for index, row in enumerate(anchors)]
    _strictly_increasing(anchor_ends, "anchorBars")

    bucket_contributions: list[dict[int, float]] = []
    coverage: list[float] = []
    quality = {
        ("anchor_bars", "uniform_range"): "APPROX_BAR_RANGE",
        ("distribution_bars", "uniform_range"): "APPROX_INTRABAR",
        ("anchor_bars", "close"): "APPROX_CLOSE",
        ("distribution_bars", "close"): "APPROX_CLOSE",
        ("anchor_bars", "typical_price"): "APPROX_TYPICAL_PRICE",
        ("distribution_bars", "typical_price"): "APPROX_TYPICAL_PRICE",
    }[(spec.distribution_input_mode, spec.allocation_mode)]
    required_distribution: int | None = None

    if spec.distribution_input_mode == "anchor_bars":
        if distribution_bars is not None:
            raise PriceDistributionError("volume_profile_input_mode_mismatch", "distributionBars must be disconnected in anchor_bars mode.", path="distributionBars")
        bucket_contributions = [contribution_for_bar(row, spec.binning, allocation_mode=spec.allocation_mode, row_index=index, max_active_bins=spec.max_active_bins) for index, row in enumerate(anchors)]
        coverage = [1.0] * len(anchors)
    else:
        if distribution_bars is None:
            raise PriceDistributionError("volume_profile_input_mode_mismatch", "distributionBars is required in distribution_bars mode.", path="distributionBars")
        distributions = [dict(row) for row in distribution_bars]
        distribution_seconds = _timeframe_seconds(distributions, "distributionBars")
        if distribution_seconds >= anchor_seconds or anchor_seconds % distribution_seconds:
            raise PriceDistributionError("volume_profile_timeframe_invalid", "distribution timeframe must divide and be smaller than anchor timeframe.", path="distributionBars")
        if _single_symbol(distributions, "distributionBars") != anchor_symbol:
            raise PriceDistributionError("volume_profile_symbol_mismatch", "anchorBars and distributionBars symbols must match.", path="distributionBars")
        expected = anchor_seconds // distribution_seconds
        required_distribution = spec.required_anchor_bars * expected
        distribution_ends = [_bar_end(row, distribution_seconds, path=f"distributionBars[{index}]") for index, row in enumerate(distributions)]
        available = [_available_at(row, distribution_ends[index], path=f"distributionBars[{index}]") for index, row in enumerate(distributions)]
        _strictly_increasing(available, "distributionBars.availableAt")
        first_distribution_start = distribution_ends[0] - timedelta(seconds=distribution_seconds)
        pointer = 0
        for anchor_index, anchor_end in enumerate(anchor_ends):
            # An anchor always owns its fixed timeframe interval. Using the
            # previous *available* anchor end would absorb lower-timeframe bars
            # from a skipped/incomplete bucket into the next anchor.
            previous_end = anchor_end - timedelta(seconds=anchor_seconds)
            members: list[Mapping[str, Any]] = []
            while pointer < len(distributions) and distribution_ends[pointer] <= previous_end:
                pointer += 1
            scan = pointer
            while scan < len(distributions) and distribution_ends[scan] <= anchor_end:
                if available[scan] > anchor_end:
                    raise PriceDistributionError("volume_profile_future_data", "distribution bar is not available by anchor end.", path=f"distributionBars[{scan}].availableAt")
                members.append(distributions[scan])
                scan += 1
            ratio = len(members) / expected
            leading_history_unavailable = previous_end < first_distribution_start
            if (not leading_history_unavailable and len(members) < expected
                    and anchor_seconds == 300 and distribution_seconds == 60
                    and _complete_databento_trade_distribution(
                        anchors[anchor_index], members, anchor_end, distribution_ends[pointer:scan])):
                ratio = 1.0
            pointer = scan
            coverage.append(ratio)
            if ratio + 1e-12 < spec.minimum_coverage_ratio and not leading_history_unavailable:
                raise PriceDistributionError("volume_profile_distribution_incomplete", f"Anchor {anchor_index} coverage {ratio:.6f} is incomplete.", path=f"anchorBars[{anchor_index}]")
            if leading_history_unavailable:
                bucket_contributions.append({})
                continue
            anchor_volume = _number(anchors[anchor_index].get("volume"), f"anchorBars[{anchor_index}].volume", minimum=0.0)
            member_volume = math.fsum(_number(row.get("volume"), f"distributionBars.volume", minimum=0.0) for row in members)
            denominator = max(abs(anchor_volume), 1e-12)
            mismatch_pct = abs(member_volume - anchor_volume) / denominator * 100.0
            if mismatch_pct > spec.volume_tolerance_pct + 1e-12:
                raise PriceDistributionError("volume_profile_volume_mismatch", f"Anchor {anchor_index} volume mismatch is {mismatch_pct:.6f}%.", path=f"anchorBars[{anchor_index}].volume")
            bucket_contributions.append(merge_distributions([
                contribution_for_bar(row, spec.binning, allocation_mode=spec.allocation_mode, row_index=index, max_active_bins=spec.max_active_bins)
                for index, row in enumerate(members)
            ]))

    feature_rows: list[dict[str, Any]] = []
    latest_artifact: dict[str, Any] | None = None
    latest_artifact_profile: dict[int, float] | None = None
    latest_artifact_metrics = None
    latest_artifact_end: datetime | None = None
    active_profile: dict[int, float] = {}
    center_cache: dict[int, float] = {}
    active_start = 0
    active_end = 0
    for index, anchor in enumerate(anchors):
        end_index = index + 1 if spec.include_current else index
        start_index = max(0, end_index - spec.window_bars)
        while active_end < end_index:
            for bin_index, value in bucket_contributions[active_end].items():
                active_profile[bin_index] = active_profile.get(bin_index, 0.0) + float(value)
            active_end += 1
        while active_start < start_index:
            for bin_index, value in bucket_contributions[active_start].items():
                current = active_profile.get(bin_index, 0.0)
                updated = current - float(value)
                tolerance = max(math.ulp(current), math.ulp(float(value)), 1e-12) * 8
                if updated <= 0.0 or abs(updated) <= tolerance:
                    active_profile.pop(bin_index, None)
                else:
                    active_profile[bin_index] = updated
            active_start += 1
        observation_count = end_index - start_index
        window_coverage = min(coverage[start_index:end_index], default=None)
        ready = (
            observation_count >= spec.minimum_periods
            and window_coverage is not None
            and window_coverage + 1e-12 >= spec.minimum_coverage_ratio
        )
        row = _feature_clock_row(anchor, anchor_ends[index])
        row.update({
            "profileReady": ready,
            "profileQuality": quality,
            "profileObservationCount": observation_count,
            "distributionCoverageRatio": window_coverage,
        })
        metrics = None
        profile: dict[int, float] = {}
        if ready:
            profile = active_profile
            if len(profile) > spec.max_active_bins or len(profile) * max(observation_count, 1) > spec.max_dense_cells:
                raise PriceDistributionError("volume_profile_bin_limit_exceeded", "Profile exceeds configured dense resource limits.", path=f"anchorBars[{index}]")
            metrics = compute_profile_metrics(
                profile,
                spec.binning,
                close=anchor.get("close"),
                value_area_percentage=spec.value_area_percentage,
                center_cache=center_cache,
            )
            ready = metrics is not None
            row["profileReady"] = ready
        values = metrics.values if metrics is not None else {}
        for output in spec.outputs:
            row[output] = values.get(output)
        if metrics is not None and spec.artifact_mode == "latest":
            latest_artifact_profile = dict(profile)
            latest_artifact_metrics = metrics
            latest_artifact_end = anchor_ends[index]
        feature_rows.append(row)
    if latest_artifact_profile is not None and latest_artifact_metrics is not None and latest_artifact_end is not None:
        bins = list(range(min(latest_artifact_profile), max(latest_artifact_profile) + 1))
        latest_artifact = {
            "anchorEnd": latest_artifact_end.isoformat(),
            "priceCenters": [spec.binning.bin_center(bin_index) for bin_index in bins],
            "totalVolumeByBin": [latest_artifact_profile.get(bin_index, 0.0) for bin_index in bins],
            "pocBin": latest_artifact_metrics.poc_bin,
            "vahBin": latest_artifact_metrics.vah_bin,
            "valBin": latest_artifact_metrics.val_bin,
            "quality": quality,
        }
    return VolumeProfileEvaluation(
        feature_rows=tuple(feature_rows),
        artifact={"volumeProfile": latest_artifact} if latest_artifact is not None else None,
        required_anchor_bars=spec.required_anchor_bars,
        required_distribution_bars=required_distribution,
    )


def _feature_clock_row(row: Mapping[str, Any], end: datetime) -> dict[str, Any]:
    result = dict(row)
    rendered_end = end.isoformat()
    result["end"] = result.get("end") or rendered_end
    result["eventTime"] = result.get("eventTime") or result.get("timestamp") or rendered_end
    result["availableAt"] = result.get("availableAt") or rendered_end
    result["is_closed"] = bool(result.get("is_closed", result.get("isClosed", True)))
    return result


def _bar_end(row: Mapping[str, Any], timeframe_seconds: int, *, path: str) -> datetime:
    if row.get("is_closed", row.get("isClosed", True)) is False:
        raise PriceDistributionError("volume_profile_open_bar", "Only closed bars are supported.", path=path)
    raw = row.get("end") or row.get("closeTime")
    if raw is not None:
        return _datetime(raw, path=f"{path}.end")
    timestamp = _datetime(row.get("timestamp") or row.get("time"), path=f"{path}.timestamp")
    return timestamp + timedelta(seconds=timeframe_seconds)


def _available_at(row: Mapping[str, Any], default: datetime, *, path: str) -> datetime:
    return _datetime(row["availableAt"], path=f"{path}.availableAt") if row.get("availableAt") is not None else default


def _datetime(value: Any, *, path: str) -> datetime:
    token = str(value or "").strip()
    if token.endswith("Z"):
        token = token[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(token)
    except ValueError as exc:
        raise PriceDistributionError("volume_profile_clock_invalid", f"{path} must be ISO-8601.", path=path) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _timeframe_seconds(rows: Sequence[Mapping[str, Any]], path: str) -> int:
    if not rows:
        raise PriceDistributionError("volume_profile_input_missing", f"{path} must not be empty.", path=path)
    # History rows inherit the workflow token (5m), while streaming rows
    # retain the cache token (bar_5m). Compare canonical identities rather
    # than rejecting aliases of the same interval.
    timeframes = {
        normalize_workflow_timeframe_token(row.get("timeframe") or row.get("interval"))
        for row in rows
    }
    if len(timeframes) != 1:
        raise PriceDistributionError("volume_profile_timeframe_invalid", f"{path} must use one timeframe.", path=path)
    seconds = workflow_timeframe_seconds(next(iter(timeframes)))
    if seconds is None:
        raise PriceDistributionError("volume_profile_timeframe_invalid", f"{path} timeframe is unsupported.", path=path)
    return seconds


def _single_symbol(rows: Sequence[Mapping[str, Any]], path: str) -> str:
    symbols = {str(row.get("symbol") or "").strip().upper() for row in rows}
    if len(symbols) != 1 or not next(iter(symbols)):
        raise PriceDistributionError("volume_profile_symbol_invalid", f"{path} must use one non-empty symbol.", path=path)
    return next(iter(symbols))


def _strictly_increasing(values: Sequence[datetime], path: str) -> None:
    if any(right <= left for left, right in zip(values, values[1:], strict=False)):
        raise PriceDistributionError("volume_profile_clock_invalid", f"{path} must be strictly increasing without duplicates.", path=path)


def _mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise PriceDistributionError("volume_profile_config_invalid", f"{path} must be an object.", path=path)
    return value


def _closed_fields(value: Mapping[str, Any], allowed: set[str], path: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise PriceDistributionError("volume_profile_config_invalid", f"{path} contains unknown fields: {', '.join(unknown)}.", path=path)


def _integer(value: Any, path: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise PriceDistributionError("volume_profile_config_invalid", f"{path} must be an integer >= {minimum}.", path=path)
    return value


def _number(value: Any, path: str, *, minimum: float, maximum: float | None = None, exclusive_minimum: bool = False) -> float:
    if isinstance(value, bool):
        raise PriceDistributionError("volume_profile_config_invalid", f"{path} must be numeric.", path=path)
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise PriceDistributionError("volume_profile_config_invalid", f"{path} must be numeric.", path=path) from exc
    if not math.isfinite(result) or result < minimum or exclusive_minimum and result <= minimum or maximum is not None and result > maximum:
        raise PriceDistributionError("volume_profile_config_invalid", f"{path} is outside its allowed range.", path=path)
    return result


__all__ = [
    "CompiledVolumeProfileSpec",
    "VOLUME_PROFILE_DIAGNOSTICS",
    "VOLUME_PROFILE_OUTPUTS",
    "VOLUME_PROFILE_VERSION",
    "VolumeProfileEvaluation",
    "compile_volume_profile_config",
    "evaluate_volume_profile",
]
