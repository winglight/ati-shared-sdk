"""Builtin node classes for Strategy Studio."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Awaitable, Callable

from ..strategy_semantics.volume_profile import VOLUME_PROFILE_OUTPUTS
from .node_framework import BaseNode, NodeContext
from .schemas import StrategyStudioNodeDefinition
from .semantic_capabilities import semantic_capabilities_for


NodeRunner = Callable[[NodeContext, dict[str, Any]], Awaitable[dict[str, Any]]]


def _signal_rule_operand_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["type"],
        "properties": {
            "type": {"type": "string", "enum": ["feature", "bar", "constant", "parameter"]},
            "ref": {"type": "string", "description": "Required for feature and parameter operands. Use ref, not key/name."},
            "field": {
                "type": "string",
                "enum": ["open", "high", "low", "close", "volume", "timestamp", "time", "end", "start"],
                "description": "Required for bar operands only.",
            },
            "value": {
                "type": ["number", "string", "boolean", "null"],
                "description": "Required for constant operands only. Numeric thresholds remain JSON numbers; enum/state comparisons remain strings.",
            },
        },
        "allOf": [
            {"if": {"properties": {"type": {"const": "feature"}}}, "then": {"required": ["ref"]}},
            {"if": {"properties": {"type": {"const": "parameter"}}}, "then": {"required": ["ref"]}},
            {"if": {"properties": {"type": {"const": "bar"}}}, "then": {"required": ["field"]}},
            {"if": {"properties": {"type": {"const": "constant"}}}, "then": {"required": ["value"]}},
        ],
        "not": {"anyOf": [{"required": ["key"]}, {"required": ["name"]}]},
    }


def _signal_rule_dsl_rule_schema() -> dict[str, Any]:
    operand_schema = _signal_rule_operand_schema()
    return {
        "type": "object",
        "required": ["id", "left", "operator"],
        "properties": {
            "id": {"type": "string", "minLength": 1},
            "inputAlias": {"type": "string", "description": "Source provenance inside a flattened multi-input group."},
            "enabled": {"type": "boolean", "description": "Defaults to true. enabled=false rules are ignored."},
            "required": {"type": "boolean", "description": "Controls condition participation; required=false is diagnostic-only and never gates or counts toward combination thresholds."},
            "side": {"type": "string", "enum": ["long", "short", "both"]},
            "left": operand_schema,
            "operator": {
                "type": "string",
                "enum": ["gt", "gte", "lt", "lte", "eq", "neq", "crosses_above", "crosses_below", "rising", "falling", "is_true", "is_false"],
            },
            "right": operand_schema,
            "lookback": {"type": "integer", "minimum": 1, "default": 1},
            "window": {"type": "integer", "minimum": 1},
            "weight": {"type": "number", "default": 1},
            "reason": {"type": "string"},
        },
        "description": "Feature operand example: {\"type\":\"feature\",\"ref\":\"starRating\"}. Do not use key/name.",
    }


def _signal_template_schema() -> dict[str, Any]:
    return {"type": "object"}


class _RunnerBackedNode(BaseNode):
    DEFINITION: StrategyStudioNodeDefinition

    def __init__(self, runner: NodeRunner) -> None:
        self._runner = runner
        self.type = self.DEFINITION.node_type
        self.category = self.DEFINITION.category

    @classmethod
    def get_definition(cls) -> StrategyStudioNodeDefinition:
        return cls.DEFINITION

    async def run(self, ctx: NodeContext, inputs: dict[str, Any]) -> dict[str, Any]:
        await self.validate_config(ctx)
        await self.validate_inputs(ctx, inputs)
        await self.before_run(ctx, inputs)
        output = await self._runner(ctx, inputs)
        await self.after_run(ctx, output)
        return output


class SourceMarketBarsNode(_RunnerBackedNode):
    output_type = "market_bars"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="source.market_bars",
        title="Market Bars",
        category="source",
        description="Read inline bars or fetch historical candles through the configured market-data provider.",
        semanticCapabilities=semantic_capabilities_for("source.market_bars"),
        requiredDataCapabilities=["market_data.bars.v1"],
        inputKeys=[],
        configSchema={
            "type": "object",
            "required": ["symbol", "timeframe"],
            "properties": {
                "symbol": {"type": "string"},
                "timeframe": {"type": "string"},
                "lookbackBars": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 500},
                "requireExplicitRuntimeInput": {"type": "boolean"},
                "requireAvailabilityAtBarEnd": {"type": "boolean"},
                "requireCausalSourceClocks": {"type": "boolean"},
            },
        },
        uiSchema={"fields": [
            {"name": "symbol", "component": "text"},
            {"name": "timeframe", "component": "select", "options": ["1m", "5m", "1h", "1d"]},
            {"name": "lookbackBars", "component": "number"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class SourceMarketQuoteNode(_RunnerBackedNode):
    output_type = "market_snapshot"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="source.market_quote",
        title="Market Quote",
        category="source",
        description="Read market quotes and output market_snapshot.",
        requiredDataCapabilities=["market_data.quote.v1"],
        inputKeys=[],
        configSchema={"required": ["symbol"]},
        uiSchema={"fields": [{"name": "symbol", "component": "text"}]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class SourceOptionChainNode(_RunnerBackedNode):
    output_type = "market_snapshot"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="source.option_chain",
        title="Option Chain",
        category="source",
        description="Read option chain snapshots and output market_snapshot.",
        requiredAssetClasses=["EQUITY", "FUTURE", "OPTION"],
        requiredDataCapabilities=["market_data.option_chain.v1"],
        inputKeys=[],
        configSchema={"required": ["symbol"]},
        uiSchema={"fields": [{"name": "symbol", "component": "text"}]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class SourceRealtimeSubscriptionNode(_RunnerBackedNode):
    output_type = "market_snapshot"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="source.realtime_subscription",
        title="Realtime Subscription",
        category="source",
        description="Output realtime snapshot results in research/paper mode.",
        inputKeys=[],
        configSchema={"required": ["symbol"]},
        uiSchema={"fields": [{"name": "symbol", "component": "text"}]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class ContentNewsFetchNode(_RunnerBackedNode):
    output_type = "content_bundle"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="content.news_fetch",
        title="News Fetch",
        category="content",
        description="Fetch news and output content_bundle.",
        inputKeys=[],
        configSchema={"required": []},
        uiSchema={"fields": [{"name": "symbol", "component": "text"}]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class AnalysisNewsSentimentNode(_RunnerBackedNode):
    output_type = "analysis_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="analysis.news_sentiment",
        title="News Sentiment",
        category="analysis",
        description="Analyze news bundles and output analysis_result.",
        inputKeys=["content"],
        configSchema={"required": []},
        uiSchema={"fields": []},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class AnalysisMarketRegimeNode(_RunnerBackedNode):
    output_type = "analysis_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="analysis.market_regime",
        title="Market Regime",
        category="analysis",
        description="Determine market regime from bars and news context.",
        inputKeys=["bars", "content"],
        configSchema={"required": []},
        uiSchema={"fields": []},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class SelectorSymbolRankerNode(_RunnerBackedNode):
    output_type = "selection_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="selector.symbol_ranker",
        title="Symbol Ranker",
        category="selector",
        description="Output selection_result from feature_set and analysis_result.",
        inputKeys=["features", "analysis"],
        configSchema={"required": []},
        uiSchema={"fields": []},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class FeatureIndicatorPackNode(_RunnerBackedNode):
    output_type = "feature_set"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="feature.indicator_pack",
        title="Indicator Pack",
        category="feature",
        description="Compute registered trend, momentum, volatility, and volume features and output feature_set.",
        semanticCapabilities=semantic_capabilities_for("feature.indicator_pack"),
        inputKeys=["bars"],
        configSchema={
            "type": "object",
            "additionalProperties": False,
            "required": ["version"],
            "properties": {
                "version": {"type": "string", "enum": ["indicator_pack.v2", "indicator_pack.v3"]},
                "preserveSourceAvailability": {"type": "boolean"},
                "hmaLen": {"type": "integer", "minimum": 1},
                "rsiLen": {"type": "integer", "minimum": 1},
                "adxLen": {"type": "integer", "minimum": 1},
                "adxSmooth": {"type": "integer", "minimum": 1},
                "features": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["type", "outputs"],
                        "not": {"required": ["name"]},
                        "properties": {
                            "id": {"type": "string"},
                            "type": {
                                "type": "string",
                                "description": (
                                    "Built-in feature discriminator. Every registered indicator "
                                    "and composite feature is declared in config.features."
                                ),
                                "enum": [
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
                                ],
                            },
                            "inputs": {
                                "type": "object",
                                "properties": {
                                    "source": {
                                        "type": "string",
                                        "minLength": 1,
                                        "description": "Raw bar field or output of an earlier configured feature.",
                                    },
                                    "featureRefs": {"type": "array", "items": {"type": "string"}},
                                },
                            },
                            "params": {
                                "type": "object",
                                "properties": {
                                    "length": {"type": "integer", "minimum": 1},
                                    "smoothing": {"type": "integer", "minimum": 1},
                                    "fastLength": {"type": "integer", "minimum": 1},
                                    "slowLength": {"type": "integer", "minimum": 1},
                                    "signalLength": {"type": "integer", "minimum": 1},
                                    "stdDevMultiplier": {"type": "number", "exclusiveMinimum": 0},
                                    "atrLength": {"type": "integer", "minimum": 1},
                                    "atrMultiplier": {"type": "number", "exclusiveMinimum": 0},
                                    "channelLength": {"type": "integer", "minimum": 1},
                                    "averageLength": {"type": "integer", "minimum": 1},
                                    "neighborsCount": {"type": "integer", "minimum": 1},
                                    "maxBarsBack": {"type": "integer", "minimum": 1},
                                    "predictionHorizonBars": {"type": "integer", "minimum": 1},
                                    "chronologicalSpacingBars": {"type": "integer", "minimum": 1},
                                    "lookback": {"type": "integer", "minimum": 1},
                                    "forecastHorizon": {"type": "integer", "minimum": 1},
                                    "weighting": {"type": "string", "enum": ["recent_linear"]},
                                    "weightStrength": {"type": "number"},
                                    "zeroVolumeFallback": {"type": "number"},
                                    "sessionTimezone": {"type": "string"},
                                    "resetTime": {"type": "string", "pattern": "^\\d{2}:\\d{2}:\\d{2}$"},
                                    "pivLen": {"type": "integer", "minimum": 1},
                                    "maxPools": {"type": "integer", "minimum": 1},
                                    "removeTakenPools": {"type": "boolean"},
                                    "warmupBars": {"type": "integer", "minimum": 0},
                                    "thrBase": {"type": "number"},
                                    "thrStep": {"type": "number"},
                                    "thresholdArms": {"type": "integer", "minimum": 1},
                                    "multiplierDecimal": {
                                        "type": "string",
                                        "pattern": "^[+-]?(?:[0-9]+(?:\\.[0-9]*)?|\\.[0-9]+)$",
                                    },
                                },
                            },
                            "outputs": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                        },
                    },
                },
                "derivedFeatures": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Derived feature expressions keyed by output name. Raw bar fields symbol, timestamp, time, timeframe, open, high, low, close and volume are available by name or as bar.<field>; time is America/New_York HH:MM:SS. Use highest/lowest(field, lookback) and [-N] for prior bars.",
                },
                "computations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["id", "kind", "implementation", "inputs", "parameters", "condition", "outputs"],
                        "properties": {
                            "id": {"type": "string", "pattern": "^[a-z][a-z0-9_]*$"},
                            "kind": {"type": "string", "enum": ["indicator", "formula"]},
                            "implementation": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["name", "version"],
                                "properties": {
                                    "name": {"type": "string", "pattern": "^[a-z][a-z0-9_]*$"},
                                    "version": {"type": "string", "pattern": "^[0-9]+\\.[0-9]+\\.[0-9]+$"},
                                },
                            },
                            "inputs": {
                                "type": "object",
                                "propertyNames": {"pattern": "^[a-z][A-Za-z0-9]*$"},
                                "additionalProperties": {
                                    "oneOf": [
                                        {
                                            "type": "object",
                                            "additionalProperties": False,
                                            "required": ["type", "ref"],
                                            "properties": {
                                                "type": {"const": "series"},
                                                "ref": {"type": "string", "pattern": "^(?:bar|feature)\\.[A-Za-z][A-Za-z0-9]*$"},
                                            },
                                        },
                                        {
                                            "type": "object",
                                            "additionalProperties": False,
                                            "required": ["type", "refs"],
                                            "properties": {
                                                "type": {"const": "seriesList"},
                                                "refs": {"type": "array", "items": {"type": "string", "pattern": "^(?:bar|feature)\\.[A-Za-z][A-Za-z0-9]*$"}},
                                            },
                                        },
                                    ]
                                },
                            },
                            "parameters": {"type": "object"},
                            "condition": {
                                "oneOf": [
                                    {
                                        "type": "object",
                                        "additionalProperties": False,
                                        "required": ["type"],
                                        "properties": {"type": {"const": "always"}},
                                    },
                                    {
                                        "type": "object",
                                        "additionalProperties": False,
                                        "required": ["type", "language", "expression", "onFalse", "onNull"],
                                        "properties": {
                                            "type": {"const": "expression"},
                                            "language": {"const": "feature_formula.v2"},
                                            "expression": {"type": "string", "minLength": 1},
                                            "onFalse": {"const": "null"},
                                            "onNull": {"enum": ["false", "fail"]},
                                        },
                                    },
                                ]
                            },
                            "outputs": {
                                "type": "object",
                                "minProperties": 1,
                                "propertyNames": {"pattern": "^[a-z][A-Za-z0-9]*$"},
                                "additionalProperties": {"type": "string", "pattern": "^[a-z][A-Za-z0-9]*$"},
                            },
                        },
                    },
                },
            },
            "allOf": [
                {
                    "if": {"properties": {"version": {"const": "indicator_pack.v2"}}},
                    "then": {"not": {"required": ["computations"]}},
                },
                {
                    "if": {"properties": {"version": {"const": "indicator_pack.v3"}}},
                    "then": {
                        "required": ["computations"],
                        "not": {"anyOf": [{"required": ["features"]}, {"required": ["derivedFeatures"]}, {"required": ["hmaLen"]}, {"required": ["rsiLen"]}, {"required": ["adxLen"]}, {"required": ["adxSmooth"]}]},
                    },
                },
            ],
        },
        uiSchema={"fields": [
            {"name": "hmaLen", "component": "number"},
            {"name": "rsiLen", "component": "number"},
            {"name": "adxLen", "component": "number"},
            {"name": "adxSmooth", "component": "number"},
            {
                "name": "features.params.sessionTimezone",
                "component": "combobox",
                "options": [
                    "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
                    "Europe/London", "Europe/Berlin", "Asia/Shanghai", "Asia/Hong_Kong",
                    "Asia/Tokyo", "UTC", "Australia/Sydney",
                ],
            },
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


def _computation_transform_schema() -> dict[str, Any]:
    computations = deepcopy(
        FeatureIndicatorPackNode.DEFINITION.config_schema["properties"]["computations"]
    )
    input_variants = computations["items"]["properties"]["inputs"]["additionalProperties"]["oneOf"]
    input_variants[0]["properties"]["ref"]["pattern"] = r"^(?:source|feature)\.[A-Za-z][A-Za-z0-9]*$"
    input_variants[1]["properties"]["refs"]["items"]["pattern"] = r"^(?:source|feature)\.[A-Za-z][A-Za-z0-9]*$"
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["version", "computations"],
        "properties": {
            "version": {"type": "string", "const": "computation_transform.v1"},
            "preserveSourceAvailability": {"type": "boolean"},
            "computations": computations,
        },
    }


class FeatureRowMergeNode(_RunnerBackedNode):
    output_type = "feature_set"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="feature.row_merge",
        title="Row-Aligned Feature Merge",
        category="feature",
        description=(
            "Strictly merge two or more decision-clock feature sets with identical symbol, timestamp, "
            "row count, and row order. The node never performs ASOF, fill, drop, or aggregation."
        ),
        semanticCapabilities=semantic_capabilities_for("feature.row_merge"),
        inputKeys=["features"],
        configSchema={
            "type": "object",
            "additionalProperties": False,
            "required": ["version", "primaryInputAlias", "joinKeys", "inputs", "collisionPolicy", "missingRowPolicy"],
            "properties": {
                "version": {"type": "string", "const": "row_merge.v1"},
                "primaryInputAlias": {"type": "string", "minLength": 1},
                "joinKeys": {
                    "type": "array",
                    "const": ["symbol", "timestamp"],
                    "default": ["symbol", "timestamp"],
                },
                "inputs": {
                    "type": "array",
                    "minItems": 2,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["inputAlias", "select"],
                        "properties": {
                            "inputAlias": {"type": "string", "minLength": 1},
                            "select": {
                                "type": "array",
                                "minItems": 1,
                                "items": {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["field"],
                                    "properties": {
                                        "field": {"type": "string", "minLength": 1},
                                        "as": {"type": "string", "minLength": 1},
                                    },
                                },
                            },
                        },
                    },
                },
                "collisionPolicy": {"type": "string", "const": "error"},
                "missingRowPolicy": {"type": "string", "const": "error"},
            },
        },
        uiSchema={"fields": [
            {"name": "primaryInputAlias", "component": "input-alias-select"},
            {"name": "joinKeys", "component": "readonly-list"},
            {"name": "inputs", "component": "row-merge-projection"},
            {"name": "collisionPolicy", "component": "readonly"},
            {"name": "missingRowPolicy", "component": "readonly"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class FeatureComputationTransformNode(_RunnerBackedNode):
    output_type = "feature_set"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="feature.computation_transform",
        title="Feature Computation Transform",
        category="feature",
        description=(
            "Apply the shared registered-indicator and safe-formula computation engine to one upstream "
            "feature set while preserving its input fields and decision clock."
        ),
        semanticCapabilities=semantic_capabilities_for("feature.computation_transform"),
        inputKeys=["features"],
        configSchema=_computation_transform_schema(),
        uiSchema={"fields": [
            {"name": "computations", "component": "computation-editor", "sourceNamespace": "source"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


_STATE_MACHINE_STORE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["maxItems"],
    "properties": {
        "type": {"type": "string", "const": "level_set"},
        "maxItems": {"type": "integer", "minimum": 1},
        "maxAgeBars": {"type": "integer", "minimum": 1},
        "deduplicateBy": {"type": "string"},
        "overflowPolicy": {"type": "string", "enum": ["drop_oldest", "error"]},
    },
}
_STATE_MACHINE_STORE_OP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["store", "op"],
    "properties": {
        "store": {"type": "string"},
        "op": {"type": "string", "enum": ["insert", "remove", "remove_where", "clear", "mark"]},
        "value": {"type": ["number", "string", "boolean", "null"]},
        "when": {"type": "string"},
        "mark": {"type": "string"},
    },
}
_STATE_MACHINE_ASSIGNMENT_VALUE_SCHEMA: dict[str, Any] = {
    "oneOf": [
        {
            "type": "string",
            "minLength": 1,
            "not": {"enum": ["true", "false", "null", "True", "False", "None"]},
            "description": (
                "A non-literal state-machine expression. Emit boolean and null literals as native "
                "JSON true, false, or null rather than quoted strings."
            ),
        },
        {"type": "boolean"},
        {"type": "number"},
        {"type": "null"},
    ]
}
_STATE_MACHINE_TRANSITION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["id", "from", "to", "when"],
    "properties": {
        "id": {"type": "string", "minLength": 1},
        "from": {
            "oneOf": [
                {"type": "string"},
                {"type": "array", "minItems": 1, "items": {"type": "string"}},
            ]
        },
        "to": {"type": "string", "minLength": 1},
        "priority": {"type": "integer"},
        "when": {"type": "string", "minLength": 1},
        "set": {
            "type": "object",
            "additionalProperties": _STATE_MACHINE_ASSIGNMENT_VALUE_SCHEMA,
        },
        "storeOps": {"type": "array", "items": _STATE_MACHINE_STORE_OP_SCHEMA},
    },
}
_STATE_MACHINE_MACHINE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["id", "initialState", "variables", "transitions"],
    "properties": {
        "id": {"type": "string", "minLength": 1},
        "initialState": {"type": "string", "minLength": 1},
        "variables": {"type": "object"},
        "stores": {"type": "object", "additionalProperties": _STATE_MACHINE_STORE_SCHEMA},
        "transitions": {
            "type": "array",
            "minItems": 1,
            "items": _STATE_MACHINE_TRANSITION_SCHEMA,
        },
    },
}


class FeatureStateMachineNode(_RunnerBackedNode):
    output_type = "feature_set"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="feature.state_machine",
        title="Feature State Machine",
        category="feature",
        description="Perform deterministic window calculations and state scans over complete feature rows.",
        semanticCapabilities=semantic_capabilities_for("feature.state_machine"),
        inputKeys=["features"],
        configSchema={
            "type": "object",
            "additionalProperties": False,
            "description": (
                "Closed deterministic state-machine DSL. Machine objects contain only id, initialState, "
                "variables, optional stores, and transitions; never emit states, actions, or events."
            ),
            "required": ["version", "partitionBy", "orderBy", "evaluation", "machines", "exports"],
            "properties": {
                "version": {"type": "string", "const": "feature_state_machine.v1"},
                "executionPositionContext": {"type": "string", "enum": ["native_flat_pending.v1", "native_entry_capacity.v1"]},
                "marketClockContext": {"type": "object", "additionalProperties": False,
                    "required": ["version", "timezone"], "properties": {
                        "version": {"type": "string", "const": "bar_clock.v1"},
                        "timezone": {"type": "string", "const": "America/New_York"}}},
                "partitionBy": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "orderBy": {"type": "string", "const": "timestamp"},
                "evaluation": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["trigger", "transitionPolicy", "assignments", "nullConditionPolicy"],
                    "properties": {
                        "trigger": {"type": "string", "const": "bar_close"},
                        "transitionPolicy": {"type": "string", "const": "first_match"},
                        "assignments": {"type": "string", "const": "simultaneous"},
                        "nullConditionPolicy": {"type": "string", "const": "false"},
                    },
                },
                "parameters": {"type": "object"},
                "windows": {
                    "type": "object",
                    "additionalProperties": {
                        "oneOf": [
                            {"type": "string"},
                            {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["expression"],
                                "properties": {"expression": {"type": "string"}},
                            },
                        ]
                    },
                },
                "stores": {"type": "object", "additionalProperties": _STATE_MACHINE_STORE_SCHEMA},
                "machines": {
                    "type": "array",
                    "minItems": 1,
                    "items": _STATE_MACHINE_MACHINE_SCHEMA,
                },
                "exports": {"type": "object", "additionalProperties": {"type": "string"}},
            },
        },
        uiSchema={"fields": [
            {"name": "version", "component": "text"}, {"name": "partitionBy", "component": "json"},
            {"name": "parameters", "component": "json"}, {"name": "windows", "component": "json"},
            {"name": "stores", "component": "json"}, {"name": "machines", "component": "json"},
            {"name": "exports", "component": "json"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


from ..strategy_semantics.registered_state_programs import registered_program_contract
FeatureStateMachineNode.DEFINITION.config_schema = {
    "oneOf": [FeatureStateMachineNode.DEFINITION.config_schema,
              registered_program_contract()["configSchema"]]
}


class FeatureAsofJoinNode(_RunnerBackedNode):
    output_type = "feature_set"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="feature.asof_join",
        title="Causal ASOF Join",
        category="feature",
        description="Strictly backward-join multi-timeframe features by closed candle end time.",
        semanticCapabilities=semantic_capabilities_for("feature.asof_join"),
        inputKeys=["primary", "contextFeatures"],
        configSchema={
            "required": ["version", "leftTime", "rightTime", "direction", "requireClosed", "partitionBy"],
            "properties": {
                "version": {"type": "string", "const": "feature_asof_join.v1"},
                "leftTime": {"type": "string", "const": "end"}, "rightTime": {"type": "string", "const": "end"},
                "direction": {"type": "string", "const": "backward"}, "allowExactMatches": {"type": "boolean"},
                "requireClosed": {"type": "boolean", "const": True}, "partitionBy": {"type": "array", "minItems": 1},
                "prefixByTimeframe": {"type": "boolean"},
                "prefixLeading": {"type": "string"},
                "prefixSeparator": {"type": "string", "enum": [".", "_", "__"]},
                "missingMatchPolicy": {"type": "string", "const": "null"},
                "outputFeatures": {"type": "array", "items": {"type": "string"}},
            },
        },
        uiSchema={"fields": [{"name": "version", "component": "text"}, {"name": "partitionBy", "component": "json"}]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class FeatureMultiAssetAlignNode(_RunnerBackedNode):
    output_type = "feature_set"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="feature.multi_asset_align",
        semanticCapabilities=semantic_capabilities_for("feature.multi_asset_align"),
        title="Causal Multi-Asset Align",
        category="feature",
        description="Strictly backward-align multi-asset inputs using eventTime/availableAt dual clocks.",
        inputKeys=["frames"],
        configSchema={
            "type": "object",
            "additionalProperties": False,
            "required": [
                "version",
                "anchorInput",
                "direction",
                "eventTimeField",
                "availableAtField",
                "onMissing",
            ],
            "properties": {
                "version": {"type": "string", "const": "feature_multi_asset_align.v1"},
                "anchorInput": {"type": "string", "minLength": 1},
                "direction": {"type": "string", "const": "backward"},
                "eventTimeField": {"type": "string", "const": "eventTime"},
                "availableAtField": {"type": "string", "const": "availableAt"},
                "freshnessLimitSeconds": {
                    "type": "object",
                    "additionalProperties": {
                        "oneOf": [
                            {"type": "string", "pattern": r"^[0-9]+(?:\.[0-9]+)?$"},
                            {"type": "integer", "minimum": 1},
                        ],
                    },
                    "description": "Optional Decimal-safe positive seconds keyed by the exact edge toInputAlias.",
                },
                "onMissing": {"type": "string", "enum": ["error", "drop", "null"]},
            },
        },
        uiSchema={"fields": [
            {"name": "anchorInput", "component": "text"},
            {"name": "freshnessLimitSeconds", "component": "json"},
            {"name": "onMissing", "component": "select"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class FeatureSyntheticSpreadNode(_RunnerBackedNode):
    output_type = "feature_set"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="feature.synthetic_spread",
        title="Synthetic Spread",
        category="feature",
        description="Compute a synthetic spread from aligned assets using explicit Decimal weights.",
        inputKeys=["aligned"],
        configSchema={
            "type": "object",
            "additionalProperties": False,
            "required": ["version", "legs"],
            "properties": {
                "version": {"type": "string", "const": "feature_synthetic_spread.v1"},
                "legs": {
                    "type": "array",
                    "minItems": 2,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["inputAlias", "priceField", "weightDecimal"],
                        "properties": {
                            "inputAlias": {
                                "type": "string",
                                "minLength": 1,
                                "description": "Must exactly match one upstream multi-asset edge toInputAlias.",
                            },
                            "priceField": {
                                "type": "string",
                                "minLength": 1,
                                "description": "Exact field in that aligned input row, for example close or esNotional.",
                            },
                            "weightDecimal": {
                                "type": "string",
                                "pattern": r"^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)$",
                                "description": "Non-zero Decimal-safe string. Never emit a JSON float or coefficient/weight field.",
                            },
                        },
                    },
                },
                "onMissing": {"type": "string", "enum": ["error", "drop"]},
            },
        },
        uiSchema={"fields": [{"name": "legs", "component": "json"}]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class FeatureRollingStatisticsNode(_RunnerBackedNode):
    output_type = "feature_set"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="feature.rolling_statistics",
        semanticCapabilities=semantic_capabilities_for("feature.rolling_statistics"),
        title="Rolling Statistics",
        category="feature",
        description=(
            "Compute deterministic Decimal rolling mean, standard deviation, and z-score for numeric "
            "feature values. Null warm-up observations remain pending instead of failing the node."
        ),
        inputKeys=["features"],
        configSchema={
            "type": "object",
            "additionalProperties": False,
            "required": ["version", "valueField", "window", "minimumPeriods"],
            "properties": {
                "version": {"type": "string", "const": "feature_rolling_statistics.v1"},
                "valueField": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Numeric upstream field. Decimal strings, integers, and finite runtime floats are accepted; "
                        "null warm-up values produce pending outputs."
                    ),
                },
                "window": {"type": "integer", "minimum": 2},
                "minimumPeriods": {"type": "integer", "minimum": 2},
            },
            "description": (
                "Emits fixed feature names spreadDecimal, rollingWindowCount, rollingMeanDecimal, "
                "rollingStdDevDecimal, and zScoreDecimal. Output aliases/config.outputs are unsupported."
            ),
        },
        uiSchema={"fields": [
            {"name": "valueField", "component": "text"},
            {"name": "window", "component": "number"},
            {"name": "minimumPeriods", "component": "number"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class FeatureVolumeProfileNode(_RunnerBackedNode):
    output_type = "feature_set"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="feature.volume_profile",
        title="Volume Profile",
        category="feature",
        description=(
            "Build a causal instrument-price-grid-aligned distribution from anchor bars or "
            "connected lower-timeframe bars and emit POC, value-area, profile balance, distance, "
            "and quality features. No trade-level tick feed is required."
        ),
        semanticCapabilities=semantic_capabilities_for("feature.volume_profile"),
        inputKeys=["anchorBars"],
        optionalInputKeys=["distributionBars"],
        configSchema={
            "type": "object",
            "additionalProperties": False,
            "required": [
                "version", "distributionInputMode", "priceBinning", "window", "allocation",
                "valueArea", "outputs", "artifactPolicy",
            ],
            "properties": {
                "version": {"type": "string", "const": "volume_profile.v1"},
                "distributionInputMode": {
                    "type": "string",
                    "enum": ["anchor_bars", "distribution_bars"],
                    "description": (
                        "Selects the connected bar input used to allocate volume. distribution_bars "
                        "means lower-timeframe OHLCV bars; it does not mean trade-level tick data."
                    ),
                },
                "priceBinning": {
                    "type": "object", "additionalProperties": False,
                    "required": ["mode", "tickSizeDecimal", "ticksPerBin", "alignment", "levelPriceConvention", "offGridPricePolicy"],
                    "properties": {
                        "mode": {
                            "type": "string",
                            "const": "ticks",
                            "description": (
                                "Fixed price-grid unit. A tick is the instrument minimum price "
                                "increment here, not a tick-data input mode."
                            ),
                        },
                        "tickSizeDecimal": {"type": "string", "pattern": "^(?:[0-9]+(?:\\.[0-9]*)?|\\.[0-9]+)$"},
                        "ticksPerBin": {"type": "integer", "minimum": 1},
                        "alignment": {"type": "string", "const": "instrument_tick_grid"},
                        "levelPriceConvention": {"type": "string", "const": "bin_center"},
                        "offGridPricePolicy": {"type": "string", "const": "error"},
                    },
                },
                "window": {
                    "type": "object", "additionalProperties": False,
                    "required": ["type", "bars", "minimumPeriods", "includeCurrentAnchorBar"],
                    "properties": {
                        "type": {"type": "string", "const": "rolling_bars"},
                        "bars": {"type": "integer", "minimum": 1, "maximum": 1000},
                        "minimumPeriods": {"type": "integer", "minimum": 1, "maximum": 1000},
                        "includeCurrentAnchorBar": {"type": "boolean"},
                    },
                },
                "allocation": {
                    "type": "object", "additionalProperties": False,
                    "required": ["mode", "coveragePolicy", "minimumCoverageRatio", "volumeReconciliationTolerancePct"],
                    "properties": {
                        "mode": {"type": "string", "enum": ["uniform_range", "close", "typical_price"]},
                        "coveragePolicy": {"type": "string", "const": "require_complete"},
                        "minimumCoverageRatio": {"type": "number", "minimum": 0, "maximum": 1},
                        "volumeReconciliationTolerancePct": {"type": "number", "minimum": 0},
                    },
                },
                "valueArea": {
                    "type": "object", "additionalProperties": False,
                    "required": ["enabled", "percentage", "method", "pocTieBreak", "expansionTieBreak"],
                    "properties": {
                        "enabled": {"type": "boolean", "const": True},
                        "percentage": {"type": "number", "exclusiveMinimum": 0, "maximum": 1},
                        "method": {"type": "string", "const": "contiguous_from_poc"},
                        "pocTieBreak": {"type": "string", "const": "closest_to_weighted_mean_then_lower"},
                        "expansionTieBreak": {"type": "string", "const": "include_both"},
                    },
                },
                "outputs": {
                    "type": "array", "minItems": 1, "uniqueItems": True,
                    "items": {"type": "string", "enum": list(VOLUME_PROFILE_OUTPUTS)},
                },
                "artifactPolicy": {
                    "type": "object", "additionalProperties": False, "required": ["mode"],
                    "properties": {"mode": {"type": "string", "enum": ["none", "latest"]}},
                },
            },
        },
        uiSchema={"fields": [
            {
                "name": "distributionInputMode",
                "component": "select",
                "label": "Distribution bar input",
                "labelZh": "分布数据输入",
                "description": "Choose anchor bars or connected lower-timeframe distribution bars.",
                "descriptionZh": "选择主周期 bars，或通过 distributionBars 连线接入的更低周期 bars。",
            },
            {
                "name": "priceBinning.mode",
                "component": "readonly",
                "label": "Price grid unit",
                "labelZh": "价格网格单位",
                "description": "Fixed to instrument ticks for price bin alignment; this is not tick market data.",
                "descriptionZh": "固定按合约最小跳动单位对齐价格分箱；这不表示使用 Tick 行情数据。",
                "readOnly": True,
            },
            {"name": "priceBinning.tickSizeDecimal", "component": "decimal"},
            {"name": "priceBinning.ticksPerBin", "component": "number"},
            {"name": "window.bars", "component": "number"},
            {"name": "window.minimumPeriods", "component": "number"},
            {"name": "window.includeCurrentAnchorBar", "component": "boolean"},
            {"name": "allocation.mode", "component": "select"},
            {"name": "allocation.minimumCoverageRatio", "component": "number"},
            {"name": "allocation.volumeReconciliationTolerancePct", "component": "number"},
            {"name": "valueArea.percentage", "component": "number"},
            {"name": "outputs", "component": "multiselect"},
            {"name": "artifactPolicy.mode", "component": "select"},
        ]},
        outputSchema={
            "type": "object", "required": ["type", "data"],
            "xFeatureSchema": {
                **{name: {"type": ["number", "null"]} for name in VOLUME_PROFILE_OUTPUTS if name != "insideValueArea"},
                "insideValueArea": {"type": ["boolean", "null"]},
                "profileReady": {"type": "boolean"},
                "profileQuality": {"type": "string"},
                "profileObservationCount": {"type": "integer"},
                "distributionCoverageRatio": {"type": ["number", "null"]},
            },
        },
        integrationGuide={
            "summary": "Connect anchor bars to anchorBars. Connect lower-timeframe bars only when distributionInputMode=distribution_bars.",
            "steps": [
                "Use $.data.bars from the anchor source for anchorBars.",
                "For distribution_bars mode, connect a strictly lower divisible timeframe to distributionBars.",
                "Pass the full feature_set envelope ($) to state-machine or signal-rule nodes.",
            ],
            "notes": [
                "The node never falls back between anchor and distribution inputs.",
                "priceBinning.mode=ticks describes the price-grid unit and never requests trade-level tick data.",
                "profileQuality records the OHLCV approximation used by the selected allocation mode.",
            ],
        },
    )


class DecisionPositionGroupStateMachineNode(_RunnerBackedNode):
    output_type = "position_group_state"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="decision.position_group_state_machine",
        title="Position Group State Machine",
        category="decision",
        description="Replay deterministic basket state from coordinated StrategyIntent, leg orders, and OMS events.",
        inputKeys=["strategyIntent", "orderIntents", "events"],
        configSchema={
            "required": ["version", "stateId", "runId"],
            "properties": {
                "version": {"type": "string", "const": "position_group_state_machine.v1"},
                "stateId": {"type": "string", "minLength": 1},
                "runId": {"type": "string", "minLength": 1},
            },
        },
        uiSchema={"fields": [
            {"name": "stateId", "component": "text"},
            {"name": "runId", "component": "text"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class FeatureMarketRegimeClassifierNode(_RunnerBackedNode):
    output_type = "feature_set"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="feature.market_regime_classifier",
        title="Market Regime Classifier",
        category="risk",
        description=(
            "Extract required indicators from primary and optional higher-timeframe market bars, "
            "then classify the market into trend/range and high/low-volatility regimes."
        ),
        semanticCapabilities=semantic_capabilities_for("feature.market_regime_classifier"),
        inputKeys=["primary"],
        optionalInputKeys=["contextFeatures"],
        configSchema={
            "required": ["version"],
            "properties": {
                "version": {"type": "string", "const": "market_regime.two_axis.v1"},
                "sourceWeights": {"type": "object", "additionalProperties": {"type": "number", "minimum": 0}},
                "directionality": {
                    "type": "object",
                    "properties": {
                        "efficiencyLookback": {"type": "integer", "minimum": 1},
                        "adxLength": {"type": "integer", "minimum": 1},
                        "adxSmoothing": {"type": "integer", "minimum": 1},
                        "regressionLookback": {"type": "integer", "minimum": 2},
                        "weights": {"type": "object", "additionalProperties": {"type": "number", "minimum": 0}},
                    },
                },
                "volatility": {
                    "type": "object",
                    "properties": {
                        "atrLength": {"type": "integer", "minimum": 1},
                        "realizedVolatilityLookback": {"type": "integer", "minimum": 2},
                        "bandwidthLookback": {"type": "integer", "minimum": 2},
                        "percentileLookback": {"type": "integer", "minimum": 2},
                        "weights": {"type": "object", "additionalProperties": {"type": "number", "minimum": 0}},
                    },
                },
                "thresholds": {"type": "object"},
                "transition": {"type": "object"},
            },
        },
        uiSchema={
            "fields": [
                {"name": "version", "component": "text"},
                {"name": "sourceWeights", "component": "json"},
                {"name": "directionality", "component": "json"},
                {"name": "volatility", "component": "json"},
                {"name": "thresholds", "component": "json"},
                {"name": "transition", "component": "json"},
            ]
        },
        outputSchema={
            "type": "object",
            "required": ["type", "data"],
            "properties": {
                "type": {"const": "feature_set"},
                "data": {"type": "object"},
            },
            "xFeatureSchema": {
                "marketRegime": {
                    "type": "string",
                    "enum": [
                        "RANGE_LOW_VOL",
                        "TREND_LOW_VOL",
                        "RANGE_HIGH_VOL",
                        "TREND_HIGH_VOL",
                        "UNKNOWN",
                    ],
                },
                "trendDirection": {"type": "string", "enum": ["UP", "DOWN", "NONE", "UNKNOWN"]},
                "directionalityScore": {"type": ["number", "null"], "minimum": 0, "maximum": 1},
                "volatilityScore": {"type": ["number", "null"], "minimum": 0, "maximum": 1},
                "marketRegimeConfidence": {"type": ["number", "null"], "minimum": 0, "maximum": 1},
                "regimeChanged": {"type": "boolean"},
            },
            "xEnumStrategyGuidance": {
                "RANGE_LOW_VOL": "Prefer range and mean-reversion strategies.",
                "TREND_LOW_VOL": "Prefer trend pullback/continuation and also check trendDirection.",
                "RANGE_HIGH_VOL": "Default to no new entry.",
                "TREND_HIGH_VOL": "Prefer volatility-scaled momentum and also check trendDirection.",
                "UNKNOWN": "Default to no new entry; do not force an existing position exit.",
            },
        },
    )


class DecisionSignalRuleEngineNode(_RunnerBackedNode):
    output_type = "decision_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="decision.signal_rule_engine",
        title="Signal Rule Engine",
        category="decision",
        description="Output decision_result and historical signal rows from feature_set using the Signal Rule DSL.",
        semanticCapabilities=semantic_capabilities_for("decision.signal_rule_engine"),
        inputKeys=["features", "routeContext"],
        optionalInputKeys=["routeContext"],
        configSchema={
            "required": ["version"],
            "properties": {
                "version": {
                    "type": "string",
                    "enum": [
                        "signal_rule_engine.dsl.v1",
                        "signal_rule_engine.dsl.v2",
                        "signal_rule_engine.dsl.v3",
                    ],
                },
                "entryExecutionGate": {"type": "string", "enum": ["flat_no_pending.v1", "entry_capacity.v1"]},
                "requireCausalAvailability": {"type": "boolean"},
                "direction": {"type": "string", "enum": ["long_only", "short_only", "long_short"]},
                "combine": {"type": "string", "enum": ["all", "any", "n_of_all"]},
                "minimumMatches": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "Required only for n_of_all; counted independently for entry and exit rules.",
                },
                "must": {
                    "type": "array",
                    "items": {"type": "string"},
                    "uniqueItems": True,
                    "description": "Rule ids that must pass in addition to the n_of_all threshold.",
                },
                "entryRules": {
                    "type": "array",
                    "minItems": 1,
                    "items": _signal_rule_dsl_rule_schema(),
                    "description": (
                        "Must contain at least one enabled Signal Rule DSL rule. "
                        "enabled defaults to true; enabled=false rules are ignored."
                    ),
                },
                "exitRules": {"type": "array", "items": _signal_rule_dsl_rule_schema()},
                "metadata": {
                    "type": "object",
                },
                "signalTemplate": _signal_template_schema(),
                "exitSignalTemplate": {"type": "object", "additionalProperties": False,
                    "properties": {"metadata": {"type": "object"}}},
                "anchorInput": {"type": "string"},
                "alignment": {"type": "object"},
                "featureSets": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "inputAlias": {"type": "string"},
                            "inputAliases": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
                            "entryCombine": {"type": "string", "enum": ["all", "any", "n_of_all"]},
                            "entryMinimumMatches": {"type": "integer", "minimum": 1},
                            "entryMust": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
                            "entryRules": {"type": "array", "items": _signal_rule_dsl_rule_schema()},
                            "exitCombine": {"type": "string", "enum": ["all", "any", "n_of_all"]},
                            "exitMinimumMatches": {"type": "integer", "minimum": 1},
                            "exitMust": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
                            "exitRules": {"type": "array", "items": _signal_rule_dsl_rule_schema()},
                        },
                    },
                },
                "featureSetCombine": {"type": "object"},
                "unknownPolicy": {"type": "string", "enum": ["no_signal"]},
            },
        },
        uiSchema={"fields": [
            {"name": "version", "component": "text"},
            {"name": "direction", "component": "select"},
            {"name": "combine", "component": "select"},
            {"name": "minimumMatches", "component": "number"},
            {"name": "must", "component": "multiselect"},
            {"name": "entryRules", "component": "json"},
            {"name": "exitRules", "component": "json"},
            {"name": "signalTemplate", "component": "json"},
            {"name": "metadata", "component": "json"},
            {"name": "anchorInput", "component": "text"},
            {"name": "featureSets", "component": "json"},
            {"name": "featureSetCombine", "component": "json"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class DecisionMlSignalScoreNode(_RunnerBackedNode):
    output_type = "decision_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="decision.ml_signal_score",
        title="ML Signal Score",
        category="decision",
        description=(
            "Convert one verified container inference result into a standard BUY/SELL/HOLD "
            "decision. The node never loads a model or calls Broker, Risk, Exit Engine, or Order."
        ),
        semanticCapabilities=semantic_capabilities_for("decision.ml_signal_score"),
        inputKeys=["bars"],
        configSchema={
            "type": "object",
            "required": ["version", "decisionContract"],
            "properties": {
                "version": {"type": "string", "enum": ["ml_signal_score.v1", "ml_signal_score.v2"]},
                "decisionContract": {"type": "string", "const": "SIGNAL_SCORE"},
            },
            "additionalProperties": False,
        },
        uiSchema={
            "fields": [
                {"name": "version", "component": "text"},
                {"name": "decisionContract", "component": "text"},
            ]
        },
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class DecisionMlTargetPositionNode(_RunnerBackedNode):
    output_type = "decision_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="decision.ml_target_position",
        title="ML Target Position",
        category="decision",
        description=(
            "Project one verified container inference receipt into a bounded target-position "
            "proposal. The node has no Broker, Risk, Exit Engine, or Order authority."
        ),
        semanticCapabilities=semantic_capabilities_for("decision.ml_target_position"),
        inputKeys=["bars"],
        configSchema={
            "type": "object",
            "required": ["version", "decisionContract"],
            "properties": {
                "version": {"type": "string", "const": "ml_target_position.v1"},
                "decisionContract": {"type": "string", "const": "TARGET_POSITION"},
            },
            "additionalProperties": False,
        },
        uiSchema={
            "fields": [
                {"name": "version", "component": "text"},
                {"name": "decisionContract", "component": "text"},
            ]
        },
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class DecisionCodedSignalNode(_RunnerBackedNode):
    output_type = "decision_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="decision.coded_signal",
        title="Coded Signal",
        category="decision",
        description="Implement custom trading signal logic with editable Python code. New use is discouraged; prefer Indicator Pack + Signal Rule Engine.",
        inputKeys=[],
        configSchema={"required": ["sourceCode"]},
        uiSchema={"fields": [
            {"name": "entryFunction", "component": "text"},
            {"name": "promptTemplateId", "component": "text"},
            {"name": "sourceCode", "component": "textarea"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class DecisionAgentSignalNode(_RunnerBackedNode):
    output_type = "decision_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="decision.agent_signal",
        semanticCapabilities=semantic_capabilities_for("decision.agent_signal"),
        title="Agent Signal",
        category="decision",
        description=(
            "Send point-in-time bars and optional position context to one configured local AI provider, "
            "then validate decision.agent_signal.v1. The node has no Broker, Risk, Exit Engine, or Order authority."
        ),
        inputKeys=["bars"],
        optionalInputKeys=["position", "context"],
        configSchema={
            "type": "object",
            "required": ["version", "prompt", "decisionContract"],
            "properties": {
                "version": {"type": "string", "const": "agent_signal.v1"},
                "prompt": {"type": "string", "minLength": 1},
                "decisionContract": {"type": "string", "const": "decision.agent_signal.v1"},
                "contextFields": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
                "toolPolicy": {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
                "lookbackBars": {"type": "integer", "minimum": 1, "maximum": 500},
            },
            "additionalProperties": False,
        },
        uiSchema={
            "fields": [
                {"name": "prompt", "component": "textarea"},
                {"name": "contextFields", "component": "multiselect"},
                {"name": "toolPolicy", "component": "multiselect"},
                {"name": "lookbackBars", "component": "number"},
            ]
        },
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class DecisionEESignalEngineNode(_RunnerBackedNode):
    output_type = "decision_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="decision.ee_signal_engine",
        title="EE Signal Engine",
        category="decision",
        description="Output enhanced decision_result from feature_set and analysis_result.",
        inputKeys=["features", "analysis"],
        configSchema={"required": []},
        uiSchema={"fields": []},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class ExitEERuleNode(_RunnerBackedNode):
    output_type = "exit_decision"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="exit.ee_rule",
        title="Exit Engine Rule",
        category="exit",
        description="Represent one Exit Engine rule with node config and evaluate exit actions through shared ee_engine semantics.",
        inputKeys=["position", "market"],
        optionalInputKeys=["risk", "state", "signal"],
        configSchema={"required": ["ruleId", "layer", "type"]},
        uiSchema={"fields": [
            {"name": "ruleId", "component": "text"},
            {"name": "layer", "component": "text"},
            {"name": "type", "component": "text"},
            {"name": "enabled", "component": "boolean"},
            {"name": "params", "component": "json"},
            {"name": "runtime", "component": "json"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class RiskSignalGuardrailsNode(_RunnerBackedNode):
    output_type = "decision_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="risk.signal_guardrails",
        title="Signal Guardrails",
        category="risk",
        description="Filter decision_result using account and market snapshots.",
        inputKeys=["decision", "market", "account"],
        optionalInputKeys=["market", "account"],
        configSchema={"required": []},
        uiSchema={"fields": []},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class RiskTrendGuardrailsNode(_RunnerBackedNode):
    output_type = "decision_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="risk.trend_guardrails",
        title="Trend Guardrails",
        category="risk",
        description="Evaluate decision_result as allow/degrade/block before entry using multi-timeframe trend, regime, location, and execution quality.",
        semanticCapabilities=semantic_capabilities_for("risk.trend_guardrails"),
        inputKeys=["decision", "features"],
        optionalInputKeys=["trendFeatures", "trendFeaturesList", "market", "execution", "context", "account"],
        configSchema={
            "required": [],
            "properties": {"marketRegimeFilter": {
                "type": "object",
                "description": "Optional higher-timeframe entry-alignment switch; other guardrails remain active.",
                "properties": {"enabled": {"type": "boolean", "default": True}},
            }},
        },
        uiSchema={"fields": [
            {"name": "requireMtfAlignment", "component": "boolean"},
            {"name": "minAdx", "component": "number"},
            {"name": "maxDistanceToVwapAtr", "component": "number"},
            {"name": "maxSpreadTicks", "component": "number"},
            {"name": "maxEstimatedSlippageTicks", "component": "number"},
            {"name": "allowThreshold", "component": "number"},
            {"name": "degradeThreshold", "component": "number"},
            {"name": "degradePositionMultiplier", "component": "number"},
            {"name": "degradeRequireLimitOrder", "component": "boolean"},
            {"name": "degradeTtlSeconds", "component": "number"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class RiskRuntimeRuleNode(_RunnerBackedNode):
    output_type = "decision_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="risk.runtime_rule",
        title="Runtime Risk Rule",
        category="risk",
        description="Represent one risk.v2 rule with node config and execute allow/degrade/block through shared runtime risk semantics.",
        inputKeys=["decision"],
        optionalInputKeys=["market", "account", "context"],
        configSchema={"required": ["ruleId", "scope", "type"]},
        uiSchema={"fields": [
            {"name": "scope", "component": "text"},
            {"name": "type", "component": "text"},
            {"name": "ruleId", "component": "text"},
            {"name": "params", "component": "json"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class RiskVolatilityRangeGateNode(_RunnerBackedNode):
    output_type = "decision_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="risk.volatility_range_gate",
        title="Volatility Range Gate",
        category="risk",
        description="Filter low-volatility compression periods before entry using ATR, recent range, candle body, and directional efficiency.",
        semanticCapabilities=semantic_capabilities_for("risk.volatility_range_gate"),
        inputKeys=["decision", "bars"],
        optionalInputKeys=[],
        configSchema={"required": []},
        uiSchema={"fields": [
            {"name": "atrLen", "component": "number"},
            {"name": "minAtrPoints", "component": "number"},
            {"name": "rangeLookback", "component": "number"},
            {"name": "minRangePoints", "component": "number"},
            {"name": "minRangeAtr", "component": "number"},
            {"name": "minBodyAtrRatio", "component": "number"},
            {"name": "minDirectionalEfficiency", "component": "number"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class ControlConditionalRouterNode(_RunnerBackedNode):
    output_type = "route_context"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="control.conditional_router",
        title="Conditional Router",
        category="control",
        description="Select one configured route before executing downstream branch logic.",
        semanticCapabilities=semantic_capabilities_for("control.conditional_router"),
        inputKeys=["context"],
        optionalInputKeys=["position"],
        configSchema={
            "type": "object",
            "required": ["version", "selectionMode", "routes"],
            "properties": {
                "version": {"type": "string", "const": "conditional_router.v1"},
                "selectionMode": {"type": "string", "const": "single_select"},
                "defaultRouteKey": {"type": "string", "default": "NO_ROUTE"},
                "routes": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "required": ["routeKey", "when"],
                        "properties": {
                            "routeKey": {"type": "string", "minLength": 1},
                            "enabled": {"type": "boolean", "default": True},
                            "priority": {"type": "integer", "default": 0},
                            "when": {
                                "type": "object",
                                "description": "Leaf path/operator/value condition or nested all/any/not condition group.",
                            },
                        },
                    },
                },
                "positionRouting": {
                    "type": "object",
                    "properties": {
                        "ownership": {"type": "string", "enum": ["none", "entry_fill_route"]},
                        "whileOpen": {"type": "string", "enum": ["pin_owner"]},
                        "onCandidateRouteChange": {"type": "string", "enum": ["notify_owner", "exit_then_reclassify"]},
                    },
                },
            },
        },
        uiSchema={"fields": [
            {"name": "version", "component": "text"},
            {"name": "selectionMode", "component": "select"},
            {"name": "defaultRouteKey", "component": "text"},
            {"name": "routes", "component": "json"},
            {"name": "positionRouting", "component": "json"},
        ]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class DecisionRouteMergeNode(_RunnerBackedNode):
    output_type = "decision_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="decision.route_merge",
        title="Route Merge",
        category="decision",
        description="Merge the single active route decision and preserve route provenance.",
        semanticCapabilities=semantic_capabilities_for("decision.route_merge"),
        inputKeys=["decisions", "routeContext"],
        optionalInputKeys=["decisions"],
        configSchema={"type": "object", "required": ["version"], "properties": {"version": {"type": "string", "const": "route_merge.v1"}}},
        uiSchema={"fields": [{"name": "version", "component": "text"}]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class ControlPositionOwnershipGateNode(_RunnerBackedNode):
    output_type = "decision_result"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="control.position_ownership_gate",
        title="Position Ownership Gate",
        category="control",
        description="Allow entries and exits only when their route provenance matches the effective or owner route.",
        inputKeys=["decision", "position", "routeContext"],
        optionalInputKeys=[],
        configSchema={"type": "object", "required": ["version"], "properties": {"version": {"type": "string", "const": "position_ownership_gate.v1"}}},
        uiSchema={"fields": [{"name": "version", "component": "text"}]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class ExecutionTradeSignalBatchNode(_RunnerBackedNode):
    output_type = "trade_signal_batch"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="execution.trade_signal_batch",
        title="Trade Signal Batch",
        category="output",
        description="Normalize decision_result into the final trade_signal_batch output of a publishable workflow.",
        semanticCapabilities=semantic_capabilities_for("execution.trade_signal_batch"),
        inputKeys=["decision"],
        configSchema={"required": []},
        uiSchema={"fields": []},
        outputSchema={
            "type": "object",
            "required": ["type", "data"],
            "properties": {
                "latestSignal": {"type": ["object", "null"]},
                "runtimeSignals": {"type": "array"},
            },
        },
    )


class SourceAccountPositionsNode(_RunnerBackedNode):
    output_type = "market_snapshot"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="source.account_positions",
        title="Account Positions",
        category="source",
        description="Read account/position snapshots and output market_snapshot.",
        inputKeys=[],
        configSchema={"required": []},
        uiSchema={"fields": [{"name": "accountId", "component": "text"}]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class SourcePositionContextNode(_RunnerBackedNode):
    output_type = "position_context"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="source.position_context",
        title="Position Context",
        category="source",
        description="Read authoritative execution-ledger position state and route ownership metadata.",
        inputKeys=[],
        configSchema={"type": "object", "required": []},
        uiSchema={"fields": [{"name": "symbol", "component": "text"}]},
        outputSchema={"type": "object", "required": ["type", "data"]},
    )


class SourceExecutionFeedbackNode(_RunnerBackedNode):
    output_type = "feature_set"
    DEFINITION = StrategyStudioNodeDefinition(
        nodeType="source.execution_feedback",
        semanticCapabilities=semantic_capabilities_for("source.execution_feedback"),
        title="Execution Feedback",
        category="source",
        description=("Read scoped, actual applied-entry feedback from the native research execution owner. "
                     "Incremental entryFillRefs become visible on the next decision bar only; "
                     "requires stateful_bar and a verified provider, never a position snapshot."),
        inputKeys=[],
        configSchema={
            "type": "object", "required": ["version"], "additionalProperties": False,
            "properties": {"version": {"const": "execution_feedback.v1"}},
        },
        uiSchema={"fields": []},
        outputSchema={"type": "object", "required": ["type", "data"]},
        requiredDataCapabilities=["execution.applied_entry_feedback.v1"],
    )
