"""Shared higher-timeframe trend-context semantics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Mapping, Sequence

from .indicators import hma_series


@dataclass(frozen=True)
class TrendBiasPoint:
    timestamp: datetime
    bias: str | None


@dataclass(frozen=True)
class TrendBiasContext:
    bias: str | None
    status: str


def compute_trend_bias_series(
    bars: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any] | None = None,
) -> list[TrendBiasPoint]:
    if not bars:
        return []
    config_map = dict(config or {})
    hma_len = _coerce_positive_int(config_map.get("hmaLen"), 55) or 55
    closes = [_coerce_float(bar.get("close"), 0.0) for bar in bars]
    hma_values = hma_series(closes, hma_len)
    series: list[TrendBiasPoint] = []
    for index, bar in enumerate(bars):
        timestamp = parse_timestamp(bar.get("timestamp") or bar.get("time"))
        hma = hma_values[index]
        if timestamp is None or hma is None:
            continue
        close = closes[index]
        if close > float(hma):
            bias: str | None = "long"
        elif close < float(hma):
            bias = "short"
        else:
            bias = None
        series.append(TrendBiasPoint(timestamp=timestamp, bias=bias))
    return series


def latest_trend_at_or_before(
    series: Sequence[TrendBiasPoint | tuple[datetime, str | None]],
    timestamp: datetime,
) -> str | None:
    latest: str | None = None
    target = timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)
    for item in series:
        if isinstance(item, TrendBiasPoint):
            row_time = item.timestamp
            bias = item.bias
        else:
            row_time, bias = item
        row_time = row_time if row_time.tzinfo else row_time.replace(tzinfo=UTC)
        if row_time > target:
            break
        latest = bias
    return latest


def trend_bias_context_at(
    bars: Sequence[Mapping[str, Any]],
    timestamp: Any,
    config: Mapping[str, Any] | None = None,
) -> TrendBiasContext:
    if not bars:
        return TrendBiasContext(bias=None, status="no_bars")
    target = parse_timestamp(timestamp)
    if target is None:
        return TrendBiasContext(bias=None, status="invalid_timestamp")
    saw_bar_before_target = False
    series = compute_trend_bias_series(bars, config)
    latest: str | None = None
    for bar in bars:
        bar_time = parse_timestamp(bar.get("timestamp") or bar.get("time"))
        if bar_time is None:
            continue
        if bar_time > target:
            break
        saw_bar_before_target = True
    for point in series:
        if point.timestamp > target:
            break
        latest = point.bias
    if latest is None:
        return TrendBiasContext(bias=None, status="warmup" if saw_bar_before_target else "no_aligned_bar")
    return TrendBiasContext(bias=latest, status="ready")


def parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if value is None:
        return None
    try:
        text = str(value)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _coerce_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _coerce_positive_int(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default
