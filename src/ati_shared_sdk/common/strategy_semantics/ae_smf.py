"""AE-SMF liquidity sweep strategy semantics shared by all runners."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

from .indicators import atr_series


@dataclass(frozen=True)
class AeSmfEvaluation:
    feature_rows: list[dict[str, Any]]
    signals: list[dict[str, Any]]


def _to_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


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


def _sort_bars(bars: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    def key(row: Mapping[str, Any]) -> tuple[str, int]:
        return (str(row.get("timestamp") or row.get("time") or row.get("end") or row.get("start") or ""), 0)

    return sorted([dict(item) for item in bars if isinstance(item, Mapping)], key=key)


def _ema(values: Sequence[float | None], length: int) -> list[float | None]:
    length = max(int(length), 1)
    alpha = 2.0 / (length + 1.0)
    output: list[float | None] = []
    current: float | None = None
    for value in values:
        if value is None:
            output.append(current)
            continue
        current = value if current is None else ((value * alpha) + (current * (1.0 - alpha)))
        output.append(current)
    return output


def _feature_config(config: Mapping[str, Any], feature_type: str) -> Mapping[str, Any]:
    features = config.get("features")
    if not isinstance(features, Sequence) or isinstance(features, (str, bytes)):
        return {}
    normalized = feature_type.strip().lower()
    for item in features:
        if isinstance(item, Mapping) and str(item.get("type") or "").strip().lower() == normalized:
            params = item.get("params")
            return params if isinstance(params, Mapping) else {}
    return {}


def _has_feature(config: Mapping[str, Any], feature_type: str) -> bool:
    features = config.get("features")
    if not isinstance(features, Sequence) or isinstance(features, (str, bytes)):
        return False
    normalized = feature_type.strip().lower()
    return any(
        isinstance(item, Mapping)
        and str(item.get("type") or "").strip().lower() == normalized
        for item in features
    )


def supports_ae_smf_semantics(indicator_config: Mapping[str, Any], signal_config: Mapping[str, Any]) -> bool:
    rules = signal_config.get("rules")
    if not isinstance(rules, Sequence) or isinstance(rules, (str, bytes)) or not rules:
        return False
    return (
        _has_feature(indicator_config, "confirmed_pivot_pools")
        and _has_feature(indicator_config, "liquidity_sweep")
        and _has_feature(indicator_config, "online_draw_on_liquidity_feature_set")
        and _has_feature(indicator_config, "ucb_threshold_by_trend_strength_regime")
    )


def evaluate_ae_smf_liquidity_sweep(
    bars: Sequence[Mapping[str, Any]],
    indicator_config: Mapping[str, Any],
    signal_config: Mapping[str, Any],
    *,
    symbol: str | None = None,
    replay_source: str = "ae_smf_shared",
) -> AeSmfEvaluation:
    rows = _sort_bars(bars)
    closes = [_to_float(row.get("close")) for row in rows]
    highs = [_to_float(row.get("high")) or close for row, close in zip(rows, closes, strict=False)]
    lows = [_to_float(row.get("low")) or close for row, close in zip(rows, closes, strict=False)]
    timestamps = [row.get("timestamp") or row.get("time") or row.get("end") or row.get("start") for row in rows]
    atr_cfg = _feature_config(indicator_config, "atr")
    atr_len = max(_to_int(atr_cfg.get("length"), 14), 1)
    atr_values = atr_series(highs, lows, closes, atr_len, timestamps=timestamps)
    ema21 = _ema(closes, 21)
    ema50 = _ema(closes, 50)
    ema200 = _ema(closes, 200)

    pivot_cfg = _feature_config(indicator_config, "pivot_high_low")
    pools_cfg = _feature_config(indicator_config, "confirmed_pivot_pools")
    draw_cfg = _feature_config(indicator_config, "online_draw_on_liquidity_feature_set")
    threshold_cfg = _feature_config(indicator_config, "ucb_threshold_by_trend_strength_regime")
    piv_len = max(_to_int(pivot_cfg.get("pivLen"), 10), 1)
    max_pools = max(_to_int(pools_cfg.get("maxPools"), 8), 1)
    remove_taken = bool(pools_cfg.get("removeTakenPools", True))
    warmup_bars = max(
        _to_int(draw_cfg.get("warmupBars"), 150),
        _to_int((signal_config.get("evaluation") or {}).get("warmupBars") if isinstance(signal_config.get("evaluation"), Mapping) else None, 150),
    )
    thr_base = _to_float(threshold_cfg.get("thrBase")) or 0.55
    thr_step = _to_float(threshold_cfg.get("thrStep")) or 0.04
    threshold_arms = max(_to_int(threshold_cfg.get("thresholdArms"), 5), 1)

    buyside_pools: list[dict[str, Any]] = []
    sellside_pools: list[dict[str, Any]] = []
    feature_rows: list[dict[str, Any]] = []
    signals: list[dict[str, Any]] = []
    bullish_decay = 0.0
    bearish_decay = 0.0
    displacement_ewma = 0.0

    def nearest(levels: list[dict[str, Any]], close: float, side: str) -> dict[str, Any]:
        if side == "buy":
            candidates = [item for item in levels if float(item["price"]) > close]

            def distance(item: Mapping[str, Any]) -> float:
                return float(item["price"]) - close
        else:
            candidates = [item for item in levels if float(item["price"]) < close]

            def distance(item: Mapping[str, Any]) -> float:
                return close - float(item["price"])
        if not candidates:
            return {"exists": False}
        chosen = min(candidates, key=distance)
        return {**chosen, "exists": True}

    for index, row in enumerate(rows):
        close = closes[index]
        high = highs[index]
        low = lows[index]
        atr = atr_values[index]
        if close is None or high is None or low is None:
            continue

        confirmed_pivot_high = None
        confirmed_pivot_low = None
        if index >= (piv_len * 2):
            pivot_index = index - piv_len
            high_window = [value for value in highs[pivot_index - piv_len : pivot_index + piv_len + 1] if value is not None]
            low_window = [value for value in lows[pivot_index - piv_len : pivot_index + piv_len + 1] if value is not None]
            pivot_high = highs[pivot_index]
            pivot_low = lows[pivot_index]
            if pivot_high is not None and high_window and pivot_high >= max(high_window):
                confirmed_pivot_high = pivot_high
                buyside_pools.append({"price": pivot_high, "barIndex": pivot_index, "timestamp": _timestamp(timestamps[pivot_index])})
                buyside_pools = buyside_pools[-max_pools:]
            if pivot_low is not None and low_window and pivot_low <= min(low_window):
                confirmed_pivot_low = pivot_low
                sellside_pools.append({"price": pivot_low, "barIndex": pivot_index, "timestamp": _timestamp(timestamps[pivot_index])})
                sellside_pools = sellside_pools[-max_pools:]

        nearest_buy = nearest(buyside_pools, close, "buy")
        nearest_sell = nearest(sellside_pools, close, "sell")
        buy_price = _to_float(nearest_buy.get("price"))
        sell_price = _to_float(nearest_sell.get("price"))
        bullish_sweep = sell_price is not None and low < sell_price and close > sell_price
        bearish_sweep = buy_price is not None and high > buy_price and close < buy_price
        if bullish_sweep:
            bullish_decay = 1.0
        else:
            bullish_decay *= 0.85
        if bearish_sweep:
            bearish_decay = 1.0
        else:
            bearish_decay *= 0.85
        previous_close = closes[index - 1] if index > 0 else close
        displacement = abs(close - (previous_close if previous_close is not None else close)) / max(atr or 0.0, 1e-9)
        displacement_ewma = (displacement_ewma * 0.8) + (displacement * 0.2)

        if buy_price is not None and sell_price is not None and buy_price > sell_price:
            pd_pos = max(0.0, min(1.0, (close - sell_price) / (buy_price - sell_price)))
        else:
            pd_pos = 0.5
        trend_raw = ((ema50[index] or close) - (ema200[index] or close)) / max(atr or 0.0, 1e-9)
        trend_strength = abs(math.tanh(trend_raw))
        arm = min(int(trend_strength * threshold_arms), threshold_arms - 1)
        adaptive_threshold = max(0.5, min(0.95, thr_base + (arm * thr_step)))
        buy_distance = ((buy_price - close) / max(atr or 0.0, 1e-9)) if buy_price is not None else 0.0
        sell_distance = ((close - sell_price) / max(atr or 0.0, 1e-9)) if sell_price is not None else 0.0
        score = (
            (bullish_decay - bearish_decay) * 1.35
            + (0.5 - pd_pos) * 1.1
            + math.tanh(((ema21[index] or close) - (ema50[index] or close)) / max(atr or 0.0, 1e-9)) * 0.35
            + math.tanh(sell_distance - buy_distance) * 0.25
            + min(displacement_ewma, 3.0) * 0.08
        )
        p_buy = max(0.0, min(1.0, 1.0 / (1.0 + math.exp(-score))))
        structure_direction = "bullish" if (ema50[index] or close) >= (ema200[index] or close) else "bearish"
        liquidity_sweep = (
            "bullish"
            if bullish_sweep and not bearish_sweep
            else "bearish"
            if bearish_sweep and not bullish_sweep
            else None
        )
        confirmed_pivot_pools = {
            "buyside": list(buyside_pools),
            "sellside": list(sellside_pools),
        }
        feature = {
            "symbol": symbol or row.get("symbol"),
            "barIndex": index,
            "timestamp": _timestamp(timestamps[index]),
            "open": _to_float(row.get("open")),
            "high": high,
            "low": low,
            "close": close,
            "atr": atr,
            "ema21": ema21[index],
            "ema50": ema50[index],
            "ema200": ema200[index],
            "pivotHigh": confirmed_pivot_high,
            "pivotLow": confirmed_pivot_low,
            "confirmedPivotPools": confirmed_pivot_pools,
            "liquidityPools": confirmed_pivot_pools,
            "nearestBuysidePool": nearest_buy,
            "nearestSellsidePool": nearest_sell,
            "liquiditySweep": liquidity_sweep,
            "bullishSellsideSweep": bullish_sweep,
            "bearishBuysideSweep": bearish_sweep,
            "pdPos": pd_pos,
            "pBuy": p_buy,
            "adaptiveThreshold": adaptive_threshold,
            "structureDirection": structure_direction,
            "sweptBarExtreme": low if bullish_sweep else high if bearish_sweep else None,
            "targetLiquidityPool": nearest_buy if bullish_sweep else nearest_sell if bearish_sweep else None,
            "warmupBars": warmup_bars,
        }
        feature_rows.append(feature)
        signal = _evaluate_rules(feature, signal_config, replay_source=replay_source)
        if signal is not None:
            signals.append(signal)

        if remove_taken:
            buyside_pools = [item for item in buyside_pools if high <= float(item["price"])]
            sellside_pools = [item for item in sellside_pools if low >= float(item["price"])]

    return AeSmfEvaluation(feature_rows=feature_rows, signals=signals)


def _evaluate_rules(feature: Mapping[str, Any], signal_config: Mapping[str, Any], *, replay_source: str) -> dict[str, Any] | None:
    rules = signal_config.get("rules")
    if not isinstance(rules, Sequence) or isinstance(rules, (str, bytes)):
        return None
    matched: list[tuple[str, Mapping[str, Any]]] = []
    thresholds = signal_config.get("thresholds")
    threshold_map = dict(thresholds) if isinstance(thresholds, Mapping) else {}
    feature_with_thresholds = dict(feature)
    long_threshold = _to_float(threshold_map.get("pBuyLong"))
    short_threshold = _to_float(threshold_map.get("pBuyShort"))
    if long_threshold is not None:
        feature_with_thresholds["adaptiveThreshold"] = long_threshold
    if short_threshold is not None:
        feature_with_thresholds["shortPBuyThreshold"] = short_threshold
    else:
        adaptive = _to_float(feature_with_thresholds.get("adaptiveThreshold"))
        feature_with_thresholds["shortPBuyThreshold"] = None if adaptive is None else 1.0 - adaptive
    for rule in rules:
        if not isinstance(rule, Mapping):
            continue
        conditions = rule.get("all")
        if not isinstance(conditions, Sequence) or isinstance(conditions, (str, bytes)):
            continue
        normalized_conditions = [_normalize_threshold_condition(str(condition), threshold_map) for condition in conditions]
        if all(_condition_passes(condition, feature_with_thresholds) for condition in normalized_conditions):
            side = str(rule.get("signal") or "").strip().lower()
            if side in {"long", "buy"}:
                matched.append(("BUY", rule))
            elif side in {"short", "sell"}:
                matched.append(("SELL", rule))
    if len({item[0] for item in matched}) != 1:
        return None
    action, rule = matched[0]
    close = _to_float(feature.get("close"))
    atr = _to_float(feature.get("atr")) or 0.0
    stop_loss = None
    take_profit = None
    if action == "BUY":
        stop_loss = (_to_float(feature.get("sweptBarExtreme")) or close or 0.0) - (0.3 * atr)
        target = feature.get("nearestBuysidePool")
        take_profit = _to_float(target.get("price")) if isinstance(target, Mapping) else None
        confidence = _to_float(feature.get("pBuy")) or 0.5
    else:
        stop_loss = (_to_float(feature.get("sweptBarExtreme")) or close or 0.0) + (0.3 * atr)
        target = feature.get("nearestSellsidePool")
        take_profit = _to_float(target.get("price")) if isinstance(target, Mapping) else None
        confidence = 1.0 - (_to_float(feature.get("pBuy")) or 0.5)
    if close is None or take_profit is None:
        return None
    return {
        "symbol": feature.get("symbol"),
        "action": action,
        "side": action,
        "timestamp": feature.get("timestamp"),
        "barIndex": feature.get("barIndex"),
        "price": close,
        "entryPrice": close,
        "stopLoss": stop_loss,
        "takeProfit": take_profit,
        "takeProfits": [take_profit],
        "confidence": confidence,
        "reason": "ae_smf_liquidity_sweep",
        "pBuy": feature.get("pBuy"),
        "adaptiveThreshold": feature_with_thresholds.get("adaptiveThreshold"),
        "shortPBuyThreshold": feature_with_thresholds.get("shortPBuyThreshold"),
        "pdPos": feature.get("pdPos"),
        "targetLiquidityPool": feature.get("targetLiquidityPool"),
        "replaySource": replay_source,
        "trace": {
            "rule": "ae_smf_liquidity_sweep",
            "matchedSignal": rule.get("signal"),
            "feature": dict(feature_with_thresholds),
            "thresholds": threshold_map,
        },
    }


def _normalize_threshold_condition(condition: str, thresholds: Mapping[str, Any]) -> str:
    if "pBuy >= adaptiveThreshold" in condition and _to_float(thresholds.get("pBuyLong")) is not None:
        return condition.replace("adaptiveThreshold", "adaptiveThreshold")
    if "pBuy <= 1 - adaptiveThreshold" in condition:
        return condition.replace("1 - adaptiveThreshold", "shortPBuyThreshold")
    return condition


def _field_value(name: str, feature: Mapping[str, Any]) -> Any:
    current: Any = feature
    for part in name.split("."):
        if isinstance(current, Mapping):
            current = current.get(part)
        else:
            return None
    return current


def _condition_passes(condition: str, feature: Mapping[str, Any]) -> bool:
    condition = condition.strip()
    for operator in (">=", "<=", "==", ">", "<"):
        if operator not in condition:
            continue
        left_raw, right_raw = [part.strip() for part in condition.split(operator, 1)]
        left = _field_value(left_raw, feature)
        right = _resolve_operand(right_raw, feature)
        if operator == "==":
            return left == right
        left_float = _to_float(left)
        right_float = _to_float(right)
        if left_float is None or right_float is None:
            return False
        if operator == ">=":
            return left_float >= right_float
        if operator == "<=":
            return left_float <= right_float
        if operator == ">":
            return left_float > right_float
        if operator == "<":
            return left_float < right_float
    return False


def _resolve_operand(value: str, feature: Mapping[str, Any]) -> Any:
    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if value.startswith("1 - "):
        inner = _to_float(_field_value(value[4:].strip(), feature))
        return None if inner is None else 1.0 - inner
    parsed = _to_float(value)
    if parsed is not None:
        return parsed
    return _field_value(value, feature)
