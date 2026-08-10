"""Canonical designer metadata for configurable Strategy Studio nodes.

Runtime semantics remain owned by the node implementations and validators.  This
module exposes complete, executable starting configs plus path-scoped help so
Studio and Agents do not maintain parallel business defaults.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping, Sequence


NODE_CONFIG_TEMPLATE_SCHEMA_VERSION = "feature_config_template.v1"
FEATURE_CONFIG_TEMPLATE_SCHEMA_VERSION = NODE_CONFIG_TEMPLATE_SCHEMA_VERSION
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


_NODE_CONFIG_TEMPLATES: dict[str, tuple[dict[str, Any], ...]] = {
    "control.conditional_router": (
        {
            "templateId": "conditional_router.single_select_owned",
            "name": "Single-select owned routes",
            "nameZh": "单选持仓归属路由",
            "description": "Select one route and pin it while the route owns an open position.",
            "descriptionZh": "每次只选择一个分支，并在该分支持仓期间锁定 owner。",
            "recommended": True,
            "config": {
                "version": "conditional_router.v1",
                "selectionMode": "single_select",
                "defaultRouteKey": "NO_ROUTE",
                "routes": [
                    {
                        "routeKey": "route_a",
                        "enabled": True,
                        "priority": 100,
                        "when": {"path": "$.data.latest.routeA", "operator": "equals", "value": True},
                    },
                    {
                        "routeKey": "route_b",
                        "enabled": True,
                        "priority": 50,
                        "when": {"path": "$.data.latest.routeB", "operator": "equals", "value": True},
                    },
                ],
                "positionRouting": {
                    "ownership": "entry_fill_route",
                    "whileOpen": "pin_owner",
                    "onCandidateRouteChange": "notify_owner",
                },
            },
        },
    ),
    "decision.route_merge": (
        {
            "templateId": "route_merge.v1",
            "name": "Route decision merge",
            "nameZh": "路由决策合并",
            "description": "Merge the one active branch decision.",
            "descriptionZh": "合并唯一激活分支的交易决策。",
            "recommended": True,
            "config": {"version": "route_merge.v1"},
        },
    ),
    "control.position_ownership_gate": (
        {
            "templateId": "position_ownership_gate.v1",
            "name": "Position ownership gate",
            "nameZh": "持仓归属门",
            "description": "Reject non-owner route exits and mismatched entries.",
            "descriptionZh": "拒绝非 owner 分支退出与不匹配的入场。",
            "recommended": True,
            "config": {"version": "position_ownership_gate.v1"},
        },
    ),
    "feature.indicator_pack": (
        {
            "templateId": "indicator_pack.basic",
            "name": "Basic technical indicators",
            "nameZh": "基础技术指标",
            "description": "HMA, RSI, ATR, and ADX with conventional periods.",
            "descriptionZh": "使用常见周期计算 HMA、RSI、ATR 和 ADX。",
            "recommended": True,
            "config": {"version": "indicator_pack.v2", "hmaLen": 30, "rsiLen": 14, "adxLen": 14, "adxSmooth": 14},
        },
        {
            "templateId": "indicator_pack.trend",
            "name": "Declarative trend indicators",
            "nameZh": "趋势指标组合",
            "description": "EMA 20/50 and ATR 14 with explicit reusable outputs.",
            "descriptionZh": "EMA 20/50 与 ATR 14，并显式声明可复用输出。",
            "recommended": False,
            "config": {
                "version": "indicator_pack.v2",
                "features": [
                    {"id": "ema_fast", "type": "ema", "params": {"length": 20}, "outputs": ["ema20"]},
                    {"id": "ema_slow", "type": "ema", "params": {"length": 50}, "outputs": ["ema50"]},
                    {"id": "atr_14", "type": "atr", "params": {"length": 14}, "outputs": ["atr14"]},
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
                "version": "indicator_pack.v2",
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
                "prefixLeading": "",
                "prefixSeparator": ".",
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
    "decision.signal_rule_engine": (
        {
            "templateId": "signal_rule_engine.long_short_candle",
            "name": "Long/short candle direction",
            "nameZh": "多空 K 线方向",
            "description": "A runnable long/short starter using causal close-versus-open rules.",
            "descriptionZh": "使用因果收盘价与开盘价比较的可运行多空起始规则。",
            "recommended": True,
            "config": {
                "version": "signal_rule_engine.dsl.v1",
                "direction": "long_short",
                "combine": "all",
                "entryRules": [
                    {
                        "id": "bullish_candle_long",
                        "side": "long",
                        "left": {"type": "bar", "field": "close"},
                        "operator": "gt",
                        "right": {"type": "bar", "field": "open"},
                    },
                    {
                        "id": "bearish_candle_short",
                        "side": "short",
                        "left": {"type": "bar", "field": "close"},
                        "operator": "lt",
                        "right": {"type": "bar", "field": "open"},
                    },
                ],
                "exitRules": [],
                "unknownPolicy": "no_signal",
            },
        },
        {
            "templateId": "signal_rule_engine.long_only_candle",
            "name": "Long-only bullish candle",
            "nameZh": "仅做多阳线",
            "description": "A minimal long-only starter that can be replaced with strategy-specific rules.",
            "descriptionZh": "可替换为具体策略条件的最小仅做多起始规则。",
            "recommended": False,
            "config": {
                "version": "signal_rule_engine.dsl.v1",
                "direction": "long_only",
                "combine": "all",
                "entryRules": [
                    {
                        "id": "bullish_candle_long",
                        "side": "long",
                        "left": {"type": "bar", "field": "close"},
                        "operator": "gt",
                        "right": {"type": "bar", "field": "open"},
                    }
                ],
                "exitRules": [],
                "unknownPolicy": "no_signal",
            },
        },
    ),
    "risk.trend_guardrails": (
        {
            "templateId": "trend_guardrails.balanced",
            "name": "Balanced trend guardrails",
            "nameZh": "均衡趋势风控",
            "description": "Require higher-timeframe alignment with balanced entry and execution thresholds.",
            "descriptionZh": "要求高周期趋势一致，并使用均衡的入场与执行质量阈值。",
            "recommended": True,
            "config": {
                "requireMtfAlignment": True,
                "blockOnMtfMisalignment": True,
                "blockOnMissingHtf": False,
                "minAdx": 18,
                "maxDistanceToVwapAtr": 1.5,
                "maxSpreadTicks": 2,
                "maxEstimatedSlippageTicks": 2,
                "allowThreshold": 0.7,
                "degradeThreshold": 0.5,
                "degradePositionMultiplier": 0.5,
                "degradeRequireLimitOrder": True,
                "degradeTtlSeconds": 20,
            },
        },
        {
            "templateId": "trend_guardrails.strict",
            "name": "Strict trend guardrails",
            "nameZh": "严格趋势风控",
            "description": "Tighter trend, location, spread, and slippage requirements for selective entries.",
            "descriptionZh": "使用更严格的趋势、位置、点差与滑点要求筛选入场。",
            "recommended": False,
            "config": {
                "requireMtfAlignment": True,
                "blockOnMtfMisalignment": True,
                "blockOnMissingHtf": True,
                "minAdx": 22,
                "maxDistanceToVwapAtr": 1,
                "maxSpreadTicks": 1,
                "maxEstimatedSlippageTicks": 1,
                "allowThreshold": 0.8,
                "degradeThreshold": 0.6,
                "degradePositionMultiplier": 0.35,
                "degradeRequireLimitOrder": True,
                "degradeTtlSeconds": 15,
            },
        },
    ),
    "risk.volatility_range_gate": (
        {
            "templateId": "volatility_range_gate.balanced",
            "name": "Balanced compression gate",
            "nameZh": "均衡压缩过滤",
            "description": "Filter weak range expansion using ATR-relative, candle-body, and efficiency thresholds.",
            "descriptionZh": "使用 ATR 相对振幅、K 线实体与方向效率阈值过滤弱扩张行情。",
            "recommended": True,
            "config": {
                "atrLen": 14,
                "rangeLookback": 12,
                "minRangeAtr": 2,
                "minBodyAtrRatio": 0.25,
                "minDirectionalEfficiency": 0.15,
            },
        },
        {
            "templateId": "volatility_range_gate.strict",
            "name": "Strict compression gate",
            "nameZh": "严格压缩过滤",
            "description": "Require stronger range expansion and directional efficiency before entry.",
            "descriptionZh": "入场前要求更强的振幅扩张与方向效率。",
            "recommended": False,
            "config": {
                "atrLen": 14,
                "rangeLookback": 20,
                "minRangeAtr": 3,
                "minBodyAtrRatio": 0.35,
                "minDirectionalEfficiency": 0.25,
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
        "configCollection": "features",
        "params": {"length": {"type": "integer", "minimum": 1, "default": 14}},
        "defaultOutputs": ["atr14"],
        "defaultConfig": {"id": "atr_14", "type": "atr", "params": {"length": 14}, "outputs": ["atr14"]},
    },
    {
        "name": "bullish_bearish_candle_volume_ratio",
        "title": "Bullish/Bearish Candle Volume Ratio",
        "category": "volume",
        "aliases": ["candle_volume_ratio"],
        "configCollection": "features",
        "params": {
            "lookback": {"type": "integer", "minimum": 1, "default": 10},
            "zeroVolumeFallback": {"type": "number", "default": 0.5},
        },
        "defaultOutputs": ["bullishVolumeRatio"],
        "defaultConfig": {
            "id": "bullish_volume_ratio_10",
            "type": "bullish_bearish_candle_volume_ratio",
            "params": {"lookback": 10, "zeroVolumeFallback": 0.5},
            "outputs": ["bullishVolumeRatio"],
        },
    },
    {
        "name": "ema",
        "title": "Exponential Moving Average",
        "category": "trend",
        "aliases": ["exponential_moving_average"],
        "configCollection": "features",
        "params": {"length": {"type": "integer", "minimum": 1, "default": 20}},
        "defaultOutputs": ["ema20"],
        "defaultConfig": {"id": "ema_20", "type": "ema", "params": {"length": 20}, "outputs": ["ema20"]},
    },
    {
        "name": "session_vwap",
        "title": "Session VWAP",
        "category": "volume",
        "aliases": ["vwap", "session_volume_weighted_average_price"],
        "configCollection": "features",
        "params": {
            "sessionTimezone": {"type": "string", "default": "America/New_York"},
            "resetTime": {"type": "string", "default": "09:30:00"},
        },
        "defaultOutputs": ["vwap"],
        "defaultConfig": {
            "id": "session_vwap",
            "type": "session_vwap",
            "inputs": {"source": "hlc3"},
            "params": {"sessionTimezone": "America/New_York", "resetTime": "09:30:00"},
            "outputs": ["vwap"],
        },
    },
    {
        "name": "weighted_quadratic_regression",
        "title": "Weighted Quadratic Regression",
        "category": "statistics",
        "aliases": ["quadratic_projection"],
        "configCollection": "features",
        "params": {
            "lookback": {"type": "integer", "minimum": 3, "default": 50},
            "forecastHorizon": {"type": "integer", "minimum": 1, "default": 20},
            "weighting": {"type": "string", "enum": ["recent_linear"], "default": "recent_linear"},
            "weightStrength": {"type": "number", "default": 1},
        },
        "defaultOutputs": ["projectedFinal", "projectionSlope", "regressionRSquared"],
        "defaultConfig": {
            "id": "weighted_quadratic_regression_50",
            "type": "weighted_quadratic_regression",
            "params": {
                "lookback": 50,
                "forecastHorizon": 20,
                "weighting": "recent_linear",
                "weightStrength": 1,
            },
            "outputs": ["projectedFinal", "projectionSlope", "regressionRSquared"],
        },
    },
    {
        "name": "decimal_scale",
        "title": "Decimal Scale",
        "category": "statistics",
        "aliases": ["decimal_projection"],
        "configCollection": "features",
        "params": {
            "multiplierDecimal": {"type": "string", "default": "1"},
        },
        "defaultOutputs": ["scaledDecimal"],
        "defaultConfig": {
            "id": "decimal_scale_close",
            "type": "decimal_scale",
            "inputs": {"source": "close"},
            "params": {"multiplierDecimal": "1"},
            "outputs": ["scaledDecimal"],
        },
    },
    {
        "name": "rsi",
        "title": "Relative Strength Index",
        "category": "momentum",
        "aliases": ["relative_strength_index"],
        "configCollection": "features",
        "params": {"length": {"type": "integer", "minimum": 1, "default": 14}},
        "defaultOutputs": ["rsi"],
        "defaultConfig": {
            "id": "rsi_14",
            "type": "rsi",
            "inputs": {"source": "close"},
            "params": {"length": 14},
            "outputs": ["rsi"],
        },
    },
    {
        "name": "cci",
        "title": "Commodity Channel Index",
        "category": "momentum",
        "aliases": ["commodity_channel_index"],
        "configCollection": "features",
        "params": {"length": {"type": "integer", "minimum": 1, "default": 20}},
        "defaultOutputs": ["cci"],
        "defaultConfig": {
            "id": "cci_20",
            "type": "cci",
            "inputs": {"source": "hlc3"},
            "params": {"length": 20},
            "outputs": ["cci"],
        },
    },
    {
        "name": "adx",
        "title": "Average Directional Index",
        "category": "trend",
        "aliases": ["average_directional_index"],
        "configCollection": "features",
        "params": {"length": {"type": "integer", "minimum": 1, "default": 14}},
        "defaultOutputs": ["adx"],
        "defaultConfig": {
            "id": "adx_14",
            "type": "adx",
            "params": {"length": 14},
            "outputs": ["adx"],
        },
    },
    {
        "name": "dmi",
        "title": "Directional Movement Index",
        "category": "trend",
        "aliases": ["directional_movement_index", "directional_indicator"],
        "configCollection": "features",
        "params": {
            "length": {"type": "integer", "minimum": 1, "default": 14},
            "smoothing": {"type": "integer", "minimum": 1, "default": 14},
        },
        "defaultOutputs": ["plusDi", "minusDi", "adx"],
        "defaultConfig": {
            "id": "dmi_14_14",
            "type": "dmi",
            "params": {"length": 14, "smoothing": 14},
            "outputs": ["plusDi", "minusDi", "adx"],
        },
    },
    {
        "name": "sma",
        "title": "Simple Moving Average",
        "category": "trend",
        "aliases": ["simple_moving_average"],
        "configCollection": "features",
        "params": {"length": {"type": "integer", "minimum": 1, "default": 20}},
        "defaultOutputs": ["sma"],
        "defaultConfig": {
            "id": "sma_20",
            "type": "sma",
            "inputs": {"source": "close"},
            "params": {"length": 20},
            "outputs": ["sma"],
        },
    },
    {
        "name": "macd",
        "title": "Moving Average Convergence Divergence",
        "category": "momentum",
        "aliases": ["moving_average_convergence_divergence"],
        "configCollection": "features",
        "params": {
            "fastLength": {"type": "integer", "minimum": 1, "default": 12},
            "slowLength": {"type": "integer", "minimum": 1, "default": 26},
            "signalLength": {"type": "integer", "minimum": 1, "default": 9},
        },
        "defaultOutputs": ["macd", "macdSignal", "macdHistogram"],
        "defaultConfig": {
            "id": "macd_12_26_9",
            "type": "macd",
            "inputs": {"source": "close"},
            "params": {"fastLength": 12, "slowLength": 26, "signalLength": 9},
            "outputs": ["macd", "macdSignal", "macdHistogram"],
        },
    },
    {
        "name": "bollinger_bands",
        "title": "Bollinger Bands",
        "category": "volatility",
        "aliases": ["bbands", "bollinger"],
        "configCollection": "features",
        "params": {
            "length": {"type": "integer", "minimum": 1, "default": 20},
            "stdDevMultiplier": {"type": "number", "exclusiveMinimum": 0, "default": 2.0},
        },
        "defaultOutputs": ["bollingerMiddle", "bollingerUpper", "bollingerLower", "bollingerBandwidth"],
        "defaultConfig": {
            "id": "bollinger_20_2",
            "type": "bollinger_bands",
            "inputs": {"source": "close"},
            "params": {"length": 20, "stdDevMultiplier": 2.0},
            "outputs": ["bollingerMiddle", "bollingerUpper", "bollingerLower", "bollingerBandwidth"],
        },
    },
    {
        "name": "keltner_channels",
        "title": "Keltner Channels",
        "category": "volatility",
        "aliases": ["keltner", "kc"],
        "configCollection": "features",
        "params": {
            "length": {"type": "integer", "minimum": 1, "default": 20},
            "atrLength": {"type": "integer", "minimum": 1, "default": 10},
            "atrMultiplier": {"type": "number", "exclusiveMinimum": 0, "default": 2.0},
        },
        "defaultOutputs": ["keltnerMiddle", "keltnerUpper", "keltnerLower"],
        "defaultConfig": {
            "id": "keltner_20_10_2",
            "type": "keltner_channels",
            "inputs": {"source": "close"},
            "params": {"length": 20, "atrLength": 10, "atrMultiplier": 2.0},
            "outputs": ["keltnerMiddle", "keltnerUpper", "keltnerLower"],
        },
    },
    {
        "name": "relative_volume",
        "title": "Relative Volume",
        "category": "volume",
        "aliases": ["rvol", "relative_volume_ratio"],
        "configCollection": "features",
        "params": {"lookback": {"type": "integer", "minimum": 1, "default": 20}},
        "defaultOutputs": ["relativeVolume", "averageVolume"],
        "defaultConfig": {
            "id": "relative_volume_20",
            "type": "relative_volume",
            "params": {"lookback": 20},
            "outputs": ["relativeVolume", "averageVolume"],
        },
    },
    {
        "name": "wavetrend",
        "title": "WaveTrend Oscillator",
        "category": "momentum",
        "aliases": ["wave_trend"],
        "configCollection": "features",
        "params": {
            "channelLength": {"type": "integer", "minimum": 1, "default": 10},
            "averageLength": {"type": "integer", "minimum": 1, "default": 11},
        },
        "defaultOutputs": ["wavetrend"],
        "defaultConfig": {
            "id": "wavetrend_10_11",
            "type": "wavetrend",
            "inputs": {"source": "hlc3"},
            "params": {"channelLength": 10, "averageLength": 11},
            "outputs": ["wavetrend"],
        },
    },
    {
        "name": "lorentzian_classification",
        "title": "Lorentzian Classification",
        "category": "classification",
        "aliases": ["lorentzian"],
        "configCollection": "features",
        "params": {
            "neighborsCount": {"type": "integer", "minimum": 1, "default": 8},
            "maxBarsBack": {"type": "integer", "minimum": 1, "default": 200},
            "predictionHorizonBars": {"type": "integer", "minimum": 1, "default": 4},
            "chronologicalSpacingBars": {"type": "integer", "minimum": 1, "default": 4},
        },
        "defaultOutputs": ["lorentzianPrediction", "lorentzianSignal"],
        "defaultConfig": {
            "id": "lorentzian_classifier",
            "type": "lorentzian_classification",
            "inputs": {"featureRefs": []},
            "params": {
                "neighborsCount": 8,
                "maxBarsBack": 200,
                "predictionHorizonBars": 4,
                "chronologicalSpacingBars": 4,
            },
            "outputs": ["lorentzian_prediction", "lorentzian_signal"],
        },
    },
    {
        "name": "pivot_high_low",
        "title": "AE-SMF Pivot High/Low Input",
        "category": "liquidity_bundle",
        "aliases": ["pivot_points"],
        "configCollection": "features",
        "params": {"pivLen": {"type": "integer", "minimum": 1, "default": 4}},
        "defaultOutputs": ["pivotHigh", "pivotLow"],
        "defaultConfig": {"id": "pivot_high_low_4", "type": "pivot_high_low", "params": {"pivLen": 4}, "outputs": ["pivotHigh", "pivotLow"]},
    },
    {
        "name": "confirmed_pivot_pools",
        "title": "Confirmed Pivot Pools",
        "category": "structure",
        "aliases": ["pivot_pools"],
        "configCollection": "features",
        "params": {
            "maxPools": {"type": "integer", "minimum": 1, "default": 8},
            "removeTakenPools": {"type": "boolean", "default": False},
        },
        "defaultOutputs": ["confirmedPivotPools"],
        "defaultConfig": {
            "id": "confirmed_pivot_pools",
            "type": "confirmed_pivot_pools",
            "params": {"maxPools": 8, "removeTakenPools": False},
            "outputs": ["confirmedPivotPools"],
        },
    },
    {
        "name": "liquidity_sweep",
        "title": "Liquidity Sweep",
        "category": "structure",
        "aliases": ["sweep"],
        "configCollection": "features",
        "params": {},
        "defaultOutputs": ["liquiditySweep"],
        "defaultConfig": {"id": "liquidity_sweep", "type": "liquidity_sweep", "params": {}, "outputs": ["liquiditySweep"]},
    },
    {
        "name": "online_draw_on_liquidity_feature_set",
        "title": "Online Draw-on-Liquidity Feature Set",
        "category": "structure",
        "aliases": ["draw_on_liquidity"],
        "configCollection": "features",
        "params": {"warmupBars": {"type": "integer", "minimum": 0, "default": 10}},
        "defaultOutputs": ["drawOnLiquidity"],
        "defaultConfig": {"id": "online_draw_on_liquidity", "type": "online_draw_on_liquidity_feature_set", "params": {"warmupBars": 10}, "outputs": ["drawOnLiquidity"]},
    },
    {
        "name": "ucb_threshold_by_trend_strength_regime",
        "title": "UCB Threshold by Trend-Strength Regime",
        "category": "adaptive",
        "aliases": ["ucb_regime_threshold"],
        "configCollection": "features",
        "params": {
            "thrBase": {"type": "number", "default": 0.55},
            "thrStep": {"type": "number", "default": 0.04},
            "thresholdArms": {"type": "integer", "minimum": 1, "default": 5},
        },
        "defaultOutputs": ["ucbThreshold"],
        "defaultConfig": {
            "id": "ucb_threshold_by_trend_strength_regime",
            "type": "ucb_threshold_by_trend_strength_regime",
            "params": {"thrBase": 0.55, "thrStep": 0.04, "thresholdArms": 5},
            "outputs": ["ucbThreshold"],
        },
    },
)


_INDICATOR_INPUT_SCHEMAS: dict[str, dict[str, Any]] = {
    "session_vwap": {
        "source": {"type": "string", "enum": ["hlc3", "close"], "default": "hlc3"},
    },
    "decimal_scale": {
        "source": {
            "type": "string",
            "enum": ["open", "high", "low", "close", "volume"],
            "default": "close",
        },
    },
    "rsi": {"source": {"type": "string", "enum": ["close", "hlc3"], "default": "close"}},
    "cci": {"source": {"type": "string", "enum": ["hlc3"], "default": "hlc3"}},
    "sma": {"source": {"type": "string", "enum": ["close", "hlc3"], "default": "close"}},
    "macd": {"source": {"type": "string", "enum": ["close", "hlc3"], "default": "close"}},
    "bollinger_bands": {
        "source": {"type": "string", "enum": ["close", "hlc3"], "default": "close"},
    },
    "keltner_channels": {
        "source": {"type": "string", "enum": ["close", "hlc3"], "default": "close"},
    },
    "wavetrend": {"source": {"type": "string", "enum": ["hlc3", "close"], "default": "hlc3"}},
    "lorentzian_classification": {
        "featureRefs": {"type": "array", "items": {"type": "string"}, "default": []},
    },
}


_HELP_OVERRIDES: dict[tuple[str, str], dict[str, str]] = {
    ("feature.indicator_pack", ""): {
        "title": "Indicator Pack config",
        "titleZh": "Indicator Pack 配置",
        "description": "Add registered built-in indicators or causal formula-derived features.",
        "descriptionZh": "添加已注册的内建指标，或使用因果公式推导特征。",
    },
    ("feature.indicator_pack", "features"): {
        "title": "Built-in features",
        "titleZh": "内建特征",
        "description": "Every indicator and composite feature uses the canonical type/inputs/params/outputs shape.",
        "descriptionZh": "所有指标和组合特征统一使用 type/inputs/params/outputs 结构。",
    },
    ("feature.indicator_pack", "derivedFeatures"): {
        "title": "Formula-derived features",
        "titleZh": "公式推导特征",
        "description": "Keys are output feature names and values are causal expressions over declared features and OHLCV.",
        "descriptionZh": "Key 是输出特征名，Value 是基于已声明特征与 OHLCV 的因果表达式。",
    },
}


def list_node_config_template_summaries(node_type: str) -> list[dict[str, Any]]:
    return [
        {key: deepcopy(value) for key, value in item.items() if key != "config"}
        | {"schemaVersion": NODE_CONFIG_TEMPLATE_SCHEMA_VERSION}
        for item in _NODE_CONFIG_TEMPLATES.get(node_type, ())
    ]


def get_node_config_template(node_type: str, template_id: str) -> dict[str, Any] | None:
    for item in _NODE_CONFIG_TEMPLATES.get(node_type, ()):
        if item["templateId"] == template_id:
            return deepcopy(item) | {"schemaVersion": NODE_CONFIG_TEMPLATE_SCHEMA_VERSION}
    return None


def get_default_node_config_template(node_type: str) -> dict[str, Any] | None:
    templates = _NODE_CONFIG_TEMPLATES.get(node_type, ())
    selected = next((item for item in templates if item.get("recommended") is True), None)
    return (deepcopy(selected) | {"schemaVersion": NODE_CONFIG_TEMPLATE_SCHEMA_VERSION}) if selected else None


# Backwards-compatible aliases for SDK consumers that adopted the original
# feature-only API before starter templates were expanded to other node types.
list_feature_node_config_template_summaries = list_node_config_template_summaries
get_feature_node_config_template = get_node_config_template
get_default_feature_node_config_template = get_default_node_config_template


def list_indicator_definitions() -> list[dict[str, Any]]:
    definitions = [deepcopy(item) for item in _INDICATOR_DEFINITIONS]
    for item in definitions:
        item["inputs"] = deepcopy(_INDICATOR_INPUT_SCHEMAS.get(str(item.get("name") or ""), {}))
    return definitions


def get_formula_feature_dsl_contract() -> dict[str, Any]:
    return {
        "schemaVersion": FORMULA_FEATURE_DSL_VERSION,
        "rawFields": ["symbol", "timestamp", "time", "timeframe", "open", "high", "low", "close", "volume"],
        "functions": [
            {"name": "min", "signature": "min(value, ...)"},
            {"name": "max", "signature": "max(value, ...)"},
            {"name": "abs", "signature": "abs(value)"},
            {"name": "clamp", "signature": "clamp(value, minimum, maximum)"},
            {
                "name": "highest",
                "signature": "highest(feature_name, positive_integer_literal)",
                "arguments": (
                    "The first argument must be an unindexed feature name such as high or bar.high; "
                    "the second must be a positive integer literal. To exclude the current bar, offset "
                    "the completed function result: highest(high, 5)[-1]. Never write highest(high[-1], 5)."
                ),
            },
            {
                "name": "lowest",
                "signature": "lowest(feature_name, positive_integer_literal)",
                "arguments": (
                    "The first argument must be an unindexed feature name such as low or bar.low; "
                    "the second must be a positive integer literal. To exclude the current bar, offset "
                    "the completed function result: lowest(low, 5)[-1]. Never write lowest(low[-1], 5)."
                ),
            },
        ],
        "historySyntax": "feature[-N]",
        "causality": "Only current and prior values are allowed; positive/future offsets are not supported.",
        "examples": [
            {"name": "typicalPrice", "expression": "(high + low + close) / 3"},
            {"name": "candleRange", "expression": "high - low"},
            {"name": "breakout", "expression": "close >= highest(high, 20)"},
            {"name": "priorSwingHigh", "expression": "highest(high, 5)[-1]"},
            {"name": "priorSwingLow", "expression": "lowest(low, 5)[-1]"},
        ],
    }


def validate_node_config_template(node_type: str, config: Mapping[str, Any]) -> None:
    """Validate template config against the executable runtime contract."""

    if not isinstance(config, Mapping) or not config:
        raise ValueError(f"{node_type} template config must be a non-empty object.")
    if node_type == "feature.indicator_pack":
        from .signal_feature_contract import (
            INDICATOR_PACK_CONFIG_VERSION,
            SUPPORTED_CONFIGURED_FEATURE_TYPES,
        )
        from .workflow_engine import _compile_derived_features

        _compile_derived_features(config)
        if config.get("version") != INDICATOR_PACK_CONFIG_VERSION:
            raise ValueError(f"feature.indicator_pack config.version must be {INDICATOR_PACK_CONFIG_VERSION!r}.")
        if "indicators" in config:
            raise ValueError("feature.indicator_pack config.indicators is retired; use config.features.")
        for index, item in enumerate(config.get("features", ())):
            if not isinstance(item, Mapping):
                raise ValueError(f"features[{index}] must be an object.")
            feature_type = str(item.get("type") or "").strip().lower()
            if feature_type not in SUPPORTED_CONFIGURED_FEATURE_TYPES:
                raise ValueError(f"Unsupported features[{index}].type `{feature_type}`.")
            outputs = item.get("outputs")
            if not isinstance(outputs, Sequence) or isinstance(outputs, (str, bytes)) or not outputs:
                raise ValueError(f"features[{index}].outputs must not be empty.")
        return
    if node_type == "feature.market_regime_classifier":
        from ati_shared_sdk.common.strategy_semantics import compile_market_regime_config

        compile_market_regime_config(config)
        return
    if node_type == "feature.state_machine":
        from ati_shared_sdk.common.strategy_semantics import compile_state_machine_config

        compile_state_machine_config(config)
        return
    if node_type == "feature.asof_join":
        expected = {
            "version": "feature_asof_join.v1",
            "leftTime": "end",
            "rightTime": "end",
            "direction": "backward",
            "requireClosed": True,
        }
        for key, value in expected.items():
            if config.get(key) != value:
                raise ValueError(f"feature.asof_join config.{key} must be {value!r}.")
        partition_by = config.get("partitionBy")
        if not isinstance(partition_by, Sequence) or isinstance(partition_by, (str, bytes)) or not partition_by:
            raise ValueError("feature.asof_join config.partitionBy must not be empty.")
        return
    if node_type == "decision.signal_rule_engine":
        from ati_shared_sdk.common.strategy_semantics import compile_signal_rule_engine_config

        compile_signal_rule_engine_config(config, available_features=set())
        return
    if node_type == "risk.trend_guardrails":
        if not isinstance(config.get("requireMtfAlignment"), bool):
            raise ValueError("risk.trend_guardrails config.requireMtfAlignment must be boolean.")
        if float(config.get("allowThreshold", 0)) <= float(config.get("degradeThreshold", 0)):
            raise ValueError("risk.trend_guardrails allowThreshold must exceed degradeThreshold.")
        return
    if node_type == "risk.volatility_range_gate":
        if int(config.get("atrLen", 0)) < 1 or int(config.get("rangeLookback", 0)) < 2:
            raise ValueError("risk.volatility_range_gate lookbacks are invalid.")
        return
    if node_type == "control.conditional_router":
        if config.get("version") != "conditional_router.v1" or config.get("selectionMode") != "single_select":
            raise ValueError("control.conditional_router template version or selectionMode is invalid.")
        routes = config.get("routes")
        if not isinstance(routes, Sequence) or isinstance(routes, (str, bytes)) or not routes:
            raise ValueError("control.conditional_router template routes must not be empty.")
        return
    if node_type == "decision.route_merge":
        if config.get("version") != "route_merge.v1":
            raise ValueError("decision.route_merge template version is invalid.")
        return
    if node_type == "control.position_ownership_gate":
        if config.get("version") != "position_ownership_gate.v1":
            raise ValueError("control.position_ownership_gate template version is invalid.")
        return
    raise ValueError(f"Unsupported configurable node type `{node_type}`.")


def validate_all_node_config_templates() -> None:
    for node_type, templates in _NODE_CONFIG_TEMPLATES.items():
        if not templates:
            raise ValueError(f"{node_type} has no config templates.")
        recommended = [item for item in templates if item.get("recommended") is True]
        if len(recommended) != 1:
            raise ValueError(f"{node_type} must have exactly one recommended config template.")
        for item in templates:
            validate_node_config_template(node_type, item["config"])


validate_feature_node_config_template = validate_node_config_template
validate_all_feature_config_templates = validate_all_node_config_templates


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
    "NODE_CONFIG_TEMPLATE_SCHEMA_VERSION",
    "build_node_config_help",
    "get_default_feature_node_config_template",
    "get_default_node_config_template",
    "get_feature_node_config_template",
    "get_node_config_template",
    "get_formula_feature_dsl_contract",
    "list_feature_node_config_template_summaries",
    "list_node_config_template_summaries",
    "list_indicator_definitions",
    "validate_all_feature_config_templates",
    "validate_all_node_config_templates",
    "validate_feature_node_config_template",
    "validate_node_config_template",
]
