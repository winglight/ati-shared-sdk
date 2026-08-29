"""Deterministic Decimal/tick based price-distribution primitives."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
import math
from typing import Any, Mapping


class PriceDistributionError(ValueError):
    def __init__(self, code: str, message: str, *, path: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.path = path


@dataclass(frozen=True)
class PriceBinningSpec:
    tick_size: Decimal
    ticks_per_bin: int

    @property
    def bin_size(self) -> Decimal:
        return self.tick_size * self.ticks_per_bin

    def tick_index(self, value: Any, *, path: str) -> int:
        try:
            price = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise PriceDistributionError("volume_profile_price_invalid", f"{path} is not a decimal price.", path=path) from exc
        ticks = price / self.tick_size
        integral = ticks.to_integral_value()
        if ticks != integral:
            raise PriceDistributionError(
                "volume_profile_price_off_grid",
                f"{path}={price} is not aligned to tick size {self.tick_size}.",
                path=path,
            )
        return int(integral)

    def bin_index(self, value: Any, *, path: str) -> int:
        return self.tick_index(value, path=path) // self.ticks_per_bin

    def derived_price_bin_index(self, value: Decimal) -> int:
        """Map an exact derived price such as HLC3 without requiring it to be a tradable tick."""
        return int((value / self.bin_size).to_integral_value(rounding=ROUND_FLOOR))

    def bin_center(self, bin_index: int) -> float:
        start_tick = Decimal(bin_index * self.ticks_per_bin)
        center_tick = start_tick + Decimal(self.ticks_per_bin - 1) / Decimal(2)
        return float(center_tick * self.tick_size)


@dataclass(frozen=True)
class ProfileMetrics:
    values: Mapping[str, Any]
    poc_bin: int
    vah_bin: int
    val_bin: int


def contribution_for_bar(
    row: Mapping[str, Any],
    spec: PriceBinningSpec,
    *,
    allocation_mode: str,
    row_index: int,
    max_active_bins: int = 4096,
) -> dict[int, float]:
    for field in ("open", "high", "low", "close"):
        spec.tick_index(row.get(field), path=f"bars[{row_index}].{field}")
    volume = _finite_number(row.get("volume"), path=f"bars[{row_index}].volume")
    if volume < 0:
        raise PriceDistributionError("volume_profile_volume_invalid", "Volume cannot be negative.", path=f"bars[{row_index}].volume")
    if allocation_mode == "uniform_range":
        low_bin = spec.bin_index(row.get("low"), path=f"bars[{row_index}].low")
        high_bin = spec.bin_index(row.get("high"), path=f"bars[{row_index}].high")
        if high_bin < low_bin:
            raise PriceDistributionError("volume_profile_price_invalid", "Bar high must be >= low.", path=f"bars[{row_index}]")
        if high_bin - low_bin + 1 > max_active_bins:
            raise PriceDistributionError(
                "volume_profile_bin_limit_exceeded",
                f"Bar spans more than {max_active_bins} active price bins.",
                path=f"bars[{row_index}]",
            )
        per_bin = volume / (high_bin - low_bin + 1)
        return {bin_index: per_bin for bin_index in range(low_bin, high_bin + 1)}
    if allocation_mode == "close":
        return {spec.bin_index(row.get("close"), path=f"bars[{row_index}].close"): volume}
    if allocation_mode == "typical_price":
        high = _decimal(row.get("high"), path=f"bars[{row_index}].high")
        low = _decimal(row.get("low"), path=f"bars[{row_index}].low")
        close = _decimal(row.get("close"), path=f"bars[{row_index}].close")
        return {spec.derived_price_bin_index((high + low + close) / Decimal(3)): volume}
    raise PriceDistributionError("volume_profile_allocation_invalid", f"Unsupported allocation mode `{allocation_mode}`.", path="allocation.mode")


def merge_distributions(items: list[Mapping[int, float]]) -> dict[int, float]:
    merged: dict[int, float] = {}
    for item in items:
        for bin_index, value in item.items():
            merged[bin_index] = merged.get(bin_index, 0.0) + float(value)
    return {key: value for key, value in merged.items() if value > 0.0}


def compute_profile_metrics(
    profile: Mapping[int, float],
    spec: PriceBinningSpec,
    *,
    close: Any,
    value_area_percentage: float,
    center_cache: dict[int, float] | None = None,
) -> ProfileMetrics | None:
    positive = {int(key): float(value) for key, value in profile.items() if math.isfinite(float(value)) and float(value) > 0.0}
    if not positive:
        return None
    total = math.fsum(positive.values())
    if center_cache is None:
        centers = {key: spec.bin_center(key) for key in positive}
    else:
        centers = {}
        for key in positive:
            center = center_cache.get(key)
            if center is None:
                center = spec.bin_center(key)
                center_cache[key] = center
            centers[key] = center
    weighted_mean = math.fsum(centers[key] * value for key, value in positive.items()) / total
    max_volume = max(positive.values())
    tolerance = max(abs(total) * 1e-12, 1e-12)
    poc_candidates = [key for key, value in positive.items() if abs(value - max_volume) <= tolerance]
    poc_bin = min(poc_candidates, key=lambda key: (abs(centers[key] - weighted_mean), key))

    selected = {poc_bin}
    selected_volume = positive[poc_bin]
    left = poc_bin - 1
    right = poc_bin + 1
    low_bin, high_bin = min(positive), max(positive)
    target = total * value_area_percentage
    while selected_volume + tolerance < target and (left >= low_bin or right <= high_bin):
        left_volume = positive.get(left, 0.0) if left >= low_bin else -1.0
        right_volume = positive.get(right, 0.0) if right <= high_bin else -1.0
        if left_volume >= 0.0 and right_volume >= 0.0 and abs(left_volume - right_volume) <= tolerance:
            selected.update((left, right))
            selected_volume += left_volume + right_volume
            left -= 1
            right += 1
        elif left_volume > right_volume:
            selected.add(left)
            selected_volume += max(left_volume, 0.0)
            left -= 1
        else:
            selected.add(right)
            selected_volume += max(right_volume, 0.0)
            right += 1
    val_bin, vah_bin = min(selected), max(selected)
    poc = centers[poc_bin]
    val = spec.bin_center(val_bin)
    vah = spec.bin_center(vah_bin)
    close_value = _finite_number(close, path="anchor.close")
    variance = math.fsum(value * (centers[key] - weighted_mean) ** 2 for key, value in positive.items()) / total
    upper = math.fsum(value for key, value in positive.items() if key > poc_bin)
    lower = math.fsum(value for key, value in positive.items() if key < poc_bin)
    close_bin = spec.bin_index(close, path="anchor.close")
    return ProfileMetrics(
        values={
            "poc": poc,
            "vah": vah,
            "val": val,
            "profileHigh": spec.bin_center(high_bin),
            "profileLow": spec.bin_center(low_bin),
            "totalVolume": total,
            "pocVolume": positive[poc_bin],
            "pocVolumeShare": positive[poc_bin] / total,
            "valueAreaVolume": math.fsum(positive.get(key, 0.0) for key in range(val_bin, vah_bin + 1)),
            "valueAreaWidth": float(Decimal(vah_bin - val_bin + 1) * spec.bin_size),
            "weightedMeanPrice": weighted_mean,
            "weightedStdPrice": math.sqrt(max(variance, 0.0)),
            "upperVolumeShare": upper / total,
            "lowerVolumeShare": lower / total,
            "insideValueArea": val_bin <= close_bin <= vah_bin,
            "distanceToPoc": close_value - poc,
            "distanceToVah": close_value - vah,
            "distanceToVal": close_value - val,
        },
        poc_bin=poc_bin,
        vah_bin=vah_bin,
        val_bin=val_bin,
    )


def _decimal(value: Any, *, path: str) -> Decimal:
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise PriceDistributionError("volume_profile_price_invalid", f"{path} is not decimal.", path=path) from exc
    if not result.is_finite():
        raise PriceDistributionError("volume_profile_price_invalid", f"{path} must be finite.", path=path)
    return result


def _finite_number(value: Any, *, path: str) -> float:
    if isinstance(value, bool):
        raise PriceDistributionError("volume_profile_number_invalid", f"{path} must be numeric.", path=path)
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise PriceDistributionError("volume_profile_number_invalid", f"{path} must be numeric.", path=path) from exc
    if not math.isfinite(result):
        raise PriceDistributionError("volume_profile_number_invalid", f"{path} must be finite.", path=path)
    return result


__all__ = [
    "PriceBinningSpec",
    "PriceDistributionError",
    "ProfileMetrics",
    "compute_profile_metrics",
    "contribution_for_bar",
    "merge_distributions",
]
