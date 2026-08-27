"""Canonical UI and agent guidance for nodes that require coordinated wiring.

The guide is deliberately data-only. Strategy Studio uses it to seed a safe
downstream configuration, while Agents receives the same payload in
``node_registry.json``. Adding another complex node should require one registry
entry instead of separate frontend and prompt-specific instructions.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any


_MARKET_REGIME_TREND_RULES: list[dict[str, Any]] = [
    {
        "id": "market-regime-long-low-vol",
        "side": "long",
        "left": {"type": "feature", "ref": "marketRegime"},
        "operator": "eq",
        "right": {"type": "constant", "value": "TREND_LOW_VOL"},
    },
    {
        "id": "market-regime-long-high-vol",
        "side": "long",
        "left": {"type": "feature", "ref": "marketRegime"},
        "operator": "eq",
        "right": {"type": "constant", "value": "TREND_HIGH_VOL"},
    },
    {
        "id": "regime-long-direction",
        "side": "long",
        "left": {"type": "feature", "ref": "trendDirection"},
        "operator": "eq",
        "right": {"type": "constant", "value": "UP"},
    },
    {
        "id": "market-regime-short-low-vol",
        "side": "short",
        "left": {"type": "feature", "ref": "marketRegime"},
        "operator": "eq",
        "right": {"type": "constant", "value": "TREND_LOW_VOL"},
    },
    {
        "id": "market-regime-short-high-vol",
        "side": "short",
        "left": {"type": "feature", "ref": "marketRegime"},
        "operator": "eq",
        "right": {"type": "constant", "value": "TREND_HIGH_VOL"},
    },
    {
        "id": "regime-short-direction",
        "side": "short",
        "left": {"type": "feature", "ref": "trendDirection"},
        "operator": "eq",
        "right": {"type": "constant", "value": "DOWN"},
    },
]


NODE_INTEGRATION_GUIDES: dict[str, dict[str, Any]] = {
    "feature.state_machine": {
        "schemaVersion": "node_integration_guide.v1",
        "title": "Feature State Machine pass-through",
        "titleZh": "Feature State Machine 特征透传",
        "summary": (
            "Feature State Machine preserves every field from each complete upstream feature row and appends "
            "its declared exports to that same row. Downstream decisions therefore consume the state-machine "
            "output as the single canonical feature path when they need both source features and lifecycle state."
        ),
        "summaryZh": (
            "Feature State Machine 会保留上游完整特征行的所有字段，并把声明的 exports 追加到同一行。"
            "当下游决策同时需要原始特征和生命周期状态时，应只使用状态机输出这一条规范特征路径。"
        ),
        "upstreamSteps": [
            "Connect one complete feature_set to features; the output preserves those fields and appends exports.",
            "Decimal-string numeric fields from upstream nodes are valid numeric operands in state-machine comparisons, arithmetic, windows, assignments, and exports; reference the exact field directly and use JSON numeric constants.",
            "Use native JSON scalars for transition assignments: null, true, and false must never be quoted.",
        ],
        "upstreamStepsZh": [
            "将一组完整 feature_set 连接到 features；输出会保留原字段并追加 exports。",
            "上游节点输出的 Decimal 字符串字段可直接用于状态机比较、算术、窗口、赋值和导出；请引用精确字段名，并使用 JSON 数字常量。",
            "transition 赋值必须使用原生 JSON 标量；null、true、false 不能加引号。",
        ],
        "outputFields": [],
        "downstreamIntegrations": [
            {
                "targetNodeType": "decision.signal_rule_engine",
                "targetInputKey": "features",
                "suggestedInputAlias": "entry",
                "requiredTargetConfigVersion": "signal_rule_engine.dsl.v3",
                "title": "Lifecycle-gated entry features",
                "titleZh": "生命周期过滤后的入场特征",
                "description": (
                    "Connect only the state-machine output for this causal path. Do not also connect the "
                    "state machine's direct upstream producer under the same or another alias; that duplicates "
                    "one row stream and prevents rules from combining source fields with lifecycle exports."
                ),
                "descriptionZh": (
                    "这条因果路径只连接状态机输出。不要再把状态机的直接上游以相同或另一个 alias 接入；"
                    "那会重复同一行数据，并妨碍规则把原始字段与生命周期 exports 正确组合。"
                ),
                "customizationSteps": [
                    "Put rules for preserved upstream fields and state-machine exports in the same featureSets group.",
                    "Use one unique toInputAlias for the state-machine edge and make anchorInput match it.",
                ],
                "customizationStepsZh": [
                    "引用上游保留字段和状态机 exports 的规则应放在同一个 featureSets 分组。",
                    "状态机边只使用一个唯一 toInputAlias，且 anchorInput 必须与其一致。",
                ],
            }
        ],
    },
    "risk.trend_guardrails": {
        "schemaVersion": "node_integration_guide.v1",
        "title": "Trend Guardrails connections",
        "titleZh": "Trend Guardrails 节点连接方法",
        "summary": (
            "Trend Guardrails requires a decision input and one or more feature_set inputs. Each graph edge "
            "carries one higher-timeframe confirmation set through the shared features port. The decision input "
            "already owns the primary trading signal context."
        ),
        "summaryZh": (
            "Trend Guardrails 必须连接 decision 与一个或多个 feature_set。每条图边通过统一的 features 端口"
            "传递一组高周期确认特征；主周期交易信号上下文由 decision 输入负责。"
        ),
        "upstreamSteps": [
            "Connect the strategy decision output to decision using the full decision envelope ($).",
            "Connect genuinely different higher-timeframe feature_set producers to the same multi-connection features input.",
            "Use this generic scorer only when every connected feature set exposes its canonical trend vocabulary (trend, trendBias, bias, direction, or the documented generic HMA/EMA fields). A custom indicator pack or market-regime classifier is not automatically compatible merely because it is a feature_set.",
            "Do not add this node when the upstream signal rules already enforce the accepted higher-timeframe EMA, ADX, structure, regime, and entry-location conditions; a second generic scorer changes strategy semantics and can suppress valid entries.",
            "Do not model an edge as feature_set[]; array aggregation is a runtime concern expressed by allowMultiple.",
            "Inputs are graph edges. They are not fields under config and are not restored by a config template.",
        ],
        "upstreamStepsZh": [
            "将策略决策输出通过完整 decision envelope（$）连接到 decision。",
            "需要多周期确认时，将确实不同的高周期 feature_set 输出也连接到同一个可多连 features 输入。",
            "只有每个输入特征集都提供该通用评分器支持的标准趋势字段时才使用本节点；自定义指标包或市场状态分类器并不会仅因类型是 feature_set 就自动兼容。",
            "若上游信号规则已执行高周期 EMA、ADX、结构、市场状态与入场位置条件，不要再添加本通用评分器；重复评分会改变策略语义并可能吞掉有效信号。",
            "不要将单条边定义成 feature_set[]；数组聚合是由 allowMultiple 表达的运行时行为。",
            "这些输入是图连线，不是 config 下的字段，也不能通过 config 模板恢复。",
        ],
        "outputFields": [],
        "downstreamIntegrations": [],
    },
    "feature.market_regime_classifier": {
        "schemaVersion": "node_integration_guide.v1",
        "title": "Market Regime integration",
        "titleZh": "Market Regime 节点设置方法",
        "summary": (
            "This node extracts its own indicators from market bars and emits a typed feature set. "
            "Connecting it to a decision node is not enough: the decision node must contain rules "
            "that reference this input alias."
        ),
        "summaryZh": (
            "该节点直接从行情中提取内部指标并输出带类型的 feature set。仅完成连线不会让过滤器生效；"
            "下游决策节点还必须包含引用该输入 alias 的规则。"
        ),
        "upstreamSteps": [
            "Choose primary from the timeframe that the accepted strategy intent assigns to regime classification, then fan out that existing market-bars source; one primary input is valid and required.",
            "Connect only genuinely different, closed higher-timeframe market-bars sources to contextFeatures.",
            "Use $.data.bars for every market-bars edge. The classifier computes ATR, ADX, efficiency and volatility internally.",
            "Keep enough source history for both classifier warmup and a usable evaluation window; requiredWarmup bars alone produce no representative classified sample.",
            "Every source.market_bars output must carry timestamp, causal bar-close end, timeframe, symbol, and closed state so classifier output can enter feature.asof_join without losing its clock.",
        ],
        "upstreamStepsZh": [
            "将现有主周期行情源同时连接到 primary，不要重复创建相同订阅。",
            "仅将确实不同且已收盘的高周期行情源连接到 contextFeatures。",
            "所有行情边使用 $.data.bars；ATR、ADX、效率和波动率由节点内部计算。",
            "行情历史必须同时覆盖 classifier warmup 与可用评估窗口；只有 requiredWarmup 数量的 bars 不能形成有代表性的分类样本。",
            "每个 source.market_bars 输出必须包含 timestamp、因果收盘时间 end、timeframe、symbol 与收盘状态，确保 classifier 输出可继续进入 feature.asof_join。",
        ],
        "outputFields": [
            {"name": "marketRegime", "type": "enum", "values": ["RANGE_LOW_VOL", "TREND_LOW_VOL", "RANGE_HIGH_VOL", "TREND_HIGH_VOL", "UNKNOWN"]},
            {"name": "trendDirection", "type": "enum", "values": ["UP", "DOWN", "NONE", "UNKNOWN"]},
            {"name": "directionalityState", "type": "enum", "values": ["TREND", "RANGE", "UNKNOWN"]},
            {"name": "volatilityState", "type": "enum", "values": ["HIGH", "LOW", "UNKNOWN"]},
            {"name": "directionalityScore", "type": "number"},
            {"name": "volatilityScore", "type": "number"},
            {"name": "marketRegimeConfidence", "type": "number"},
            {"name": "regimeChanged", "type": "boolean"},
        ],
        "downstreamIntegrations": [
            {
                "targetNodeType": "decision.signal_rule_engine",
                "targetInputKey": "features",
                "suggestedInputAlias": "regime",
                "requiredTargetConfigVersion": "signal_rule_engine.dsl.v3",
                "title": "Trend regime entry filter",
                "titleZh": "趋势场景入场过滤器",
                "description": (
                    "The default group permits long entries only in an UP trend and short entries only "
                    "in a DOWN trend. It is combined with the primary entry feature set using AND."
                ),
                "descriptionZh": (
                    "默认规则仅在上涨趋势允许做多、下跌趋势允许做空，并通过 AND 与主入场 feature set 合并。"
                ),
                "defaultRuleGroup": {
                    "entryCombine": "n_of_all",
                    "entryMinimumMatches": 2,
                    "entryMust": ["regime-long-direction", "regime-short-direction"],
                    "entryRules": _MARKET_REGIME_TREND_RULES,
                    "exitCombine": "any",
                    "exitRules": [],
                },
                "targetConfigPatch": {
                    "alignment": {"mode": "exact", "onMissing": "unknown"},
                    "featureSetCombine": {"entry": "all", "exit": "any"},
                    "unknownPolicy": "no_signal",
                },
                "customizationSteps": [
                    "Edit the regime featureSets group in Signal Rule Engine; do not place these refs in another input alias.",
                    "Every DSL v3 feature set must have exactly the anchor row count, timestamps, and symbol. If regime uses a higher timeframe, causally ASOF-join or broadcast its fields onto the entry rows; never feed raw higher-timeframe classifier/router rows as a second feature set.",
                    "When control.conditional_router plus decision.route_merge already selects the active branch, keep router output on routeContext/conditional edges and do not duplicate it as signal_rule_engine.features.",
                    "For a range strategy, replace directionalityState TREND with RANGE and remove directional UP/DOWN rules if they are not part of the strategy.",
                    "Use volatilityState or marketRegime to include or exclude high-volatility entries. UNKNOWN should normally remain blocked.",
                    "Keep at least one enabled entry or exit rule in every connected feature-set group.",
                ],
                "customizationStepsZh": [
                    "在 Signal Rule Engine 的 regime featureSets 分组中修改规则；不要在其他输入 alias 中引用这些字段。",
                    "DSL v3 的每个 feature set 必须与 anchor 的行数、时间戳和 symbol 完全一致。若 regime 使用更高周期，必须先通过因果 ASOF join/broadcast 映射到入场行；禁止把原始高周期 classifier/router 行直接作为第二个 feature set。",
                    "若 control.conditional_router 与 decision.route_merge 已负责选择有效分支，router 输出只能用于 routeContext/条件边，不要重复接入 signal_rule_engine.features。",
                    "震荡策略可将 directionalityState 的 TREND 改为 RANGE；若策略不要求方向则移除 UP/DOWN 条件。",
                    "使用 volatilityState 或 marketRegime 控制高波动入场；通常应继续阻止 UNKNOWN。",
                    "每个已连接的 feature-set 分组至少保留一条启用的入场或出场规则。",
                ],
            }
        ],
    },
    "feature.volume_profile": {
        "schemaVersion": "node_integration_guide.v1",
        "title": "Causal Volume Profile wiring",
        "titleZh": "因果成交量分布接线",
        "summary": "Anchor bars define output rows. Optional lower-timeframe distribution bars are accepted only when the saved input mode explicitly requires them.",
        "summaryZh": "锚定 K 线决定输出行；仅当持久化输入模式明确要求时，才允许接入可选低周期分布 K 线。",
        "upstreamSteps": [
            "Connect the anchor source with fromPath=$.data.bars to anchorBars.",
            "In distribution_bars mode, connect a strictly smaller divisible timeframe with fromPath=$.data.bars to distributionBars.",
            "Keep symbol, source config, execution subscriptions, dataSubscriptionSpec, and universeSpec consistent.",
        ],
        "upstreamStepsZh": [
            "将锚定行情源以 fromPath=$.data.bars 连接到 anchorBars。",
            "distribution_bars 模式下，将严格更小且可整除的周期以 fromPath=$.data.bars 连接到 distributionBars。",
            "确保 symbol、source config、execution subscriptions、dataSubscriptionSpec 与 universeSpec 一致。",
        ],
        "outputFields": [
            {"name": name, "type": "number|null"}
            for name in (
                "poc", "vah", "val", "profileHigh", "profileLow", "totalVolume", "pocVolume",
                "pocVolumeShare", "valueAreaVolume", "valueAreaWidth", "weightedMeanPrice",
                "weightedStdPrice", "upperVolumeShare", "lowerVolumeShare", "distanceToPoc",
                "distanceToVah", "distanceToVal",
            )
        ] + [
            {"name": "insideValueArea", "type": "boolean|null"},
            {"name": "profileReady", "type": "boolean"},
            {"name": "profileQuality", "type": "string"},
            {"name": "profileObservationCount", "type": "integer"},
            {"name": "distributionCoverageRatio", "type": "number|null"},
        ],
        "downstreamIntegrations": [
            {
                "targetNodeType": "decision.signal_rule_engine",
                "targetInputKey": "features",
                "suggestedInputAlias": "profile",
                "title": "Profile decision features",
                "titleZh": "分布决策特征",
                "description": "Connect the full feature_set envelope with fromPath=$ and reference exact scalar output names.",
                "descriptionZh": "使用 fromPath=$ 连接完整 feature_set，并引用精确的标量输出字段名。",
                "customizationSteps": [
                    "Require profileReady before using profile levels.",
                    "Treat profileQuality as an explicit OHLCV approximation diagnostic.",
                ],
                "customizationStepsZh": [
                    "使用分布价位前必须要求 profileReady。",
                    "将 profileQuality 作为明确的 OHLCV 近似质量诊断。",
                ],
            }
        ],
    }
}


def get_node_integration_guide(node_type: str) -> dict[str, Any] | None:
    """Return an isolated guide payload for a registered node type."""

    guide = NODE_INTEGRATION_GUIDES.get(str(node_type or "").strip())
    return deepcopy(guide) if guide is not None else None


__all__ = ["NODE_INTEGRATION_GUIDES", "get_node_integration_guide"]
