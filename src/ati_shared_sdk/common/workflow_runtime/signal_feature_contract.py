"""The single feature contract used to validate Signal Rule DSL workflows."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any

from ati_shared_sdk.common.strategy_semantics.signal_rule_engine_dsl import DEFAULT_SIGNAL_RULE_FEATURES

INDICATOR_PACK_CONFIG_VERSION = "indicator_pack.v2"
INDICATOR_PACK_V3_CONFIG_VERSION = "indicator_pack.v3"

SUPPORTED_CONFIGURED_FEATURE_TYPES = frozenset({
    "rsi",
    "cci",
    "adx",
    "dmi",
    "sma",
    "wma",
    "macd",
    "bollinger_bands",
    "keltner_channels",
    "relative_volume",
    "wavetrend",
    "lorentzian_classification",
    "atr",
    "pivot_high_low",
    "confirmed_pivot_pools",
    "liquidity_sweep",
    "online_draw_on_liquidity_feature_set",
    "ucb_threshold_by_trend_strength_regime",
    "bullish_bearish_candle_volume_ratio",
    "ema",
    "session_vwap",
    "weighted_quadratic_regression",
    "linear_regression",
    "decimal_scale",
})

CONFIGURED_FEATURE_TYPES_REQUIRING_OUTPUTS = SUPPORTED_CONFIGURED_FEATURE_TYPES

CONFIGURED_FEATURE_FIELDS = frozenset({"id", "type", "inputs", "params", "outputs"})

FIXED_SIGNAL_FEATURES_BY_NODE_TYPE: dict[str, frozenset[str]] = {
    "feature.synthetic_spread": frozenset({"spreadDecimal", "spreadLegs"}),
    "feature.rolling_statistics": frozenset(
        {
            "valueDecimal",
            "rollingMeanDecimal",
            "rollingStdDevDecimal",
            "zScoreDecimal",
        }
    ),
}


_LEGACY_INDICATOR_PARAM_KEYS: dict[str, tuple[str, ...]] = {
    "atr": ("period", "length"),
    "ema": ("period", "length"),
    "bullish_bearish_candle_volume_ratio": ("lookback", "zeroVolumeFallback"),
    "session_vwap": ("sessionTimezone", "resetTime"),
    "weighted_quadratic_regression": (
        "lookback",
        "forecastHorizon",
        "weighting",
        "weightStrength",
    ),
    "linear_regression": ("length",),
}

_LEGACY_FEATURE_PARAM_KEYS = frozenset({
    "length",
    "smoothing",
    "pivLen",
    "maxPools",
    "removeTakenPools",
    "warmupBars",
    "thrBase",
    "thrStep",
    "thresholdArms",
})

_DEFAULT_OUTPUTS_BY_FEATURE_TYPE: dict[str, list[str]] = {
    "atr": ["atr14"],
    "rsi": ["rsi"],
    "cci": ["cci"],
    "adx": ["adx"],
    "dmi": ["plusDi", "minusDi", "adx"],
    "sma": ["sma"],
    "wma": ["wma"],
    "macd": ["macd", "macdSignal", "macdHistogram"],
    "bollinger_bands": ["bollingerMiddle", "bollingerUpper", "bollingerLower", "bollingerBandwidth"],
    "keltner_channels": ["keltnerMiddle", "keltnerUpper", "keltnerLower"],
    "relative_volume": ["relativeVolume", "averageVolume"],
    "wavetrend": ["wavetrend"],
    "lorentzian_classification": ["lorentzian_prediction", "lorentzian_signal"],
    "pivot_high_low": ["pivotHigh", "pivotLow"],
    "confirmed_pivot_pools": ["confirmedPivotPools"],
    "liquidity_sweep": ["liquiditySweep"],
    "online_draw_on_liquidity_feature_set": ["drawOnLiquidity"],
    "ucb_threshold_by_trend_strength_regime": ["ucbThreshold"],
    "linear_regression": [
        "linearRegression",
        "linearRegressionSlope",
        "linearRegressionIntercept",
        "linearRegressionRSquared",
        "linearRegressionCorrelation",
    ],
}

REQUIRED_FEATURE_PARAMS: dict[str, frozenset[str]] = {
    "atr": frozenset({"length"}),
    "ema": frozenset({"length"}),
    "bullish_bearish_candle_volume_ratio": frozenset({"lookback", "zeroVolumeFallback"}),
    "session_vwap": frozenset({"sessionTimezone", "resetTime"}),
    "weighted_quadratic_regression": frozenset({"lookback", "forecastHorizon", "weighting", "weightStrength"}),
    "linear_regression": frozenset({"length"}),
    "decimal_scale": frozenset({"multiplierDecimal"}),
    "rsi": frozenset({"length"}),
    "cci": frozenset({"length"}),
    "adx": frozenset({"length"}),
    "dmi": frozenset({"length"}),
    "sma": frozenset({"length"}),
    "wma": frozenset({"length"}),
    "macd": frozenset({"fastLength", "slowLength", "signalLength"}),
    "bollinger_bands": frozenset({"length", "stdDevMultiplier"}),
    "keltner_channels": frozenset({"length", "atrLength", "atrMultiplier"}),
    "relative_volume": frozenset({"lookback"}),
    "wavetrend": frozenset({"channelLength", "averageLength"}),
    "lorentzian_classification": frozenset({"neighborsCount", "maxBarsBack", "predictionHorizonBars", "chronologicalSpacingBars"}),
    "pivot_high_low": frozenset({"pivLen"}),
    "confirmed_pivot_pools": frozenset({"maxPools", "removeTakenPools"}),
    "online_draw_on_liquidity_feature_set": frozenset({"warmupBars"}),
    "ucb_threshold_by_trend_strength_regime": frozenset({"thrBase", "thrStep", "thresholdArms"}),
}

REQUIRED_FEATURE_INPUTS: dict[str, frozenset[str]] = {
    "session_vwap": frozenset({"source"}),
    "rsi": frozenset({"source"}),
    "cci": frozenset({"source"}),
    "wavetrend": frozenset({"source"}),
    "sma": frozenset({"source"}),
    "wma": frozenset({"source"}),
    "macd": frozenset({"source"}),
    "bollinger_bands": frozenset({"source"}),
    "keltner_channels": frozenset({"source"}),
    "lorentzian_classification": frozenset({"featureRefs"}),
    "decimal_scale": frozenset({"source"}),
    "linear_regression": frozenset({"source"}),
}


def _legacy_indicator_to_feature(item: Mapping[str, Any], index: int) -> dict[str, Any]:
    feature_type = str(item.get("name") or "").strip().lower()
    if feature_type not in SUPPORTED_CONFIGURED_FEATURE_TYPES:
        raise ValueError(f"Unsupported legacy indicators[{index}].name `{feature_type or '-'}`.")
    legacy_params = item.get("params") if isinstance(item.get("params"), Mapping) else {}
    params: dict[str, Any] = {}
    for key in _LEGACY_INDICATOR_PARAM_KEYS.get(feature_type, ()):
        source_keys = (key, "period", "length") if key in {"period", "length"} else (key,)
        value = next((item.get(name) for name in source_keys if item.get(name) is not None), None)
        if value is None:
            value = next((legacy_params.get(name) for name in source_keys if legacy_params.get(name) is not None), None)
        if value is not None:
            params["length" if key == "period" else key] = value
    feature: dict[str, Any] = {
        "type": feature_type,
        "params": params,
        "outputs": deepcopy(item.get("outputs")),
    }
    if item.get("id") is not None:
        feature["id"] = item["id"]
    if feature_type == "session_vwap":
        price_source = (
            item.get("priceSource")
            or legacy_params.get("priceSource")
            or legacy_params.get("source")
        )
        if price_source is not None:
            feature["inputs"] = {"source": price_source}
    return feature


def _normalize_legacy_feature(item: Mapping[str, Any]) -> dict[str, Any]:
    feature = deepcopy(dict(item))
    if not str(feature.get("type") or "").strip() and str(feature.get("name") or "").strip():
        raise ValueError("Legacy config.features items require `type`; `name` is retired and is not guessed.")
    feature_type = str(feature.get("type") or "").strip()
    if feature_type == "ATR":
        feature_type = "atr"
    feature["type"] = feature_type.lower()
    params = dict(feature.get("params")) if isinstance(feature.get("params"), Mapping) else {}
    for key in _LEGACY_FEATURE_PARAM_KEYS:
        if feature.get(key) is not None:
            params[key] = feature.pop(key)
    if params:
        feature["params"] = params
    if not feature.get("outputs") and feature["type"] in _DEFAULT_OUTPUTS_BY_FEATURE_TYPE:
        feature["outputs"] = deepcopy(_DEFAULT_OUTPUTS_BY_FEATURE_TYPE[feature["type"]])
    return feature


def migrate_indicator_pack_config_v1_to_v2(config: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministically migrate the retired dual-collection config to v2.

    This is the only compatibility boundary. Validators and runtimes consume
    the returned v2 shape and never interpret ``config.indicators`` directly.
    """

    migrated = deepcopy(dict(config))
    # The feature frame clock is owned by the connected market-bars input.
    # Indicator packs never select or override a subscription timeframe.
    migrated.pop("timeframe", None)
    migrated.pop("interval", None)
    version = str(migrated.get("version") or "").strip()
    if version == INDICATOR_PACK_V3_CONFIG_VERSION:
        if "indicators" in migrated or "features" in migrated or "derivedFeatures" in migrated:
            raise ValueError("indicator_pack.v3 uses config.computations only.")
        return migrated
    if version and version != INDICATOR_PACK_CONFIG_VERSION:
        raise ValueError(f"Unsupported feature.indicator_pack config version `{version}`.")
    if version == INDICATOR_PACK_CONFIG_VERSION and "indicators" in migrated:
        raise ValueError("indicator_pack.v2 forbids config.indicators; use config.features only.")
    if version == INDICATOR_PACK_CONFIG_VERSION:
        return migrated
    features = [
        _normalize_legacy_feature(item)
        for item in migrated.get("features", ())
        if isinstance(item, Mapping)
    ]
    indicators = migrated.pop("indicators", ())
    if isinstance(indicators, Sequence) and not isinstance(indicators, (str, bytes)):
        for index, item in enumerate(indicators):
            if not isinstance(item, Mapping):
                raise ValueError(f"Legacy indicators[{index}] must be an object.")
            features.append(_legacy_indicator_to_feature(item, index))
    migrated["version"] = INDICATOR_PACK_CONFIG_VERSION
    if features or "features" in migrated:
        migrated["features"] = features
    return migrated


