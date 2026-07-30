"""Canonical designer metadata for feature-node configuration.

Runtime semantics remain owned by the node implementations and validators.  This
module exposes complete, executable starting configs plus path-scoped help so
Studio and Agents do not maintain parallel business defaults.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping, Sequence


FEATURE_CONFIG_TEMPLATE_SCHEMA_VERSION = "feature_config_template.v1"
NODE_CONFIG_HELP_SCHEMA_VERSION = "node_config_help.v1"
FORMULA_FEATURE_DSL_VERSION = "formula_feature_expression.v1"


def _market_regime_config(
    *,
    efficiency: int,
    adx: int,
    regression: int,
    realized_volatility: int,
    bandwidth: int,
    percentile: int,
    confirm_bars: int,
    minimum_hold_bars: int,
) -> dict[str, Any]:
    return {
        "version": "market_regime.two_axis.v1",
        "sourceWeights": {"primary": 1},
        "directionality": {
            "efficiencyLookback": efficiency,
            "adxLength": adx,
            "adxSmoothing": adx,
            "regressionLookback": regression,
        },
        "volatility": {
            "atrLength": 14,
            "realizedVolatilityLookback": realized_volatility,
            "bandwidthLookback": bandwidth,
            "percentileLookback": percentile,
        },
        "thresholds": {
            "trendEnter": 0.65,
            "trendExit": 0.5,
            "highVolEnter": 0.7,
            "highVolExit": 0.55,
        },
        "transition": {
            "confirmBars": confirm_bars,
            "minimumHoldBars": minimum_hold_bars,
            "uncertainPolicy": "retain_previous",
        },
    }


_FEATURE_NODE_CONFIG_TEMPLATES: dict[str, tuple[dict[str, Any], ...]] = {
    "feature.indicator_pack": (
        {
            "templateId": "indicator_pack.basic",
            "name": "Basic technical indicators",
            "nameZh": "基础技术指标",
            "description": "HMA, RSI, ATR, and ADX with conventional periods.",
            "descriptionZh": "使用常见周期计算 HMA、RSI、ATR 和 ADX。",
            "recommended": True,
            "config": {"hmaLen": 30, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
        },
        {
            "templateId": "indicator_pack.trend",
            "name": "Declarative trend indicators",
            "nameZh": "趋势指标组合",
            "description": "EMA 20/50 and ATR 14 with explicit reusable outputs.",
            "descriptionZh": "EMA 20/50 与 ATR 14，并显式声明可复用输出。",
            "recommended": False,
            "config": {
                "indicators": [
                    {"id": "ema_fast", "name": "ema", "period": 20, "outputs": ["ema20"]},
                    {"id": "ema_slow", "name": "ema", "period": 50, "outputs": ["ema50"]},
                    {"id": "atr_14", "name": "atr", "period": 14, "outputs": ["atr14"]},
                ]
            },
        },
        {
            "templateId": "indicator_pack.formula_starter",
            "name": "Formula feature starter",
            "nameZh": "公式特征示例",
            "description": "Causal OHLC formulas that can be inspected and extended.",
            "descriptionZh": "可检查、可扩展的因果 OHLC 公式示例。",
            "recommended": False,
            "config": {
                "derivedFeatures": {
                    "typicalPrice": "(high + low + close) / 3",
                    "candleRange": "high - low",
                    "candleBody": "abs(close - open)",
                }
            },
        },
    ),
    "feature.market_regime_classifier": (
        {
            "templateId": "market_regime.balanced",
            "name": "Balanced regime",
            "nameZh": "均衡市场状态",
            "description": "Balanced defaults for general research.",
            "descriptionZh": "适合一般研究的均衡默认参数。",
            "recommended": True,
            "config": _market_regime_config(
                efficiency=20,
                adx=14,
                regression=30,
                realized_volatility=20,
                bandwidth=20,
                percentile=200,
                confirm_bars=3,
                minimum_hold_bars=5,
            ),
        },
        {
            "templateId": "market_regime.fast_intraday",
            "name": "Fast intraday regime",
            "nameZh": "快速日内状态",
            "description": "Shorter causal windows and faster transition confirmation.",
            "descriptionZh": "使用较短因果窗口并更快确认状态切换。",
            "recommended": False,
            "config": _market_regime_config(
                efficiency=10,
                adx=10,
                regression=16,
                realized_volatility=12,
                bandwidth=12,
                percentile=100,
                confirm_bars=2,
                minimum_hold_bars=3,
            ),
        },
        {
            "templateId": "market_regime.slow_swing",
            "name": "Slow swing regime",
            "nameZh": "慢速波段状态",
            "description": "Longer windows and slower transitions for swing research.",
            "descriptionZh": "使用较长窗口与更慢的状态切换，适合波段研究。",
            "recommended": False,
            "config": _market_regime_config(
                efficiency=40,
                adx=20,
                regression=60,
                realized_volatility=40,
                bandwidth=40,
                percentile=300,
                confirm_bars=5,
                minimum_hold_bars=10,
            ),
        },
    ),
    "feature.asof_join": (
        {
            "templateId": "asof_join.closed_higher_timeframe",
            "name": "Closed higher-timeframe context",
            "nameZh": "已收盘高周期上下文",
            "description": "Strict backward ASOF join using closed context bars.",
            "descriptionZh": "严格向后合并已收盘的高周期上下文。",
            "recommended": True,
            "config": {
                "version": "feature_asof_join.v1",
                "leftTime": "end",
                "rightTime": "end",
                "direction": "backward",
                "allowExactMatches": True,
                "requireClosed": True,
                "partitionBy": ["symbol"],
                "prefixByTimeframe": True,
                "missingMatchPolicy": "null",
                "outputFeatures": [],
            },
        },
    ),
    "feature.state_machine": (
        {
            "templateId": "state_machine.minimal_bar_close",
            "name": "Minimal bar-close state machine",
            "nameZh": "最小收盘状态机",
            "description": "A valid FLAT/LONG example with one causal transition.",
            "descriptionZh": "包含一个因果转换的合法 FLAT/LONG 示例。",
            "recommended": True,
            "config": {
                "version": "feature_state_machine.v1",
                "partitionBy": ["symbol"],
                "orderBy": "timestamp",
                "evaluation": {
                    "trigger": "bar_close",
                    "transitionPolicy": "first_match",
                    "assignments": "simultaneous",
                    "nullConditionPolicy": "false",
                },
                "machines": [
                    {
                        "id": "position",
                        "initialState": "FLAT",
                        "variables": {"entry_price": {"type": "number", "initial": None}},
                        "transitions": [
                            {
                                "id": "enter",
                                "from": "FLAT",
                                "to": "LONG",
                                "when": "close > open",
                                "set": {"entry_price": "close"},
                            }
                        ],
                    }
                ],
                "exports": {"is_long": "machine.position.state == 'LONG'"},
            },
        },
    ),
}


_INDICATOR_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "name": "atr",
        "title": "Average True Range",
        "category": "volatility",
        "aliases": ["average_true_range"],
        "params": {"period": {"type": "integer", "minimum": 1, "default": 14}},
        "defaultOutputs": ["atr14"],
    },
    {
        "name": "bullish_bearish_candle_volume_ratio",
        "title": "Bullish/Bearish Candle Volume Ratio",
        "category": "volume",
        "aliases": ["candle_volume_ratio"],
        "params": {
            "lookback": {"type": "integer", "minimum": 1, "default": 10},
            "zeroVolumeFallback": {"type": "number", "default": 0.5},
        },
        "defaultOutputs": ["bullishVolumeRatio"],
    },
    {
        "name": "ema",
        "title": "Exponential Moving Average",
        "category": "trend",
        "aliases": ["exponential_moving_average"],
        "params": {"period": {"type": "integer", "minimum": 1, "default": 20}},
        "defaultOutputs": ["ema20"],
    },
    {
        "name": "session_vwap",
        "title": "Session VWAP",
        "category": "volume",
        "aliases": ["vwap", "session_volume_weighted_average_price"],
        "params": {
            "priceSource": {"type": "string", "enum": ["hlc3", "close"], "default": "hlc3"},
            "sessionTimezone": {"type": "string", "default": "America/New_York"},
            "resetTime": {"type": "string", "default": "09:30:00"},
        },
        "defaultOutputs": ["vwap"],
    },
    {
        "name": "weighted_quadratic_regression",
        "title": "Weighted Quadratic Regression",
        "category": "statistics",
        "aliases": ["quadratic_projection"],
        "params": {
            "lookback": {"type": "integer", "minimum": 3, "default": 50},
            "forecastHorizon": {"type": "integer", "minimum": 1, "default": 20},
            "weighting": {"type": "string", "enum": ["recent_linear"], "default": "recent_linear"},
            "weightStrength": {"type": "number", "default": 1},
        },
        "defaultOutputs": ["projectedFinal", "projectionSlope", "regressionRSquared"],
    },
    {
        "name": "rsi",
        "title": "Relative Strength Index",
        "category": "momentum",
        "aliases": ["relative_strength_index"],
        "configCollection": "features",
        "params": {"period": {"type": "integer", "minimum": 1, "default": 14}},
        "defaultOutputs": ["rsi"],
    },
    {
        "name": "cci",
        "title": "Commodity Channel Index",
        "category": "momentum",
        "aliases": ["commodity_channel_index"],
        "configCollection": "features",
        "params": {"period": {"type": "integer", "minimum": 1, "default": 20}},
        "defaultOutputs": ["cci"],
    },
    {
        "name": "adx",
        "title": "Average Directional Index",
        "category": "trend",
        "aliases": ["average_directional_index"],
        "configCollection": "features",
        "params": {"period": {"type": "integer", "minimum": 1, "default": 14}},
        "defaultOutputs": ["adx"],
    },
    {
        "name": "wavetrend",
        "title": "WaveTrend Oscillator",
        "category": "momentum",
        "aliases": ["wave_trend"],
        "configCollection": "features",
        "params": {},
        "defaultOutputs": ["wavetrend"],
    },
    {
        "name": "lorentzian_classification",
        "title": "Lorentzian Classification",
        "category": "classification",
        "aliases": ["lorentzian"],
        "configCollection": "features",
        "params": {},
        "defaultOutputs": ["lorentzianPrediction", "lorentzianSignal"],
    },
    {
        "name": "confirmed_pivot_pools",
        "title": "Confirmed Pivot Pools",
        "category": "structure",
        "aliases": ["pivot_pools"],
        "configCollection": "features",
        "params": {},
        "defaultOutputs": ["confirmedPivotPools"],
    },
    {
        "name": "liquidity_sweep",
        "title": "Liquidity Sweep",
        "category": "structure",
        "aliases": ["sweep"],
        "configCollection": "features",
        "params": {},
        "defaultOutputs": ["liquiditySweep"],
    },
    {
        "name": "online_draw_on_liquidity_feature_set",
        "title": "Online Draw-on-Liquidity Feature Set",
        "category": "structure",
        "aliases": ["draw_on_liquidity"],
        "configCollection": "features",
        "params": {},
        "defaultOutputs": ["drawOnLiquidity"],
    },
    {
        "name": "ucb_threshold_by_trend_strength_regime",
        "title": "UCB Threshold by Trend-Strength Regime",
        "category": "adaptive",
        "aliases": ["ucb_regime_threshold"],
        "configCollection": "features",
        "params": {},
        "defaultOutputs": ["ucbThreshold"],
    },
)


_HELP_OVERRIDES: dict[tuple[str, str], dict[str, str]] = {
    ("feature.indicator_pack", ""): {
        "title": "Indicator Pack config",
        "titleZh": "Indicator Pack 配置",
        "description": "Add registered built-in indicators or causal formula-derived features.",
        "descriptionZh": "添加已注册的内建指标，或使用因果公式推导特征。",
    },
    ("feature.indicator_pack", "indicators"): {
        "title": "Built-in indicators",
        "titleZh": "内建指标",
        "description": "Each item selects a deterministic registered implementation and declares its outputs.",
        "descriptionZh": "每一项选择一个确定性的注册实现，并显式声明输出。",
    },
    ("feature.indicator_pack", "derivedFeatures"): {
        "title": "Formula-derived features",
        "titleZh": "公式推导特征",
        "description": "Keys are output feature names and values are causal expressions over declared features and OHLCV.",
        "descriptionZh": "Key 是输出特征名，Value 是基于已声明特征与 OHLCV 的因果表达式。",
    },
}


def list_feature_node_config_template_summaries(node_type: str) -> list[dict[str, Any]]:
    return [
        {key: deepcopy(value) for key, value in item.items() if key != "config"}
        | {"schemaVersion": FEATURE_CONFIG_TEMPLATE_SCHEMA_VERSION}
        for item in _FEATURE_NODE_CONFIG_TEMPLATES.get(node_type, ())
    ]


def get_feature_node_config_template(node_type: str, template_id: str) -> dict[str, Any] | None:
    for item in _FEATURE_NODE_CONFIG_TEMPLATES.get(node_type, ()):
        if item["templateId"] == template_id:
            return deepcopy(item) | {"schemaVersion": FEATURE_CONFIG_TEMPLATE_SCHEMA_VERSION}
    return None


def get_default_feature_node_config_template(node_type: str) -> dict[str, Any] | None:
    templates = _FEATURE_NODE_CONFIG_TEMPLATES.get(node_type, ())
    selected = next((item for item in templates if item.get("recommended") is True), None)
    return (deepcopy(selected) | {"schemaVersion": FEATURE_CONFIG_TEMPLATE_SCHEMA_VERSION}) if selected else None


def list_indicator_definitions() -> list[dict[str, Any]]:
    return [deepcopy(item) for item in _INDICATOR_DEFINITIONS]


def get_formula_feature_dsl_contract() -> dict[str, Any]:
    return {
        "schemaVersion": FORMULA_FEATURE_DSL_VERSION,
        "rawFields": ["symbol", "timestamp", "time", "timeframe", "open", "high", "low", "close", "volume"],
        "functions": [
            {"name": "min", "signature": "min(value, ...)"},
            {"name": "max", "signature": "max(value, ...)"},
            {"name": "abs", "signature": "abs(value)"},
            {"name": "clamp", "signature": "clamp(value, minimum, maximum)"},
            {"name": "highest", "signature": "highest(feature, lookback)"},
            {"name": "lowest", "signature": "lowest(feature, lookback)"},
        ],
        "historySyntax": "feature[-N]",
        "causality": "Only current and prior values are allowed; positive/future offsets are not supported.",
        "examples": [
            {"name": "typicalPrice", "expression": "(high + low + close) / 3"},
            {"name": "candleRange", "expression": "high - low"},
            {"name": "breakout", "expression": "close >= highest(high, 20)"},
        ],
    }


def _schema_for_path(schema: Mapping[str, Any], path: Sequence[str | int]) -> Mapping[str, Any]:
    current: Mapping[str, Any] = schema
    for segment in path:
        if isinstance(segment, int) or str(segment).isdigit():
            item = current.get("items")
            current = item if isinstance(item, Mapping) else {}
        else:
            properties = current.get("properties")
            child = properties.get(str(segment)) if isinstance(properties, Mapping) else None
            current = child if isinstance(child, Mapping) else {}
    return current


def build_node_config_help(
    node_type: str,
    config_schema: Mapping[str, Any],
    path: Sequence[str | int],
) -> dict[str, Any]:
    schema = _schema_for_path(config_schema, path)
    required = {
        str(item)
        for item in schema.get("required", ())
        if isinstance(item, str)
    }
    children: list[dict[str, Any]] = []
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        for key, raw_child in properties.items():
            if not isinstance(key, str) or not isinstance(raw_child, Mapping):
                continue
            child_type = raw_child.get("type") or ("object" if raw_child.get("properties") else "any")
            children.append(
                {
                    "key": key,
                    "type": deepcopy(child_type),
                    "required": key in required,
                    "description": str(raw_child.get("description") or ""),
                    "default": deepcopy(raw_child.get("default")),
                    "enum": deepcopy(raw_child.get("enum")) if isinstance(raw_child.get("enum"), list) else None,
                    "hasChildren": bool(raw_child.get("properties") or raw_child.get("items") or raw_child.get("additionalProperties")),
                }
            )
    item_schema = schema.get("items")
    if isinstance(item_schema, Mapping) and not children:
        item_type = item_schema.get("type") or ("object" if item_schema.get("properties") else "any")
        children.append(
            {
                "key": "<item>",
                "type": deepcopy(item_type),
                "required": True,
                "description": str(item_schema.get("description") or "Array item."),
                "default": deepcopy(item_schema.get("default")),
                "enum": deepcopy(item_schema.get("enum")) if isinstance(item_schema.get("enum"), list) else None,
                "hasChildren": bool(item_schema.get("properties") or item_schema.get("items") or item_schema.get("additionalProperties")),
            }
        )
    additional = schema.get("additionalProperties")
    if isinstance(additional, Mapping):
        children.append(
            {
                "key": "<customKey>",
                "type": deepcopy(additional.get("type") or "any"),
                "required": False,
                "description": str(additional.get("description") or "User-defined key."),
                "default": deepcopy(additional.get("default")),
                "enum": deepcopy(additional.get("enum")) if isinstance(additional.get("enum"), list) else None,
                "hasChildren": bool(additional.get("properties") or additional.get("items")),
            }
        )
    dot_path = ".".join(str(segment) for segment in path if not str(segment).isdigit())
    override = _HELP_OVERRIDES.get((node_type, dot_path), {})
    return {
        "schemaVersion": NODE_CONFIG_HELP_SCHEMA_VERSION,
        "nodeType": node_type,
        "path": list(path),
        "kind": schema.get("type") or ("object" if schema.get("properties") else "any"),
        "title": override.get("title") or (dot_path or "config"),
        "titleZh": override.get("titleZh"),
        "description": override.get("description") or str(schema.get("description") or ""),
        "descriptionZh": override.get("descriptionZh"),
        "children": [{key: value for key, value in child.items() if value is not None} for child in children],
        "formulaGuideAvailable": node_type == "feature.indicator_pack" and dot_path == "derivedFeatures",
    }


__all__ = [
    "FEATURE_CONFIG_TEMPLATE_SCHEMA_VERSION",
    "FORMULA_FEATURE_DSL_VERSION",
    "NODE_CONFIG_HELP_SCHEMA_VERSION",
    "build_node_config_help",
    "get_default_feature_node_config_template",
    "get_feature_node_config_template",
    "get_formula_feature_dsl_contract",
    "list_feature_node_config_template_summaries",
    "list_indicator_definitions",
]
