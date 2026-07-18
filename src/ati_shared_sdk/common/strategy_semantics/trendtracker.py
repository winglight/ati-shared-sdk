"""Shared TrendTracker signal semantics."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from .indicators import adx_series, atr_series, hma_series, percentile_linear, rsi_series


def emit_trendtracker_state_machine_signals(
    bars: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any] | None = None,
    *,
    symbol: str | None = None,
    experiment_id: str | None = None,
    replay_source: str = "common_trendtracker_state_machine",
) -> list[dict[str, Any]]:
    config_map = dict(config or {})
    if len(bars) < 80:
        return []
    closes = [_coerce_float(bar.get("close"), 0.0) for bar in bars]
    highs = [_coerce_float(bar.get("high") if bar.get("high") is not None else bar.get("close"), 0.0) for bar in bars]
    lows = [_coerce_float(bar.get("low") if bar.get("low") is not None else bar.get("close"), 0.0) for bar in bars]
    volumes = [_coerce_float(bar.get("volume"), 0.0) for bar in bars]
    timestamps = [bar.get("timestamp") or bar.get("time") or bar.get("end") or bar.get("start") for bar in bars]

    hma_len = _coerce_positive_int(config_map.get("hmaLen"), 55)
    rsi_len = _coerce_positive_int(config_map.get("rsiLen"), 14)
    rsi_mid = _coerce_float(config_map.get("rsiMid"), 50.0)
    adx_len = _coerce_positive_int(config_map.get("adxLen"), 14)
    adx_smooth = _coerce_positive_int(config_map.get("adxSmooth"), 14)
    min_bars_confirm = max(_coerce_positive_int(config_map.get("minBarsConfirm"), 1), 1)
    use_adx_filter = _coerce_bool(config_map.get("useAdxFilter"), default=True)
    adx_thresh = _coerce_float(config_map.get("adxThresh"), 15.0)
    use_atr_norm_slope = _coerce_bool(config_map.get("useAtrNormSlope"), default=True)
    slope_lookback = max(_coerce_positive_int(config_map.get("slopeLookback"), 4), 1)
    atr_len_slope = _coerce_positive_int(config_map.get("atrLenSlope"), 14)
    atr_len_trade = _coerce_positive_int(config_map.get("atrLenTrade"), 14)
    auto_slope_thresh = _coerce_bool(config_map.get("autoSlopeThresh"), default=True)
    auto_len = max(_coerce_positive_int(config_map.get("autoLen"), 600), 10)
    auto_pct = _coerce_float(config_map.get("autoPct"), 75.0)
    cap_mult = _coerce_float(config_map.get("capMult"), 1.8)
    cap_floor = _coerce_float(config_map.get("capFloor"), 6.0)
    strong_slope_pct = _coerce_float(config_map.get("strongSlopePct"), 10.0)
    trend_hyst_pct = _coerce_float(config_map.get("trendHystPct"), 2.0)
    tp1_mult = _coerce_float(config_map.get("tp1Mult"), 0.8)
    tp2_mult = _coerce_float(config_map.get("tp2Mult"), 1.6)
    tp3_mult = _coerce_float(config_map.get("tp3Mult"), 2.4)
    sl_mult = _coerce_float(config_map.get("slMult"), 0.6)
    vol_spike_mult = _coerce_float(config_map.get("volSpikeMult"), 1.5)

    hma = hma_series(closes, hma_len)
    rsi = rsi_series(closes, rsi_len)
    atr_slope = atr_series(highs, lows, closes, atr_len_slope, timestamps=timestamps)
    atr_trade = atr_series(highs, lows, closes, atr_len_trade, timestamps=timestamps)
    _, _, adx = adx_series(highs, lows, closes, adx_len, adx_smooth)
    volume_sma = _sma_series(volumes, 20)

    trend = 0
    up_count = 0
    dn_count = 0
    previous_long_ready = False
    previous_short_ready = False
    signals: list[dict[str, Any]] = []

    for index, bar in enumerate(bars):
        if index + 1 < 80:
            continue
        close = closes[index]
        hma_value = hma[index]
        rsi_value = rsi[index]
        adx_value = adx[index]
        atr_s = atr_slope[index]
        atr_t = atr_trade[index]
        if hma_value is None or rsi_value is None or index < slope_lookback:
            continue
        previous_hma = hma[index - slope_lookback]
        if previous_hma is None:
            continue
        raw_slope = float(hma_value) - float(previous_hma)
        if use_atr_norm_slope and atr_s not in (None, 0):
            hma_slope_pct = (raw_slope / float(atr_s)) * 100.0
        elif index > 0 and hma[index - 1] not in (None, 0):
            hma_slope_pct = ((float(hma_value) - float(hma[index - 1])) / float(hma[index - 1])) * 100.0
        else:
            hma_slope_pct = 0.0

        history: list[float] = []
        for offset in range(max(0, index - auto_len + 1), index + 1):
            if offset < slope_lookback or hma[offset] is None or hma[offset - slope_lookback] is None:
                continue
            historical_raw = float(hma[offset]) - float(hma[offset - slope_lookback])
            atr_hist = atr_slope[offset]
            if use_atr_norm_slope and atr_hist not in (None, 0):
                history.append(abs((historical_raw / float(atr_hist)) * 100.0))
            elif offset > 0 and hma[offset - 1] not in (None, 0):
                history.append(abs(((float(hma[offset]) - float(hma[offset - 1])) / float(hma[offset - 1])) * 100.0))

        auto_threshold = percentile_linear(history, auto_pct) if len(history) >= auto_len else None
        median_abs_slope = percentile_linear(history, 50.0) if len(history) >= auto_len else None
        cap_value = max(cap_floor, (median_abs_slope or 0.0) * cap_mult)
        slope_threshold_raw = auto_threshold if auto_slope_thresh and auto_threshold is not None else cap_floor
        slope_threshold = min(slope_threshold_raw, cap_value)

        adx_ok = (not use_adx_filter) or (adx_value is not None and float(adx_value) >= adx_thresh)
        want_up = hma_slope_pct > slope_threshold and close >= float(hma_value) and float(rsi_value) >= rsi_mid and adx_ok
        want_down = hma_slope_pct < -slope_threshold and close <= float(hma_value) and float(rsi_value) <= rsi_mid and adx_ok
        up_count = min(up_count + 1, 100000) if want_up else 0
        dn_count = min(dn_count + 1, 100000) if want_down else 0
        up_confirmed = up_count >= min_bars_confirm
        dn_confirmed = dn_count >= min_bars_confirm
        abs_slope = abs(hma_slope_pct)
        up_strong = up_confirmed and abs_slope >= strong_slope_pct and (adx_value is not None and float(adx_value) >= adx_thresh)
        dn_strong = dn_confirmed and abs_slope >= strong_slope_pct and (adx_value is not None and float(adx_value) >= adx_thresh)

        if trend <= 0 and up_confirmed and (trend == 0 or hma_slope_pct > trend_hyst_pct):
            trend = 2 if up_strong else 1
        elif trend >= 0 and dn_confirmed and (trend == 0 or hma_slope_pct < -trend_hyst_pct):
            trend = -2 if dn_strong else -1

        long_ready = up_confirmed and close >= float(hma_value) and hma_slope_pct > slope_threshold and adx_ok
        short_ready = dn_confirmed and close <= float(hma_value) and hma_slope_pct < -slope_threshold and adx_ok
        action = None
        if long_ready and not previous_long_ready:
            action = "BUY"
        elif short_ready and not previous_short_ready:
            action = "SELL"
        previous_long_ready = long_ready
        previous_short_ready = short_ready
        if action is None:
            continue

        stop_loss = None
        take_profits: list[float] = []
        if atr_t not in (None, 0):
            stop_loss = close - (float(atr_t) * sl_mult) if action == "BUY" else close + (float(atr_t) * sl_mult)
            if action == "BUY":
                take_profits = [close + (float(atr_t) * mult) for mult in (tp1_mult, tp2_mult, tp3_mult)]
            else:
                take_profits = [close - (float(atr_t) * mult) for mult in (tp1_mult, tp2_mult, tp3_mult)]

        payload = {
            "barIndex": index,
            "timestamp": _timestamp_to_iso(bar.get("timestamp") or bar.get("time")),
            "symbol": symbol,
            "action": action,
            "side": action,
            "price": close,
            "entryPrice": close,
            "trend": trend,
            "rsi": rsi_value,
            "adx": adx_value,
            "atr": atr_t,
            "hma": hma_value,
            "hmaSlopePct": hma_slope_pct,
            "slopeThreshold": slope_threshold,
            "stopLoss": stop_loss,
            "takeProfits": take_profits,
            "volumeSpike": bool(volume_sma[index] and volumes[index] >= float(volume_sma[index]) * vol_spike_mult),
            "reason": f"trendtracker_{action.lower()}_qualified",
            "confidence": 0.79,
            "replaySource": replay_source,
        }
        if experiment_id is not None:
            payload["experimentId"] = experiment_id
        signals.append(payload)
    return signals


def _sma_series(values: Sequence[float], period: int) -> list[float | None]:
    result: list[float | None] = []
    for index in range(len(values)):
        if index + 1 < period:
            result.append(None)
            continue
        window = values[index - period + 1 : index + 1]
        result.append(sum(window) / float(period))
    return result


def _timestamp_to_iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _coerce_float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        return default if value is None else float(value)
    except (TypeError, ValueError):
        return default


def _coerce_positive_int(value: Any, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _coerce_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if not lowered:
            return default
        return lowered in {"1", "true", "yes", "on"}
    if value is None:
        return default
    return bool(value)