def available_signal_rule_features(workflow: Any, signal_node_id: str | None = None) -> set[str]:
    """Return features materialized on a signal node's incoming feature rows.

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
    router_ids = {
        getattr(node, "node_id", None)
        for node in nodes
        if getattr(node, "type", None) == "control.conditional_router"
    }
    routed_upstream_ids = {
        getattr(edge, "from_node_id", None)
        for edge in (getattr(workflow, "edges", ()) or ())
        if getattr(edge, "to_node_id", None) in (upstream_ids & router_ids)
        and getattr(edge, "to_input_key", None) == "context"
    }
    upstream_ids.update(routed_upstream_ids)
    nodes_by_id = {
        getattr(node, "node_id", None): node
        for node in nodes
        if getattr(node, "node_id", None)
    }
    # feature.state_machine appends its exports to a copy of every complete
    # upstream feature row. Follow that lossless pass-through chain so the
    # validator exposes both the original fields and the machine exports.
    pending = list(upstream_ids)
    while pending:
        node_id = pending.pop()
        node = nodes_by_id.get(node_id)
        if getattr(node, "type", None) != "feature.state_machine":
            continue
        for edge in (getattr(workflow, "edges", ()) or ()):
            if (
                getattr(edge, "to_node_id", None) == node_id
                and getattr(edge, "to_input_key", None) == "features"
            ):
                source_id = getattr(edge, "from_node_id", None)
                if source_id and source_id not in upstream_ids:
                    upstream_ids.add(source_id)
                    pending.append(source_id)

    def add_name(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            features.add(value.strip())

    def add_output_names(value: Any) -> None:
        if isinstance(value, str):
            add_name(value)
        elif isinstance(value, Mapping):
            for item in value.values():
                add_name(item)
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
        fixed_features = FIXED_SIGNAL_FEATURES_BY_NODE_TYPE.get(
            str(getattr(node, "type", None) or "")
        )
        if fixed_features is not None:
            features.update(fixed_features)
            continue
        if getattr(node, "type", None) != "feature.indicator_pack":
            continue
        for key in ("features", "customFeatures", "featureSpecs"):
            add_output_names(config.get(key))
        computations = config.get("computations")
        if isinstance(computations, Sequence) and not isinstance(computations, (str, bytes)):
            for computation in computations:
                if isinstance(computation, Mapping):
                    add_output_names(computation.get("outputs"))
        derived = config.get("derivedFeatures")
        if isinstance(derived, Mapping):
            features.update(str(key).strip() for key in derived if str(key).strip())
    return features


def available_state_machine_features(workflow: Any, state_machine_node_id: str) -> set[str]:
    """Return the declared row fields available to one state-machine node.

    State-machine expressions previously accepted arbitrary names and resolved a
    misspelled or invented feature to ``None`` at runtime.  That turns otherwise
    invalid generated strategies into silent zero-signal workflows.  Keep this
    declaration-based, like the Signal Rule Engine contract, so every generation,
    save, direct run, simulation and backtest path observes the same rule.
    """

    features = set(DEFAULT_SIGNAL_RULE_FEATURES)
    nodes = list(getattr(workflow, "nodes", ()) or ())
    nodes_by_id = {
        getattr(node, "node_id", None): node
        for node in nodes
        if getattr(node, "node_id", None)
    }
    edges = list(getattr(workflow, "edges", ()) or ())
    pending = [
        getattr(edge, "from_node_id", None)
        for edge in edges
        if getattr(edge, "to_node_id", None) == state_machine_node_id
        and getattr(edge, "to_input_key", None) == "features"
    ]
    visited: set[str] = set()

    def add_output_names(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            features.add(value.strip())
        elif isinstance(value, Mapping):
            for item in value.values():
                if isinstance(item, str) and item.strip():
                    features.add(item.strip())
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            for item in value:
                if isinstance(item, str) and item.strip():
                    features.add(item.strip())
                elif isinstance(item, Mapping):
                    for key in ("outputs", "featureOutputs", "outputFeatures"):
                        add_output_names(item.get(key))

    while pending:
        node_id = pending.pop()
        if not node_id or node_id in visited:
            continue
        visited.add(node_id)
        node = nodes_by_id.get(node_id)
        if node is None or not getattr(node, "enabled", True):
            continue
        config = getattr(node, "config", {})
        if not isinstance(config, Mapping):
            continue
        node_type = str(getattr(node, "type", None) or "")
        for key in ("outputs", "featureOutputs", "outputFeatures"):
            add_output_names(config.get(key))
        derived = config.get("derivedFeatures")
        if isinstance(derived, Mapping):
            features.update(str(key).strip() for key in derived if str(key).strip())
        if node_type == "feature.indicator_pack":
            for key in ("features", "customFeatures", "featureSpecs"):
                add_output_names(config.get(key))
            computations = config.get("computations")
            if isinstance(computations, Sequence) and not isinstance(computations, (str, bytes)):
                for computation in computations:
                    if isinstance(computation, Mapping):
                        add_output_names(computation.get("outputs"))
        elif node_type == "feature.state_machine":
            exports = config.get("exports")
            if isinstance(exports, Mapping):
                features.update(str(key).strip() for key in exports if str(key).strip())
        elif node_type == "feature.asof_join":
            add_output_names(config.get("outputFeatures"))
        elif node_type == "feature.market_regime_classifier":
            features.update(
                {
                    "marketRegime", "trendDirection", "directionalityState",
                    "directionalityScore", "volatilityState", "volatilityScore",
                    "marketRegimeConfidence", "previousMarketRegime", "regimeChanged",
                    "regimeBarsHeld", "regimeReasonCodes",
                }
            )
        else:
            features.update(FIXED_SIGNAL_FEATURES_BY_NODE_TYPE.get(node_type, ()))

        # Feature transforms in this contract preserve the complete incoming row.
        for edge in edges:
            if (
                getattr(edge, "to_node_id", None) == node_id
                and getattr(edge, "to_input_key", None) in {"features", "context"}
            ):
                pending.append(getattr(edge, "from_node_id", None))

    return features
