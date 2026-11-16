"""Canonical designer metadata for configurable Strategy Studio nodes.

Runtime semantics remain owned by the node implementations and validators.  This
module exposes complete, executable starting configs plus path-scoped help so
Studio and Agents do not maintain parallel business defaults.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from typing import Any, Mapping, Sequence
from ..strategy_semantics.registered_state_programs import registered_program_contract, VERSION as REGISTERED_STATE_VERSION

from .formula_feature_engine import (
    FORMULA_COMPUTATION_LANGUAGE_VERSION,
    FORMULA_FEATURE_DSL_VERSION,
    compile_formula_features,
    get_formula_feature_dsl_contract as _get_formula_feature_dsl_contract,
)


NODE_CONFIG_TEMPLATE_SCHEMA_VERSION = "feature_config_template.v1"
FEATURE_CONFIG_TEMPLATE_SCHEMA_VERSION = NODE_CONFIG_TEMPLATE_SCHEMA_VERSION
NODE_CONFIG_HELP_SCHEMA_VERSION = "node_config_help.v1"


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
    "feature.row_merge": (
        {
            "templateId": "row_merge.same_clock",
            "name": "Strict same-clock merge",
            "nameZh": "严格同钟特征合并",
            "description": "Start a fail-closed two-input row merge; replace aliases and projections to match connected feature sets.",
            "descriptionZh": "创建失败即关闭的双输入逐行合并；请按实际连接修改别名和字段投影。",
            "recommended": True,
            "config": {
                "version": "row_merge.v1",
                "primaryInputAlias": "primary",
                "joinKeys": ["symbol", "timestamp"],
                "inputs": [
                    {"inputAlias": "primary", "select": [{"field": "close", "as": "primaryClose"}]},
                    {"inputAlias": "secondary", "select": [{"field": "close", "as": "secondaryClose"}]},
                ],
                "collisionPolicy": "error",
                "missingRowPolicy": "error",
            },
        },
    ),
    "feature.computation_transform": (
        {
            "templateId": "computation_transform.formula",
            "name": "Post-merge formula transform",
            "nameZh": "合并后公式计算",
            "description": "Apply the shared formula engine to an upstream feature field while preserving all source rows.",
            "descriptionZh": "对上游特征字段使用共享公式引擎，并保留全部源行。",
            "recommended": True,
            "config": {
                "version": "computation_transform.v1",
                "computations": [
                    {
                        "id": "transformed_value",
                        "kind": "formula",
                        "implementation": {"name": "feature_formula", "version": "2.0.0"},
                        "inputs": {"value": {"type": "series", "ref": "source.close"}},
                        "parameters": {"expression": "input.value", "language": "feature_formula.v2"},
                        "condition": {"type": "always"},
                        "outputs": {"value": "transformedValue"},
                    }
                ],
            },
        },
    ),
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
            "description": "EMA, RSI, ATR, and DMI with explicit versioned implementations.",
            "descriptionZh": "使用显式版本实现计算 EMA、RSI、ATR 与 DMI。",
            "recommended": True,
            "config": {
                "version": "indicator_pack.v3",
                "computations": [
                    {"id": "ema_30", "kind": "indicator", "implementation": {"name": "ema", "version": "1.0.0"}, "inputs": {"source": {"type": "series", "ref": "bar.close"}}, "parameters": {"length": 30}, "condition": {"type": "always"}, "outputs": {"value": "ema30"}},
                    {"id": "rsi_14", "kind": "indicator", "implementation": {"name": "rsi", "version": "1.0.0"}, "inputs": {"source": {"type": "series", "ref": "bar.close"}}, "parameters": {"length": 14}, "condition": {"type": "always"}, "outputs": {"value": "rsi"}},
                    {"id": "atr_14", "kind": "indicator", "implementation": {"name": "atr", "version": "1.0.0"}, "inputs": {"high": {"type": "series", "ref": "bar.high"}, "low": {"type": "series", "ref": "bar.low"}, "close": {"type": "series", "ref": "bar.close"}, "timestamp": {"type": "series", "ref": "bar.timestamp"}}, "parameters": {"length": 14}, "condition": {"type": "always"}, "outputs": {"value": "atr14"}},
                    {"id": "dmi_14", "kind": "indicator", "implementation": {"name": "dmi", "version": "1.0.0"}, "inputs": {"high": {"type": "series", "ref": "bar.high"}, "low": {"type": "series", "ref": "bar.low"}, "close": {"type": "series", "ref": "bar.close"}}, "parameters": {"length": 14, "smoothing": 14}, "condition": {"type": "always"}, "outputs": {"plusDi": "plusDi", "minusDi": "minusDi", "adx": "adx"}},
                ],
            },
        },
        {
            "templateId": "indicator_pack.trend",
            "name": "Declarative trend indicators",
            "nameZh": "趋势指标组合",
            "description": "EMA 20/50 and ATR 14 with explicit reusable outputs.",
            "descriptionZh": "EMA 20/50 与 ATR 14，并显式声明可复用输出。",
            "recommended": False,
            "config": {
                "version": "indicator_pack.v3",
                "computations": [
                    {"id": "ema_fast", "kind": "indicator", "implementation": {"name": "ema", "version": "1.0.0"}, "inputs": {"source": {"type": "series", "ref": "bar.close"}}, "parameters": {"length": 20}, "condition": {"type": "always"}, "outputs": {"value": "ema20"}},
                    {"id": "ema_slow", "kind": "indicator", "implementation": {"name": "ema", "version": "1.0.0"}, "inputs": {"source": {"type": "series", "ref": "bar.close"}}, "parameters": {"length": 50}, "condition": {"type": "always"}, "outputs": {"value": "ema50"}},
                    {"id": "atr_14", "kind": "indicator", "implementation": {"name": "atr", "version": "1.0.0"}, "inputs": {"high": {"type": "series", "ref": "bar.high"}, "low": {"type": "series", "ref": "bar.low"}, "close": {"type": "series", "ref": "bar.close"}, "timestamp": {"type": "series", "ref": "bar.timestamp"}}, "parameters": {"length": 14}, "condition": {"type": "always"}, "outputs": {"value": "atr14"}},
                ],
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
                "version": "indicator_pack.v3",
                "computations": [
                    {"id": "typical_price", "kind": "formula", "implementation": {"name": "feature_formula", "version": "2.0.0"}, "inputs": {"high": {"type": "series", "ref": "bar.high"}, "low": {"type": "series", "ref": "bar.low"}, "close": {"type": "series", "ref": "bar.close"}}, "parameters": {"expression": "(input.high + input.low + input.close) / 3", "language": "feature_formula.v2"}, "condition": {"type": "always"}, "outputs": {"value": "typicalPrice"}},
                    {"id": "candle_range", "kind": "formula", "implementation": {"name": "feature_formula", "version": "2.0.0"}, "inputs": {"high": {"type": "series", "ref": "bar.high"}, "low": {"type": "series", "ref": "bar.low"}}, "parameters": {"expression": "input.high - input.low", "language": "feature_formula.v2"}, "condition": {"type": "always"}, "outputs": {"value": "candleRange"}},
                ],
            },
        },
    ),
    "feature.volume_profile": (
        {
            "templateId": "volume_profile.rolling_session",
            "name": "Rolling Volume Profile",
            "nameZh": "滚动成交量分布",
            "description": "Causal 78-bar profile using explicit tick bins and previous closed anchor bars.",
            "descriptionZh": "使用明确 tick 分桶与先前已收盘锚定 K 线计算 78 根滚动成交量分布。",
            "recommended": True,
            "config": {
                "version": "volume_profile.v1",
                "distributionInputMode": "anchor_bars",
                "priceBinning": {"mode": "ticks", "tickSizeDecimal": "0.25", "ticksPerBin": 4, "alignment": "instrument_tick_grid", "levelPriceConvention": "bin_center", "offGridPricePolicy": "error"},
                "window": {"type": "rolling_bars", "bars": 78, "minimumPeriods": 78, "includeCurrentAnchorBar": False},
                "allocation": {"mode": "uniform_range", "coveragePolicy": "require_complete", "minimumCoverageRatio": 1.0, "volumeReconciliationTolerancePct": 0.01},
                "valueArea": {"enabled": True, "percentage": 0.7, "method": "contiguous_from_poc", "pocTieBreak": "closest_to_weighted_mean_then_lower", "expansionTieBreak": "include_both"},
                "outputs": ["poc", "vah", "val", "profileHigh", "profileLow", "totalVolume", "pocVolume", "pocVolumeShare", "valueAreaVolume", "valueAreaWidth", "weightedMeanPrice", "weightedStdPrice", "upperVolumeShare", "lowerVolumeShare", "insideValueArea", "distanceToPoc", "distanceToVah", "distanceToVal"],
                "artifactPolicy": {"mode": "latest"},
            },
        },
        {
            "templateId": "volume_profile.lower_timeframe_rolling",
            "name": "Lower-timeframe Volume Profile",
            "nameZh": "低周期成交量分布",
            "description": "Causal 78-bar profile built from a complete, volume-reconciled lower-timeframe input.",
            "descriptionZh": "使用覆盖完整且成交量对账通过的低周期输入，计算 78 根因果成交量分布。",
            "recommended": False,
            "config": {
                "version": "volume_profile.v1",
                "distributionInputMode": "distribution_bars",
                "priceBinning": {"mode": "ticks", "tickSizeDecimal": "0.25", "ticksPerBin": 4, "alignment": "instrument_tick_grid", "levelPriceConvention": "bin_center", "offGridPricePolicy": "error"},
                "window": {"type": "rolling_bars", "bars": 78, "minimumPeriods": 78, "includeCurrentAnchorBar": False},
                "allocation": {"mode": "uniform_range", "coveragePolicy": "require_complete", "minimumCoverageRatio": 1.0, "volumeReconciliationTolerancePct": 0.01},
                "valueArea": {"enabled": True, "percentage": 0.7, "method": "contiguous_from_poc", "pocTieBreak": "closest_to_weighted_mean_then_lower", "expansionTieBreak": "include_both"},
                "outputs": ["poc", "vah", "val", "profileHigh", "profileLow", "totalVolume", "pocVolume", "pocVolumeShare", "valueAreaVolume", "valueAreaWidth", "weightedMeanPrice", "weightedStdPrice", "upperVolumeShare", "lowerVolumeShare", "insideValueArea", "distanceToPoc", "distanceToVah", "distanceToVal"],
                "artifactPolicy": {"mode": "latest"},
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
    ("feature.indicator_pack", "computations"): {
        "title": "Versioned computations",
        "titleZh": "版本化计算项",
        "description": "Each computation uses the uniform id/kind/implementation/inputs/parameters/condition/outputs contract.",
        "descriptionZh": "每个计算项统一使用 id/kind/implementation/inputs/parameters/condition/outputs 契约。",
    },
    ("feature.indicator_pack", "derivedFeatures"): {
        "title": "Formula-derived features",
        "titleZh": "公式推导特征",
        "description": "Keys are output feature names and values are causal expressions over declared features and OHLCV.",
        "descriptionZh": "Key 是输出特征名，Value 是基于已声明特征与 OHLCV 的因果表达式。",
    },
    ("feature.volume_profile", ""): {
        "title": "Causal Volume Profile",
        "titleZh": "因果成交量分布",
        "description": "Configure explicit data mode, Decimal tick bins, causal window, allocation, value area, outputs, and artifact policy.",
        "descriptionZh": "配置明确的数据模式、Decimal tick 分桶、因果窗口、分配方式、价值区域、输出与 artifact 策略。",
    },
    ("feature.volume_profile", "priceBinning"): {
        "title": "Price binning",
        "titleZh": "价格分桶",
        "description": "Tick size is authoritative persisted instrument metadata; prices off the tick grid fail.",
        "descriptionZh": "tick size 必须是持久化的权威合约元数据；价格不在 tick grid 上会明确失败。",
    },
    ("feature.volume_profile", "window"): {
        "title": "Causal rolling window",
        "titleZh": "因果滚动窗口",
        "description": "When includeCurrentAnchorBar is false, row t uses only the previous window bars.",
        "descriptionZh": "includeCurrentAnchorBar=false 时，第 t 行只使用此前窗口内的 K 线。",
    },
    ("feature.volume_profile", "allocation"): {
        "title": "OHLCV allocation and quality",
        "titleZh": "OHLCV 分配与质量",
        "description": "Lower-timeframe mode requires complete coverage and volume reconciliation; it never falls back to anchor bars.",
        "descriptionZh": "低周期模式必须覆盖完整且成交量对账通过，绝不回退到锚定 K 线。",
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
    """Return the legacy v1 catalog projection from executable definitions."""
    from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
    from .signal_feature_contract import SUPPORTED_CONFIGURED_FEATURE_TYPES

    definitions: list[dict[str, Any]] = []
    for definition in INDICATOR_REGISTRY.definitions():
        # Legacy configured features have no version selector and execute v1.
        # New versioned kernels remain available in computation_catalog.v2 only.
        if definition.version != "1.0.0" or definition.name not in SUPPORTED_CONFIGURED_FEATURE_TYPES:
            continue
        params: dict[str, Any] = {}
        for parameter in definition.parameters:
            schema: dict[str, Any] = {"type": parameter.value_type}
            if parameter.minimum is not None:
                schema["minimum"] = parameter.minimum
            if parameter.exclusive_minimum is not None:
                schema["exclusiveMinimum"] = parameter.exclusive_minimum
            if parameter.maximum is not None:
                schema["maximum"] = parameter.maximum
            if parameter.enum:
                schema["enum"] = list(parameter.enum)
            if parameter.has_default:
                schema["default"] = parameter.default
            params[parameter.name] = schema
        inputs: dict[str, Any] = {}
        default_inputs: dict[str, Any] = {}
        for port in definition.input_ports:
            if port.multiple:
                inputs["featureRefs"] = {"type": "array", "items": {"type": "string"}, "default": []}
                default_inputs["featureRefs"] = []
            elif port.name == "source":
                inputs["source"] = {
                    "type": "string",
                    "minLength": 1,
                    "default": port.default_ref.removeprefix("bar.") if port.default_ref else "close",
                    "description": "Raw bar field or output name of an earlier configured feature.",
                }
                if port.allowed_refs:
                    inputs["source"]["enum"] = [ref.removeprefix("bar.") for ref in port.allowed_refs]
                if port.default_ref:
                    default_inputs["source"] = port.default_ref.removeprefix("bar.")
        default_outputs = [item.default_alias or item.name for item in definition.output_ports]
        default_config: dict[str, Any] = {
            "id": definition.name,
            "type": definition.name,
            "params": {item.name: item.default for item in definition.parameters if item.has_default},
            "outputs": default_outputs,
        }
        if default_inputs:
            default_config["inputs"] = default_inputs
        definitions.append(
            {
                "name": definition.name,
                "title": definition.title,
                "titleZh": definition.title_zh,
                "description": definition.description,
                "descriptionZh": definition.description_zh,
                "category": definition.category,
                "aliases": list(definition.aliases),
                "configCollection": "features",
                "params": params,
                "inputs": inputs,
                "defaultOutputs": default_outputs,
                "defaultConfig": default_config,
                "implementationVersion": definition.version,
            }
        )
    return definitions


def get_computation_catalog(*, execution_only: bool = False, node_type: str | None = None) -> dict[str, Any]:
    from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY

    if node_type not in (None, 'feature.indicator_pack', 'feature.computation_transform'):
        raise ValueError('Unsupported computation catalog node type')
    if execution_only and node_type is not None:
        raise ValueError('Execution catalog is independent of designer node context')
    payload = {
        "schemaVersion": "computation_catalog.v2",
        "formulaLanguageVersion": FORMULA_COMPUTATION_LANGUAGE_VERSION,
        "items": INDICATOR_REGISTRY.catalog(),
    }
    fingerprint_source = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    execution_fingerprint = hashlib.sha256(fingerprint_source.encode("utf-8")).hexdigest()
    if execution_only:
        return {**payload, "fingerprint": execution_fingerprint}
    # Keep the original executable projection/hash unchanged for checkpoints.
    # Node-specific designer defaults are a separate presentation projection.
    projected = []
    for item in payload['items']:
        preferred = item.get('preferredNodeType', 'feature.indicator_pack')
        defaults = {}
        for target in item.get('supportedNodeTypes', ['feature.indicator_pack', 'feature.computation_transform']):
            if target not in ('feature.indicator_pack', 'feature.computation_transform'):
                continue
            candidate = INDICATOR_REGISTRY._default_instance(item['defaultInstance'], target)
            # Preserve explicit kernel port restrictions, e.g. regime bar.frame.
            if any(port['allowedRefs'] and any(ref not in port['allowedRefs'] for ref in (
                [candidate['inputs'][port['name']]['ref']] if not port['multiple']
                else candidate['inputs'][port['name']]['refs']))
                for port in item['inputs'] if port['name'] in candidate['inputs']):
                continue
            defaults[target] = candidate
        item['defaultInstancesByNodeType'] = defaults
        if node_type is not None and node_type not in defaults:
            continue
        if (node_type or preferred) in defaults:
            item['defaultInstance'] = deepcopy(defaults[node_type or preferred])
        projected.append(item)
    payload['items'] = projected
    if node_type is not None:
        payload['defaultNodeType'] = node_type
    payload['executionFingerprint'] = execution_fingerprint
    fingerprint_source = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return {
        **payload,
        "fingerprint": hashlib.sha256(fingerprint_source.encode("utf-8")).hexdigest(),
    }


_NATIVE_COMPUTATION_CATALOG_GETTER = get_computation_catalog


def get_execution_computation_catalog(getter=None) -> dict[str, Any]:
    """Observe custom getters unchanged; native execution excludes UI defaults."""
    getter = get_computation_catalog if getter is None else getter
    return getter(execution_only=True) if getter is _NATIVE_COMPUTATION_CATALOG_GETTER else getter()


def get_formula_feature_dsl_contract() -> dict[str, Any]:
    return _get_formula_feature_dsl_contract()


def get_formula_computation_generation_contract() -> dict[str, Any]:
    """Return the authoritative prompt contract for a v3 formula computation.

    The formula DSL also documents legacy derived-feature expressions, where
    bare feature names are valid. A v3 computation is stricter: every operand
    is declared in ``inputs`` and the expression uses ``input.<name>`` only.
    """

    language = _get_formula_feature_dsl_contract()
    return {
        "schemaVersion": "formula_computation_generation.v1",
        "implementation": {"name": "feature_formula", "version": "2.0.0"},
        "languageVersion": FORMULA_COMPUTATION_LANGUAGE_VERSION,
        "defaultInstance": {
            "id": "formula_value",
            "kind": "formula",
            "implementation": {"name": "feature_formula", "version": "2.0.0"},
            "inputs": {"close": {"type": "series", "ref": "bar.close"}},
            "parameters": {
                "expression": "input.close",
                "language": FORMULA_COMPUTATION_LANGUAGE_VERSION,
            },
            "condition": {"type": "always"},
            "outputs": {"value": "formulaValue"},
        },
        "expressionScope": {
            "allowedOperands": "input.<declaredInputName>",
            "forbiddenOperands": [
                "bare input names such as close or priceRsi",
                "bar.<field> inside the expression",
                "feature.<alias> inside the expression",
                "undeclared names",
            ],
            "inputReferenceByNodeType": {
                "feature.indicator_pack": "bar.<field> or feature.<earlierComputationOutputAlias>",
                "feature.computation_transform": "source.<upstreamAlias> or feature.<earlierComputationOutputAlias>",
            },
            "dependencyOrder": (
                "Every feature.<alias> input ref must name an output alias declared by an earlier "
                "computation in the same computations array."
            ),
            "historySyntax": "input.<declaredInputName>[-N]",
        },
        "allowedFunctions": [
            {"name": item["name"], "signature": item["signature"]}
            for item in language["functions"]
        ],
        "operators": deepcopy(language["operators"]),
        "limits": deepcopy(language["limits"]),
        "resultTypeRules": {
            "allowed": ["number", "boolean"],
            "number": (
                "Use a numeric operand or arithmetic expression. Every operand must resolve to a "
                "numeric input; do not pass through time, timestamp, symbol, or another string input."
            ),
            "boolean": (
                "Use a top-level comparison, and/or expression, or `not` expression. To derive a "
                "session predicate from bar.time, compare the declared time input to literal HH:MM:SS "
                "strings in the same expression; never create an intermediate string-valued formula."
            ),
            "stringInputs": (
                "String-valued raw inputs may be operands of a boolean comparison, but they can never "
                "be the result of a formula computation. Do not materialize pass-through helpers such "
                "as barTime = input.time or eventTimestamp = input.timestamp."
            ),
        },
        "invalidExamples": [
            {
                "reason": "The expression returns the string-valued bar.time input.",
                "inputs": {"time": {"type": "series", "ref": "bar.time"}},
                "expression": "input.time",
                "outputs": {"value": "barTime"},
            },
        ],
        "examples": [
            {
                "inputs": {"close": {"type": "series", "ref": "bar.close"}},
                "expression": "input.close / input.close[-1] - 1",
            },
            {
                "inputs": {"time": {"type": "series", "ref": "bar.time"}},
                "expression": "input.time >= '09:30:00' and input.time < '16:00:00'",
            },
            {
                "inputs": {
                    "priceRsi": {"type": "series", "ref": "feature.priceRsi3"},
                    "returnRsi": {"type": "series", "ref": "feature.returnRsi2"},
                    "percentRank": {
                        "type": "series",
                        "ref": "feature.returnPercentRank100",
                    },
                },
                "expression": "(input.priceRsi + input.returnRsi + input.percentRank) / 3",
            },
        ],
        "preflight": (
            "Before returning, every non-function identifier in parameters.expression must resolve "
            "to an exact key in the same computation's inputs object through input.<key>. The inferred "
            "result must be number or boolean, and the expression must stay within limits.maxAstNodes; "
            "delete unused computations, reject every pass-through of a string-valued input, and use "
            "a state machine instead of unrolling many repeated historical branches."
        ),
    }


def validate_node_config_template(node_type: str, config: Mapping[str, Any]) -> None:
    """Validate template config against the executable runtime contract."""

    if not isinstance(config, Mapping) or not config:
        raise ValueError(f"{node_type} template config must be a non-empty object.")
    if node_type == "feature.indicator_pack":
        if config.get("version") == "indicator_pack.v3":
            from .computation_runtime_cache import compile_runtime_computation_plan

            compile_runtime_computation_plan(config)
            return
        from .signal_feature_contract import (
            INDICATOR_PACK_CONFIG_VERSION,
            SUPPORTED_CONFIGURED_FEATURE_TYPES,
        )
        compile_formula_features(config)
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
    if node_type == "feature.computation_transform":
        from .computation_runtime_cache import compile_runtime_computation_plan

        compile_runtime_computation_plan(config)
        return
    if node_type == "feature.row_merge":
        from .row_merge import compile_row_merge_config

        compile_row_merge_config(config)
        return
    if node_type == "feature.market_regime_classifier":
        from ati_shared_sdk.common.strategy_semantics import compile_market_regime_config

        compile_market_regime_config(config)
        return
    if node_type == "feature.volume_profile":
        from ati_shared_sdk.common.strategy_semantics import compile_volume_profile_config

        compile_volume_profile_config(config)
        return
    if node_type == "feature.state_machine":
        from .computation_runtime_cache import compile_runtime_state_machine_program

        compile_runtime_state_machine_program(config)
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
        from ati_shared_sdk.common.risk_semantics import market_regime_filter_enabled

        market_regime_filter_enabled(config)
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
        "formulaGuideAvailable": (
            node_type == "feature.indicator_pack" and dot_path in {"computations", "derivedFeatures"}
        ) or (
            node_type == "feature.computation_transform" and dot_path == "computations"
        ),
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
    "get_formula_computation_generation_contract",
    "list_feature_node_config_template_summaries",
    "list_node_config_template_summaries",
    "list_indicator_definitions",
    "get_computation_catalog",
    "validate_all_feature_config_templates",
    "validate_all_node_config_templates",
    "validate_feature_node_config_template",
    "validate_node_config_template",
]

_registered_program = registered_program_contract()
_NODE_CONFIG_TEMPLATES['feature.state_machine'] += ({
    'templateId':'state_machine.registered_liquidity_lifecycle',
    'name':'Registered liquidity lifecycle','nameZh':'注册流动性生命周期',
    'description':'Versioned pure reducer owned by the existing state-machine clock and checkpoints.',
    'descriptionZh':'现有状态机管理时钟与检查点，版本化纯算法负责流动性更新。',
    'recommended':False,
    'config':{'version':REGISTERED_STATE_VERSION,'programRef':deepcopy(_registered_program['programRef']),
              'parameters':deepcopy(_registered_program['parameters'])},
},)
