"""Tension-flow BOS stretch reversal semantics shared by Studio runners."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from .indicators import hma_series


_NY = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class TensionFlowBosEvaluation:
    feature_rows: list[dict[str, Any]]
    signals: list[dict[str, Any]]


def _to_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _to_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _timestamp(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    if value is None:
        return None
    return str(value)


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _session_time(value: str, default: time) -> time:
    text = str(value or "").strip()
    if not text:
        return default
    try:
        hour, minute = text.split(":", 1)
        return time(int(hour), int(minute[:2]))
    except (TypeError, ValueError):
        return default


def _sort_bars(bars: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        [dict(item) for item in bars if isinstance(item, Mapping)],
        key=lambda row: str(row.get("timestamp") or row.get("time") or row.get("end") or row.get("start") or ""),
    )


def _indicator_by_name(config: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    features = config.get("features")
    if not isinstance(features, Sequence) or isinstance(features, (str, bytes)):
        return {}
    normalized = name.strip().lower()
    for item in features:
        if isinstance(item, Mapping) and str(item.get("type") or "").strip().lower() == normalized:
            params = item.get("params")
            return params if isinstance(params, Mapping) else item
    return {}


def _derived_threshold(config: Mapping[str, Any], key: str, default: float) -> float:
    derived = config.get("derivedFeatures")
    if not isinstance(derived, Mapping):
        return default
    expression = str(derived.get(key) or "")
    numbers = re.findall(r"[-+]?\d+(?:\.\d+)?", expression)
    if not numbers:
        return default
    value = _to_float(numbers[-1])
    return abs(value) if value is not None else default


def supports_tension_flow_bos_semantics(indicator_config: Mapping[str, Any], signal_config: Mapping[str, Any]) -> bool:
    rules = signal_config.get("rules")
    derived = indicator_config.get("derivedFeatures")
    if not isinstance(rules, Mapping) or not isinstance(derived, Mapping):
        return False
    required_rules = {"longTensionFlow", "shortTensionFlow", "bosLongWithStretch", "bosShortWithStretch"}
    if not required_rules.issubset({str(key) for key in derived}):
        return False
    long_rule = rules.get("long")
    short_rule = rules.get("short")
    return isinstance(long_rule, Mapping) and isinstance(short_rule, Mapping)


def evaluate_tension_flow_bos_signals(
    bars: Sequence[Mapping[str, Any]],
    indicator_config: Mapping[str, Any],
    signal_config: Mapping[str, Any],
    *,
    symbol: str | None = None,
    replay_source: str = "tension_flow_bos_shared",
) -> TensionFlowBosEvaluation:
    rows = _sort_bars(bars)
    opens = [_to_float(row.get("open")) for row in rows]
    highs = [_to_float(row.get("high")) for row in rows]
    lows = [_to_float(row.get("low")) for row in rows]
    closes = [_to_float(row.get("close")) for row in rows]
    timestamps = [row.get("timestamp") or row.get("time") or row.get("end") or row.get("start") for row in rows]

    hma_cfg = _indicator_by_name(indicator_config, "HMA")
    hma_len = max(_to_int(hma_cfg.get("length"), 50), 1)
    bos_cfg = _indicator_by_name(indicator_config, "bos_structure")
    structure_len = max(_to_int(bos_cfg.get("structureLength"), 5), 1)
    lookback_offset = max(_to_int(bos_cfg.get("lookbackOffset"), 1), 1)
    fair_cfg = _indicator_by_name(indicator_config, "fair_price_929_body_midpoint")
    capture_time = _session_time(str(fair_cfg.get("captureTime") or "09:29"), time(9, 29))
    timezone = ZoneInfo(str(fair_cfg.get("timezone") or indicator_config.get("timezone") or "America/New_York"))
    lower_stretch = _derived_threshold(indicator_config, "stretchedBelowFairPrice", 25.0)
    upper_stretch = _derived_threshold(indicator_config, "stretchedAboveFairPrice", 25.0)
    session_cfg = signal_config.get("sessionFilter") if isinstance(signal_config.get("sessionFilter"), Mapping) else {}
    session_enabled = bool(session_cfg.get("enabled", True)) if isinstance(session_cfg, Mapping) else True
    session_tz = ZoneInfo(str(session_cfg.get("timezone") or indicator_config.get("timezone") or "America/New_York")) if isinstance(session_cfg, Mapping) else _NY
    session_start = _session_time(str(session_cfg.get("start") or "09:29") if isinstance(session_cfg, Mapping) else "09:29", time(9, 29))
    session_end = _session_time(str(session_cfg.get("end") or "11:00") if isinstance(session_cfg, Mapping) else "11:00", time(11, 0))
    cooldown_cfg = signal_config.get("cooldown") if isinstance(signal_config.get("cooldown"), Mapping) else {}
    cooldown_enabled = bool(cooldown_cfg.get("enabled", True)) if isinstance(cooldown_cfg, Mapping) else True
    cooldown_bars = max(_to_int(cooldown_cfg.get("bars") if isinstance(cooldown_cfg, Mapping) else None, 0), 0)
    direction = str(signal_config.get("direction") or "long_short").strip().lower()

    hma_values = hma_series(closes, hma_len)
    feature_rows: list[dict[str, Any]] = []
    signals: list[dict[str, Any]] = []
    fair_by_day: dict[str, float] = {}
    last_signal_index = -10**9

    for index, row in enumerate(rows):
        dt = _parse_dt(timestamps[index])
        local_dt = dt.astimezone(timezone) if dt and dt.tzinfo is not None else dt.replace(tzinfo=timezone) if dt else None
        session_dt = dt.astimezone(session_tz) if dt and dt.tzinfo is not None else dt.replace(tzinfo=session_tz) if dt else None
        day_key = local_dt.date().isoformat() if local_dt else ""
        open_price = opens[index]
        close = closes[index]
        high = highs[index]
        low = lows[index]
        if local_dt and local_dt.time().hour == capture_time.hour and local_dt.time().minute == capture_time.minute and open_price is not None and close is not None:
            fair_by_day[day_key] = (max(open_price, close) + min(open_price, close)) / 2.0
        fair_price = fair_by_day.get(day_key)
        deviation = close - fair_price if close is not None and fair_price is not None else None
        hma = hma_values[index]
        prev_hma = hma_values[index - 1] if index > 0 else None
        prev2_hma = hma_values[index - 2] if index > 1 else None
        prev_close = closes[index - 1] if index > 0 else None
        hma_slope = hma - prev_hma if hma is not None and prev_hma is not None else None
        prev_hma_slope = prev_hma - prev2_hma if prev_hma is not None and prev2_hma is not None else None
        current_sign = 1 if hma_slope is not None and hma_slope > 0 else -1 if hma_slope is not None and hma_slope < 0 else 0
        previous_sign = 1 if prev_hma_slope is not None and prev_hma_slope > 0 else -1 if prev_hma_slope is not None and prev_hma_slope < 0 else 0
        current_or_previous_flip = bool(current_sign and previous_sign and current_sign != previous_sign)
        close_crosses_above_hma = bool(prev_close is not None and prev_hma is not None and close is not None and hma is not None and prev_close <= prev_hma and close > hma)
        close_crosses_below_hma = bool(prev_close is not None and prev_hma is not None and close is not None and hma is not None and prev_close >= prev_hma and close < hma)
        structure_end = index - lookback_offset
        structure_start = structure_end - structure_len + 1
        prior_highs = [value for value in highs[max(0, structure_start) : structure_end + 1] if value is not None]
        prior_lows = [value for value in lows[max(0, structure_start) : structure_end + 1] if value is not None]
        required_prior = max(1, min(structure_len, structure_end + 1))
        highest_prior = max(prior_highs) if structure_end >= 0 and len(prior_highs) >= required_prior else None
        lowest_prior = min(prior_lows) if structure_end >= 0 and len(prior_lows) >= required_prior else None
        bullish_bos = bool(high is not None and highest_prior is not None and high > highest_prior)
        bearish_bos = bool(low is not None and lowest_prior is not None and low < lowest_prior)
        stretched_below = bool(deviation is not None and deviation <= -lower_stretch)
        stretched_above = bool(deviation is not None and deviation >= upper_stretch)
        confirmed_close = True
        session_passed = True
        if session_enabled and session_dt is not None:
            local_time = session_dt.time()
            session_passed = session_start <= local_time <= session_end if session_start <= session_end else local_time >= session_start or local_time <= session_end
        cooldown_passed = (not cooldown_enabled) or (index - last_signal_index > cooldown_bars)
        long_tension = bool(confirmed_close and hma_slope is not None and hma_slope > 0 and close_crosses_above_hma and not current_or_previous_flip)
        short_tension = bool(confirmed_close and hma_slope is not None and hma_slope < 0 and close_crosses_below_hma and not current_or_previous_flip)
        bos_long = bool(bullish_bos and close is not None and open_price is not None and close > open_price and stretched_below)
        bos_short = bool(bearish_bos and close is not None and open_price is not None and close < open_price and stretched_above)
        row_payload = {
            "barIndex": index,
            "timestamp": _timestamp(timestamps[index]),
            "symbol": symbol or row.get("symbol"),
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
            "hma50": hma,
            "hma50_slope": hma_slope,
            "close_crosses_above_hma50": close_crosses_above_hma,
            "close_crosses_below_hma50": close_crosses_below_hma,
            "current_or_previous_hma_slope_flip": current_or_previous_flip,
            "fairPrice": fair_price,
            "deviationFromFairPrice": deviation,
            "stretchedBelowFairPrice": stretched_below,
            "stretchedAboveFairPrice": stretched_above,
            "highestPriorStructureHigh": highest_prior,
            "lowestPriorStructureLow": lowest_prior,
            "bullishBos": bullish_bos,
            "bearishBos": bearish_bos,
            "longTensionFlow": long_tension,
            "shortTensionFlow": short_tension,
            "bosLongWithStretch": bos_long,
            "bosShortWithStretch": bos_short,
            "confirmed_close": confirmed_close,
            "sessionFilter": {"passed": session_passed},
            "cooldown": {"passed": cooldown_passed},
        }
        feature_rows.append(row_payload)
        action: str | None = None
        reason: str | None = None
        if direction != "short_only" and long_tension and bos_long and session_passed and cooldown_passed:
            action = "BUY"
            reason = "tension_flow_bos_long"
        elif direction != "long_only" and short_tension and bos_short and session_passed and cooldown_passed:
            action = "SELL"
            reason = "tension_flow_bos_short"
        if action:
            last_signal_index = index
            signals.append(
                {
                    **row_payload,
                    "action": action,
                    "side": action,
                    "price": close,
                    "entryPrice": close,
                    "reason": reason,
                    "confidence": 0.74,
                    "replaySource": replay_source,
                    "trace": {
                        "rule": "tension_flow_bos_fair_price_stretch",
                        "sessionPassed": session_passed,
                        "cooldownPassed": cooldown_passed,
                    },
                }
            )
    return TensionFlowBosEvaluation(feature_rows=feature_rows, signals=signals)
