"""Shared pre-entry trend risk evaluation helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping, Sequence

from ati_shared_sdk.common.risk_semantics import MtfAlignmentResult, evaluate_mtf_alignment, market_regime_filter_enabled
from ati_shared_sdk.common.risk_semantics.pre_entry import numeric_trend_direction

DEFAULT_SCORE_WEIGHTS: dict[str, float] = {
    "trend_alignment": 0.30,
    "regime_quality": 0.20,
    "entry_location": 0.20,
    "execution_safety": 0.15,
    "time_window": 0.10,
    "market_context": 0.05,
}


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        token = value.strip()
        if not token:
            return None
        try:
            return float(token)
        except ValueError:
            return None
    return None


def _coerce_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if not token:
            return default
        return token in {"1", "true", "yes", "on"}
    if value is None:
        return default
    return bool(value)


def _coerce_str(value: Any) -> str | None:
    if value is None:
        return None
    token = str(value).strip()
    return token or None


def _coerce_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _extract_payload_data(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        return {}
    data = payload.get("data")
    if isinstance(data, Mapping):
        return dict(data)
    return dict(payload)


def _feature_latest(payload: Any) -> dict[str, Any]:
    data = _extract_payload_data(payload)
    latest = data.get("latest")
    if isinstance(latest, Mapping):
        return dict(latest)
    return data


def _feature_latest_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes, bytearray)):
        return [_feature_latest(item) for item in payload if isinstance(item, Mapping)]
    latest = _feature_latest(payload)
    return [latest] if latest else []


def _normalize_side(value: Any) -> str | None:
    token = _coerce_str(value)
    if token is None:
        return None
    normalized = token.upper()
    if normalized in {"BUY", "LONG"}:
        return "long"
    if normalized in {"SELL", "SHORT"}:
        return "short"
    return None


def _resolve_action_from_decision(decision: Mapping[str, Any]) -> str | None:
    action = None
    data = decision.get("data")
    if isinstance(data, Mapping):
        action = data.get("action")
    if action is None:
        action = decision.get("action")
    return _normalize_side(action)


def _resolve_bias(latest: Mapping[str, Any]) -> str | None:
    trend = latest.get("trend")
    explicit = numeric_trend_direction(trend) or _normalize_side(
        trend
        or latest.get("trendBias")
        or latest.get("bias")
        or latest.get("direction")
    )
    if explicit is not None:
        return explicit
    close = _coerce_float(latest.get("close"))
    hma = _coerce_float(latest.get("hma"))
    ema_fast = _coerce_float(latest.get("ema_fast") or latest.get("emaFast"))
    ema_slow = _coerce_float(latest.get("ema_slow") or latest.get("emaSlow"))
    vwap = _coerce_float(latest.get("vwap"))
    if close is not None and hma is not None:
        if close > hma:
            return "long"
        if close < hma:
            return "short"
    if ema_fast is not None and ema_slow is not None:
        if ema_fast > ema_slow:
            return "long"
        if ema_fast < ema_slow:
            return "short"
    if close is not None and vwap is not None:
        if close > vwap:
            return "long"
        if close < vwap:
            return "short"
    return None


def _resolve_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    token = _coerce_str(value)
    if token is None:
        return None
    normalized = token.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None


def _time_to_minutes(value: str) -> int | None:
    token = value.strip()
    if not token or ":" not in token:
        return None
    hour_text, minute_text = token.split(":", 1)
    try:
        hour = int(hour_text)
        minute = int(minute_text)
    except ValueError:
        return None
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        return None
    return hour * 60 + minute


def _time_in_window(timestamp: datetime, window: str) -> bool:
    token = window.strip()
    if "-" not in token:
        return False
    start_text, end_text = token.split("-", 1)
    start = _time_to_minutes(start_text)
    end = _time_to_minutes(end_text)
    if start is None or end is None:
        return False
    current = timestamp.hour * 60 + timestamp.minute
    if start <= end:
        return start <= current <= end
    return current >= start or current <= end


@dataclass(slots=True)
class PreEntryRiskEvaluationResult:
    decision: str
    direction: str
    score: float
    confidence: float
    reasons: list[str] = field(default_factory=list)
    actions: dict[str, Any] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)
    scores: dict[str, float] = field(default_factory=dict)
    rule_results: dict[str, str] = field(default_factory=dict)
    effective_qty: float = 0.0

    def to_payload(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "direction": self.direction,
            "score": self.score,
            "confidence": self.confidence,
            "reasons": list(self.reasons),
            "actions": dict(self.actions),
            "diagnostics": dict(self.diagnostics),
            "scores": dict(self.scores),
            "ruleResults": dict(self.rule_results),
            "effectiveQty": self.effective_qty,
        }


def evaluate_pre_entry_trend_risk(
    *,
    decision: Mapping[str, Any] | None = None,
    signal: Mapping[str, Any] | None = None,
    features: Mapping[str, Any] | None = None,
    trend_features: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
    market: Mapping[str, Any] | None = None,
    execution: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> PreEntryRiskEvaluationResult:
    config_map = _coerce_mapping(config)
    decision_map = _coerce_mapping(decision)
    signal_map = _coerce_mapping(signal)
    market_map = _extract_payload_data(market)
    execution_map = _extract_payload_data(execution)
    context_map = _extract_payload_data(context)
    primary = _feature_latest(features)
    trend_items = _feature_latest_items(trend_features)
    trend = trend_items[0] if trend_items else {}
    context_latest = _feature_latest(context)

    direction = _resolve_action_from_decision(decision_map) or _normalize_side(signal_map.get("side")) or "none"
    intended_qty = _coerce_float(signal_map.get("intendedQty") or signal_map.get("quantity")) or 0.0
    if direction == "none":
        return PreEntryRiskEvaluationResult(
            decision="allow",
            direction="none",
            score=1.0,
            confidence=1.0,
            reasons=["No entry direction supplied; trend guardrails skipped."],
            diagnostics={"skipped": True},
            effective_qty=intended_qty,
        )

    reasons: list[str] = []
    hard_failures: list[str] = []
    rule_results: dict[str, str] = {}
    scores: dict[str, float] = {}

    require_alignment = _coerce_bool(config_map.get("requireMtfAlignment"), default=True)
    require_higher_alignment = market_regime_filter_enabled(config_map)
    block_on_misalignment = _coerce_bool(config_map.get("blockOnMtfMisalignment"), default=True)
    block_on_missing_htf = _coerce_bool(config_map.get("blockOnMissingHtf"), default=False)
    primary_bias = _resolve_bias(primary)
    context_bias = _resolve_bias(context_latest)
    higher_biases = [_resolve_bias(item) for item in trend_items]
    if not higher_biases and context_bias is not None:
        higher_biases = [context_bias]
    higher_bias = next((item for item in higher_biases if item is not None), context_bias)
    if not require_higher_alignment:
        alignment = evaluate_mtf_alignment(
            direction=direction, primary_bias=primary_bias, higher_bias=higher_bias,
            require_alignment=require_alignment, require_higher_alignment=False,
            block_on_misalignment=block_on_misalignment, block_on_missing_htf=block_on_missing_htf,
        )
    elif len(higher_biases) <= 1:
        alignment = evaluate_mtf_alignment(
            direction=direction,
            primary_bias=primary_bias,
            higher_bias=higher_bias,
            require_alignment=require_alignment,
            block_on_misalignment=block_on_misalignment,
            block_on_missing_htf=block_on_missing_htf,
        )
    elif not require_alignment:
        alignment = evaluate_mtf_alignment(
            direction=direction,
            primary_bias=primary_bias,
            higher_bias=higher_bias,
            require_alignment=False,
            block_on_misalignment=block_on_misalignment,
            block_on_missing_htf=block_on_missing_htf,
        )
    else:
        missing_count = sum(1 for item in higher_biases if item is None)
        conflicting_biases = [item for item in higher_biases if item is not None and item != direction]
        mtf_reasons: list[str] = []
        mtf_hard_failures: list[str] = []
        if primary_bias != direction:
            reason = "MTF primary trend conflicts with entry direction."
            mtf_reasons.append(reason)
            if block_on_misalignment:
                mtf_hard_failures.append(reason)
        if conflicting_biases:
            reason = "MTF higher-timeframe trend alignment conflicts with entry direction."
            mtf_reasons.append(reason)
            if block_on_misalignment:
                mtf_hard_failures.append(reason)
        if missing_count:
            reason = "MTF higher-timeframe trend input missing."
            mtf_reasons.append(reason)
            if block_on_missing_htf:
                mtf_hard_failures.append(reason)
        if not mtf_reasons:
            alignment = evaluate_mtf_alignment(
                direction=direction,
                primary_bias=primary_bias,
                higher_bias=direction,
                require_alignment=True,
                block_on_misalignment=block_on_misalignment,
                block_on_missing_htf=block_on_missing_htf,
            )
        else:
            alignment = MtfAlignmentResult(
                score=0.15 if mtf_hard_failures else 0.55,
                state="fail" if conflicting_biases or primary_bias != direction else "missing",
                reasons=tuple(mtf_reasons),
                hard_failures=tuple(mtf_hard_failures),
            )
    alignment_score = alignment.score
    alignment_state = alignment.state
    reasons.extend(alignment.reasons)
    hard_failures.extend(alignment.hard_failures)
    scores["trend_alignment"] = alignment_score
    rule_results["mtf_alignment"] = alignment_state

    min_adx = _coerce_float(config_map.get("minAdx") or config_map.get("minTrendAdx")) or 18.0
    adx = _coerce_float(primary.get("adx") or primary.get("adx_14") or primary.get("ADX"))
    if adx is None:
        regime_score = 0.55
        regime_state = "unknown"
        reasons.append("ADX unavailable; regime treated as neutral.")
    elif adx >= min_adx:
        regime_score = min(1.0, 0.65 + min((adx - min_adx) / 20.0, 0.3))
        regime_state = "pass"
        reasons.append(f"Trend regime accepted with ADX {adx:.2f}.")
    else:
        regime_score = max(0.2, adx / max(min_adx, 1.0) * 0.45)
        regime_state = "soft_fail"
        reasons.append(f"ADX {adx:.2f} indicates choppy regime.")
    scores["regime_quality"] = regime_score
    rule_results["regime_filter"] = regime_state

    price = _coerce_float(
        market_map.get("price")
        or primary.get("close")
        or primary.get("price")
        or decision_map.get("price")
    )
    vwap = _coerce_float(primary.get("vwap") or market_map.get("vwap"))
    atr = _coerce_float(primary.get("atr") or primary.get("atr_14") or primary.get("atr14"))
    max_distance_to_vwap_atr = _coerce_float(config_map.get("maxDistanceToVwapAtr")) or 1.5
    entry_location_score = 0.55
    entry_location_state = "unknown"
    if price is not None and vwap is not None and atr and atr > 0:
        distance = abs(price - vwap) / atr
        if distance <= max_distance_to_vwap_atr:
            entry_location_score = max(0.6, 1.0 - distance / max(max_distance_to_vwap_atr * 2.0, 1.0))
            entry_location_state = "pass"
            reasons.append(f"Entry location is within {distance:.2f} ATR of VWAP.")
        else:
            entry_location_score = max(0.15, 1.0 - distance / max(max_distance_to_vwap_atr * 3.0, 1.0))
            entry_location_state = "soft_fail"
            reasons.append(f"Entry is extended {distance:.2f} ATR from VWAP.")
    else:
        reasons.append("Entry location inputs missing; location treated as neutral.")
    scores["entry_location"] = entry_location_score
    rule_results["entry_location"] = entry_location_state

    max_spread_ticks = _coerce_float(config_map.get("maxSpreadTicks")) or 2.0
    max_slippage_ticks = _coerce_float(config_map.get("maxEstimatedSlippageTicks")) or 2.0
    min_liquidity_score = _coerce_float(config_map.get("minLiquidityScore")) or 0.35
    block_on_high_execution_risk = _coerce_bool(config_map.get("blockOnHighExecutionRisk"), default=True)
    spread_ticks = _coerce_float(execution_map.get("spreadTicks") or execution_map.get("spread_ticks"))
    slippage_ticks = _coerce_float(
        execution_map.get("estimatedSlippageTicks") or execution_map.get("estimated_slippage_ticks")
    )
    liquidity_score = _coerce_float(execution_map.get("liquidityScore") or execution_map.get("book_liquidity_score"))
    imbalance_conflict = _coerce_bool(execution_map.get("imbalanceConflict"), default=False)
    execution_score = 0.7
    execution_state = "pass"
    if spread_ticks is not None and spread_ticks > max_spread_ticks:
        execution_score = 0.1
        execution_state = "hard_fail"
        reason = f"Spread {spread_ticks:.2f} ticks exceeds limit {max_spread_ticks:.2f}."
        reasons.append(reason)
        if block_on_high_execution_risk:
            hard_failures.append(reason)
    elif slippage_ticks is not None and slippage_ticks > max_slippage_ticks:
        execution_score = 0.1
        execution_state = "hard_fail"
        reason = (
            f"Estimated slippage {slippage_ticks:.2f} ticks exceeds limit {max_slippage_ticks:.2f}."
        )
        reasons.append(reason)
        if block_on_high_execution_risk:
            hard_failures.append(reason)
    else:
        if liquidity_score is not None and liquidity_score < min_liquidity_score:
            execution_score = min(execution_score, 0.45)
            execution_state = "soft_fail"
            reasons.append(f"Top-of-book liquidity score {liquidity_score:.2f} is thin.")
        if imbalance_conflict:
            execution_score = min(execution_score, 0.4)
            execution_state = "soft_fail"
            reasons.append("Order-book imbalance conflicts with entry direction.")
        if execution_state == "pass":
            reasons.append("Execution compatibility passed.")
    scores["execution_safety"] = execution_score
    rule_results["execution_check"] = execution_state

    timestamp = _resolve_timestamp(
        signal_map.get("timestamp")
        or decision_map.get("timestamp")
        or context_map.get("timestamp")
    )
    blocked_windows = config_map.get("blockedWindows") or config_map.get("blocked_windows") or []
    allowed_windows = config_map.get("allowedWindows") or config_map.get("allowed_windows") or []
    block_on_event_window = _coerce_bool(config_map.get("blockOnEventWindow"), default=True)
    is_event_window = _coerce_bool(
        context_map.get("isEventWindow")
        or context_map.get("event_window")
        or signal_map.get("isEventWindow")
    )
    time_window_score = 0.8
    time_window_state = "pass"
    if is_event_window and block_on_event_window:
        time_window_score = 0.0
        time_window_state = "hard_fail"
        reason = "Entry falls inside an event-risk blackout window."
        reasons.append(reason)
        hard_failures.append(reason)
    elif timestamp is not None:
        blocked = any(
            isinstance(item, str) and _time_in_window(timestamp, item) for item in blocked_windows if item
        )
        if blocked:
            time_window_score = 0.0
            time_window_state = "hard_fail"
            reason = "Entry falls inside a blocked trading window."
            reasons.append(reason)
            hard_failures.append(reason)
        elif allowed_windows:
            allowed = any(
                isinstance(item, str) and _time_in_window(timestamp, item) for item in allowed_windows if item
            )
            if allowed:
                reasons.append("Entry is inside an allowed trading window.")
            else:
                time_window_score = 0.2
                time_window_state = "soft_fail"
                reasons.append("Entry is outside preferred trading windows.")
    else:
        time_window_score = 0.55
        time_window_state = "unknown"
        reasons.append("Timestamp missing; time-window checks treated as neutral.")
    scores["time_window"] = time_window_score
    rule_results["time_window"] = time_window_state

    market_context_score = _coerce_float(
        context_map.get("marketContextScore")
        or context_map.get("contextScore")
        or context_map.get("relativeStrengthScore")
    )
    if market_context_score is None:
        market_context_score = 0.55
        market_context_state = "unknown"
        reasons.append("Market context unavailable; context treated as neutral.")
    else:
        market_context_state = "pass" if market_context_score >= 0.55 else "soft_fail"
        reasons.append(f"Market context score is {market_context_score:.2f}.")
    scores["market_context"] = market_context_score
    rule_results["market_context"] = market_context_state

    configured_weights = _coerce_mapping(config_map.get("weights"))
    weights = dict(DEFAULT_SCORE_WEIGHTS)
    for key in weights:
        override = _coerce_float(configured_weights.get(key))
        if override is not None and override >= 0:
            weights[key] = override
    total_weight = sum(weights.values()) or 1.0
    score = sum(scores[key] * weights.get(key, 0.0) for key in scores) / total_weight

    allow_threshold = _coerce_float(config_map.get("allowThreshold")) or 0.75
    degrade_threshold = _coerce_float(config_map.get("degradeThreshold")) or 0.55
    decision_value = "block"
    if not hard_failures and score >= allow_threshold:
        decision_value = "allow"
    elif not hard_failures and score >= degrade_threshold:
        decision_value = "degrade"

    actions: dict[str, Any] = {}
    effective_qty = intended_qty
    if decision_value == "degrade":
        configured_multiplier = _coerce_float(config_map.get("degradePositionMultiplier"))
        multiplier = configured_multiplier if configured_multiplier is not None else 0.5
        effective_qty = max(0.0, intended_qty * max(multiplier, 0.0))
        actions = {
            "max_position_multiplier": multiplier,
            "require_limit_order": _coerce_bool(config_map.get("degradeRequireLimitOrder"), default=True),
            "cancel_if_slippage_gt_ticks": _coerce_float(config_map.get("degradeMaxSlippageTicks")) or 1.0,
            "ttl_seconds": _coerce_float(config_map.get("degradeTtlSeconds")) or 20.0,
        }
    elif decision_value == "block":
        effective_qty = 0.0

    diagnostics = {
        "direction": direction,
        "primaryBias": primary_bias,
        "higherTimeframeBias": higher_bias,
        "higherTimeframeBiases": higher_biases,
        "contextBias": _resolve_bias(context_latest),
        "adx": adx,
        "price": price,
        "vwap": vwap,
        "atr": atr,
        "spreadTicks": spread_ticks,
        "estimatedSlippageTicks": slippage_ticks,
        "liquidityScore": liquidity_score,
        "hardFailures": list(hard_failures),
    }
    confidence = max(0.0, min(1.0, score if not hard_failures else min(score, 0.35)))

    return PreEntryRiskEvaluationResult(
        decision=decision_value,
        direction=direction,
        score=round(score, 4),
        confidence=round(confidence, 4),
        reasons=reasons,
        actions=actions,
        diagnostics=diagnostics,
        scores={key: round(value, 4) for key, value in scores.items()},
        rule_results=rule_results,
        effective_qty=round(effective_qty, 8),
    )
