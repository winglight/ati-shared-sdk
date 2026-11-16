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
    "feature.row_merge": {
        "schemaVersion": "node_integration_guide.v1",
        "title": "Strict same-clock feature composition",
        "titleZh": "严格同钟特征合并",
        "summary": (
            "Merge two or more feature sets only when symbol, timestamp, row count, and row order are identical. "
            "Every input is aliased and every copied field is explicitly selected or renamed; mismatches and "
            "collisions fail closed instead of filling, dropping, or guessing."
        ),
        "summaryZh": (
            "仅在 symbol、timestamp、行数和行顺序完全一致时合并两组或更多 feature set。每个输入都有稳定别名，"
            "每个复制字段都必须显式选择或重命名；错位或冲突会直接失败，不做填充、丢行或猜测。"
        ),
        "upstreamSteps": [
            "Connect each same-clock feature_set to features with a stable unique toInputAlias.",
            "Make config.inputs aliases exactly match the connected edge aliases and choose one primaryInputAlias.",
            "Project only required fields and rename every collision explicitly; keep joinKeys=[symbol,timestamp], collisionPolicy=error, and missingRowPolicy=error.",
            "When the merged output feeds feature.state_machine directly or through feature.computation_transform, emit the complete canonical FeatureFrame: join keys symbol and timestamp plus exact, unaliased projections named timeframe, open, high, low, close, and volume.",
        ],
        "upstreamStepsZh": [
            "将每组同钟 feature_set 连接到 features，并为每条边设置稳定且唯一的 toInputAlias。",
            "config.inputs 的别名必须与已连接边完全一致，并选择一个 primaryInputAlias。",
            "只投影所需字段并显式重命名所有冲突；固定 joinKeys=[symbol,timestamp]、collisionPolicy=error、missingRowPolicy=error。",
            "当合并结果直接或经 feature.computation_transform 接入 feature.state_machine 时，必须输出完整规范 FeatureFrame：join key symbol、timestamp，以及名称完全一致且不重命名的 timeframe、open、high、low、close、volume。",
        ],
        "outputFields": [],
        "downstreamIntegrations": [
            {
                "targetNodeType": "feature.computation_transform",
                "targetInputKey": "features",
                "title": "Post-merge calculations",
                "titleZh": "合并后计算",
                "description": "Use the merged feature row as the single source namespace for cross-path formulas and registered indicators.",
                "descriptionZh": "将合并后的完整特征行作为跨路径公式和注册指标的唯一 source 命名空间。",
                "requiredTargetConfigVersion": "computation_transform.v1",
                "customizationSteps": [
                    "Reference upstream fields as source.<field> and declare an input alias before using input.<alias> in a formula.",
                    "Do not reconnect the pre-merge producers downstream along the same causal path.",
                ],
                "customizationStepsZh": [
                    "以上游字段 source.<field> 建立输入；公式使用 input.<alias> 前必须先声明该输入别名。",
                    "同一因果路径下，不要再把合并前的生产节点重复连接到下游。",
                ],
            }
        ],
    },
    "feature.computation_transform": {
        "schemaVersion": "node_integration_guide.v1",
        "title": "Post-merge registered computations",
        "titleZh": "合并后注册计算",
        "summary": (
            "Run the same registered-indicator and safe-formula engine used by Indicator Pack over one complete "
            "upstream feature row. Existing fields and the decision clock are preserved, and new outputs are appended."
        ),
        "summaryZh": (
            "在一组完整上游特征行上运行与 Indicator Pack 相同的注册指标和安全公式引擎；保留原字段与决策时钟，"
            "并追加新输出。"
        ),
        "upstreamSteps": [
            "Connect exactly one complete feature_set to features; use Row-Aligned Feature Merge first when the computation needs multiple producers.",
            "Bind upstream fields with source.<field>, same-node earlier outputs with feature.<alias>, and formulas with declared input.<alias> references.",
            "Use rolling_in_range_ratio for rolling acceptance ratios and preserve its requiredHistory contract.",
        ],
        "upstreamStepsZh": [
            "只连接一组完整 feature_set 到 features；计算依赖多个生产节点时，先使用 Row-Aligned Feature Merge。",
            "上游字段使用 source.<field>，同节点前序输出使用 feature.<alias>，公式仅引用已声明的 input.<alias>。",
            "滚动接受率使用 rolling_in_range_ratio，并保留其 requiredHistory 合同。",
        ],
        "outputFields": [],
        "downstreamIntegrations": [
            {
                "targetNodeType": "feature.state_machine",
                "targetInputKey": "features",
                "title": "Lifecycle input",
                "titleZh": "生命周期输入",
                "description": "Connect the full transformed feature_set so lifecycle rules can use both preserved fields and computed outputs.",
                "descriptionZh": "连接完整的变换后 feature_set，使生命周期规则同时使用保留字段与新增计算输出。",
                "customizationSteps": [
                    "Reference exact output aliases declared by the computation definitions.",
                    "Do not connect the transform's upstream producer to the state machine a second time.",
                ],
                "customizationStepsZh": [
                    "引用 computation 定义中声明的精确输出别名。",
                    "不要再把 transform 的上游生产节点重复连接到状态机。",
                ],
            }
        ],
    },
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
            "Connect one complete feature_set to features. Every input row must contain the canonical fields symbol, timestamp, timeframe, open, high, low, close, and volume; the output preserves them and appends exports.",
            "Decimal-string numeric fields from upstream nodes are valid numeric operands in state-machine comparisons, arithmetic, windows, assignments, and exports; reference the exact field directly and use JSON numeric constants.",
            "Use native JSON scalars for transition assignments: null, true, and false must never be quoted.",
        ],
        "upstreamStepsZh": [
            "将一组完整 feature_set 连接到 features。每行必须包含规范字段 symbol、timestamp、timeframe、open、high、low、close、volume；输出会保留这些字段并追加 exports。",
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
                    "If both long and short lifecycle machines use this causal row stream, chain them before the decision so the final row contains both exports; put both side-specific rules in this one group and never create parallel side-only groups under featureSetCombine.entry=all.",
                    "Use one unique toInputAlias for the state-machine edge and make anchorInput match it.",
                ],
                "customizationStepsZh": [
                    "引用上游保留字段和状态机 exports 的规则应放在同一个 featureSets 分组。",
                    "若同一因果行流同时包含多空生命周期状态机，应先串联状态机，使最终行包含两侧 exports；两侧方向规则放进同一个分组，禁止在 featureSetCombine.entry=all 下生成并行的方向专属分组。",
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
            "marketRegimeFilter.enabled=false disables this node's higher-timeframe entry-alignment check; omission/true preserves requireMtfAlignment. It does not bypass ADX, location, execution checks or exits, or synthesize a market-regime classifier.",
            "Connect the strategy decision output to decision using the full decision envelope ($).",
            "Connect genuinely different higher-timeframe feature_set producers to the same multi-connection features input.",
            "Use this generic scorer only when every connected feature set exposes its canonical trend vocabulary (trend, trendBias, bias, direction, or the documented generic HMA/EMA fields). A custom indicator pack or market-regime classifier is not automatically compatible merely because it is a feature_set.",
            "Do not add this node when the upstream signal rules already enforce the accepted higher-timeframe EMA, ADX, structure, regime, and entry-location conditions; a second generic scorer changes strategy semantics and can suppress valid entries.",
            "Do not model an edge as feature_set[]; array aggregation is a runtime concern expressed by allowMultiple.",
            "Inputs are graph edges. They are not fields under config and are not restored by a config template.",
        ],
        "upstreamStepsZh": [
            "marketRegimeFilter.enabled=false 仅关闭本节点的高周期入场趋势确认；省略或 true 保持 requireMtfAlignment。它不绕过 ADX、位置、执行检查或退出，也不自动创建市场状态分类器。",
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
                    "Edit the regime-derived rules in the Signal Rule Engine's single flattened featureSets group.",
                    "Every DSL v3 feature set must have exactly the anchor row count, timestamps, and symbol. If regime uses a higher timeframe, causally ASOF-join or broadcast its fields onto the entry rows; never feed raw higher-timeframe classifier/router rows as a second feature set.",
                    "When control.conditional_router plus decision.route_merge already selects the active branch, keep router output on routeContext/conditional edges and do not duplicate it as signal_rule_engine.features.",
                    "For a range strategy, replace directionalityState TREND with RANGE and remove directional UP/DOWN rules if they are not part of the strategy.",
                    "Use volatilityState or marketRegime to include or exclude high-volatility entries. UNKNOWN should normally remain blocked.",
                    "Keep at least one enabled entry or exit rule in the flattened feature-set group.",
                ],
                "customizationStepsZh": [
                    "在 Signal Rule Engine 的单个扁平 featureSets 分组中修改 regime 来源规则。",
                    "DSL v3 的每个 feature set 必须与 anchor 的行数、时间戳和 symbol 完全一致。若 regime 使用更高周期，必须先通过因果 ASOF join/broadcast 映射到入场行；禁止把原始高周期 classifier/router 行直接作为第二个 feature set。",
                    "若 control.conditional_router 与 decision.route_merge 已负责选择有效分支，router 输出只能用于 routeContext/条件边，不要重复接入 signal_rule_engine.features。",
                    "震荡策略可将 directionalityState 的 TREND 改为 RANGE；若策略不要求方向则移除 UP/DOWN 条件。",
                    "使用 volatilityState 或 marketRegime 控制高波动入场；通常应继续阻止 UNKNOWN。",
                    "扁平 feature-set 分组至少保留一条启用的入场或出场规则。",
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

# Extend the authoritative guide; do not introduce a parallel documentation path.
from ..strategy_semantics.registered_state_programs import registered_program_contract
NODE_INTEGRATION_GUIDES['feature.state_machine']['registeredPrograms'] = [registered_program_contract()]
NODE_INTEGRATION_GUIDES['feature.state_machine']['upstreamSteps'] += [
    'For a catalog registered program, select its exact programRef and config version, bind typed parameters and optional declared output aliases; do not mix DSL machines, expressions, stores, or transitions into that branch.',
    'The state-machine node owns partition clocks, incremental checkpoints and atomic restore; the registered pure reducer owns no persistence. Preserve the admitted startup history and resume checkpoints instead of resetting on each rolling input window.',
]
NODE_INTEGRATION_GUIDES['feature.state_machine']['upstreamStepsZh'] += [
    '使用目录注册程序时，选择精确 programRef 和配置版本，仅绑定类型化参数及可选声明输出别名；禁止在该分支混入 DSL machines、表达式、stores 或 transitions。',
    '状态机节点负责分区时钟、增量检查点和原子恢复；注册纯算法不负责持久化。保留已受理启动历史并续接检查点，不随每次滚动输入窗口重置。',
]

# Current-bar grouping uses the existing computation registry, not a source gate.
NODE_INTEGRATION_GUIDES['feature.state_machine']['upstreamSteps'] += [
    'For configured data-driven day/week pools, use period_extrema@2.0.0 on the current feature frame. Its auto clock prefers the input bar start, otherwise timestamp/end; explicitly configure timezone, day boundary and week start where relevant. periodGrouping records these assumptions and never claims provider identity or an exchange calendar. Ambiguous DST boundaries use the first occurrence; nonexistent boundaries shift forward by the timezone gap. No provider/calendar-authority binding is required. Do not substitute the previous closed HTF bar clock or change OHLC values. Existing period_extrema@1.0.0 remains the optional explicit-column contract.',
]
NODE_INTEGRATION_GUIDES['feature.state_machine']['upstreamStepsZh'] += [
    '需要按现有数据进行日/周分组时，在当前特征帧上使用 period_extrema@2.0.0。auto 优先取当前 bar.start，其次 timestamp/end；按需显式配置时区、日界线和周起始日。periodGrouping 明确记录这些分组假设，不声称来源身份或交易所日历，夏令时重复日界取首次出现，缺失日界按时区间隙向前平移；不要求 provider/calendar authority 绑定。不得用上一已闭高周期时钟代替当前 bar，也不修改 OHLC。period_extrema@1.0.0 保留为可选的显式字段合同。',
]

NODE_INTEGRATION_GUIDES['feature.state_machine']['upstreamSteps'] += [
    'session_extrema uses explicit bar start/end when present. Standard native market bars use opening timestamp; absent start follows timestamp and absent end uses that row\'s concrete fixed timeframe. This local session-clock adaptation does not rewrite input clocks or OHLC, add provider/calendar identity prerequisites, or replace another source\'s timeframe with the decision timeframe.',
]
NODE_INTEGRATION_GUIDES['feature.state_machine']['upstreamStepsZh'] += [
    'session_extrema 优先使用显式 bar start/end。标准原生行情 timestamp 表示开盘时刻；缺 start 时沿用 timestamp，缺 end 时按该行明确固定周期推导。仅适配 session 内部时钟，不重写输入时刻或 OHLC，不新增来源/日历身份门槛，也不拿决策周期替代其他源周期。',
]
