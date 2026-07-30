"""The single feature contract used to validate Signal Rule DSL workflows."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ati_shared_sdk.common.strategy_semantics.signal_rule_engine_dsl import DEFAULT_SIGNAL_RULE_FEATURES

SUPPORTED_DECLARATIVE_INDICATORS = frozenset({
    "atr",
    "bullish_bearish_candle_volume_ratio",
    "ema",
    "session_vwap",
    "weighted_quadratic_regression",
})

SUPPORTED_CONFIGURED_FEATURE_TYPES = frozenset({
    "rsi",
    "cci",
    "adx",
    "wavetrend",
    "lorentzian_classification",
    "atr",
    "pivot_high_low",
    "confirmed_pivot_pools",
    "liquidity_sweep",
    "online_draw_on_liquidity_feature_set",
    "ucb_threshold_by_trend_strength_regime",
})

CONFIGURED_FEATURE_TYPES_REQUIRING_OUTPUTS = frozenset({
    "rsi",
    "cci",
    "adx",
    "wavetrend",
    "lorentzian_classification",
})


def available_signal_rule_features(workflow: Any, signal_node_id: str | None = None) -> set[str]:
    """Return features produced by a signal node's direct indicator-pack inputs.

    This is intentionally declaration based for workflow validation; runtime then
    enforces the identical names against the materialized feature rows.
    """
    features = set(DEFAULT_SIGNAL_RULE_FEATURES)
    nodes = list(getattr(workflow, "nodes", ()) or ())
    if signal_node_id is None:
        signal_nodes = [node for node in nodes if getattr(node, "type", None) == "decision.signal_rule_engine"]
    else:
        signal_nodes = [node for node in nodes if getattr(node, "node_id", None) == signal_node_id]
    upstream_ids = {
        getattr(edge, "from_node_id", None)
        for edge in (getattr(workflow, "edges", ()) or ())
        if getattr(edge, "to_node_id", None) in {getattr(node, "node_id", None) for node in signal_nodes}
        and getattr(edge, "to_input_key", None) == "features"
    }

    def add_name(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            features.add(value.strip())

    def add_output_names(value: Any) -> None:
        if isinstance(value, str):
            add_name(value)
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            for item in value:
                if isinstance(item, str):
                    add_name(item)
                elif isinstance(item, Mapping):
                    for key in ("outputs", "featureOutputs", "outputFeatures"):
                        add_output_names(item.get(key))

    for node in nodes:
        if not getattr(node, "enabled", True) or getattr(node, "node_id", None) not in upstream_ids:
            continue
        config = getattr(node, "config", {})
        if not isinstance(config, Mapping):
            continue
        if getattr(node, "type", None) == "feature.state_machine":
            exports = config.get("exports")
            if isinstance(exports, Mapping):
                features.update(str(key).strip() for key in exports if str(key).strip())
            continue
        if getattr(node, "type", None) == "feature.asof_join":
            declared = config.get("outputFeatures")
            add_output_names(declared)
            continue
        if getattr(node, "type", None) == "feature.market_regime_classifier":
            features.update(
                {
                    "marketRegime",
                    "trendDirection",
                    "directionalityState",
                    "directionalityScore",
                    "volatilityState",
                    "volatilityScore",
                    "marketRegimeConfidence",
                    "previousMarketRegime",
                    "regimeChanged",
                    "regimeBarsHeld",
                    "regimeReasonCodes",
                }
            )
            continue
        if getattr(node, "type", None) != "feature.indicator_pack":
            continue
        indicators = config.get("indicators")
        if isinstance(indicators, Sequence) and not isinstance(indicators, (str, bytes)):
            for indicator in indicators:
                if not isinstance(indicator, Mapping):
                    continue
                name = str(indicator.get("name") or "").strip().lower()
                if name in SUPPORTED_DECLARATIVE_INDICATORS:
                    add_output_names(indicator.get("outputs"))
        for key in ("features", "customFeatures", "featureSpecs"):
            add_output_names(config.get(key))
        derived = config.get("derivedFeatures")
        if isinstance(derived, Mapping):
            features.update(str(key).strip() for key in derived if str(key).strip())
    return features
