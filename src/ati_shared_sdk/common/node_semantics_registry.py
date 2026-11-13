"""Machine-checkable workflow node and spec-backed rule semantics coverage."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from ati_shared_sdk.common.ee_engine import SUPPORTED_EE_RULE_SEMANTICS
from ati_shared_sdk.common.risk_runtime import SUPPORTED_RUNTIME_RISK_RULE_TYPES


SemanticBacking = Literal["workflow_node", "spec_rule"]


@dataclass(frozen=True)
class RuleSemanticCoverage:
    rule_id: str
    surface: Literal["risk", "exit_engine"]
    backing: SemanticBacking
    node_type: str | None
    shared_semantics: str


@dataclass(frozen=True)
class WorkflowNodeSemanticCoverage:
    node_type: str
    surface: Literal["signal", "risk", "exit_engine", "execution"]
    shared_semantics: str


@dataclass(frozen=True)
class LegacyRuntimeRuleGap:
    rule_id: str
    source: str
    target_node_type: str
    target_rule_id: str
    shared_semantics: str
    notes: str
    spec_v2_blocking: bool = False


WORKFLOW_NODE_TYPES: frozenset[str] = frozenset(
    {
        "source.market_bars",
        "input.market_bars",
        "source.market_quote",
        "source.option_chain",
        "source.crypto_mark",
        "source.crypto_index",
        "source.crypto_funding",
        "source.option_greeks",
        "source.realtime_subscription",
        "source.account_positions",
        "source.position_context",
        "source.execution_feedback",
        "content.news_fetch",
        "analysis.news_sentiment",
        "analysis.market_regime",
        "selector.symbol_ranker",
        "feature.indicator_pack",
        "feature.row_merge",
        "feature.computation_transform",
        "feature.state_machine",
        "feature.asof_join",
        "feature.multi_asset_align",
        "feature.synthetic_spread",
        "feature.rolling_statistics",
        "feature.volume_profile",
        "decision.position_group_state_machine",
        "control.conditional_router",
        "decision.route_merge",
        "control.position_ownership_gate",
        "feature.market_regime_classifier",
        "decision.signal_rule_engine",
        "decision.agent_signal",
        "decision.coded_signal",
        "decision.ee_signal_engine",
        "exit.ee_rule",
        "risk.signal_guardrails",
        "risk.runtime_rule",
        "risk.trend_guardrails",
        "risk.volatility_range_gate",
        "strategy.trend_tracker",
        "execution.trade_signal_batch",
        "signal.trade_plan",
        "workflow.subflow",
    }
)

UNIMPLEMENTED_STATUS = "unimplemented"
DISABLED_STATUS = "disabled"
NOT_RECOMMENDED_STATUS = "not_recommended"

UNIMPLEMENTED_WORKFLOW_NODE_TYPES: frozenset[str] = frozenset(
    {
        "source.market_quote",
        "source.option_chain",
        "source.crypto_mark",
        "source.crypto_index",
        "source.crypto_funding",
        "source.option_greeks",
        "source.realtime_subscription",
        "source.account_positions",
        "content.news_fetch",
        "selector.symbol_ranker",
        "risk.signal_guardrails",
    }
)

DISABLED_WORKFLOW_NODE_TYPES: frozenset[str] = frozenset(
    {
        "input.market_bars",
        "analysis.news_sentiment",
        "analysis.market_regime",
        "decision.ee_signal_engine",
        "exit.ee_rule",
        "risk.runtime_rule",
        "strategy.trend_tracker",
    }
)

NOT_RECOMMENDED_WORKFLOW_NODE_TYPES: frozenset[str] = frozenset(
    {
        "decision.coded_signal",
        "workflow.subflow",
    }
)

UNIMPLEMENTED_RISK_SPEC_SETTINGS: frozenset[str] = frozenset(
    {
        "event_blackout_gate",
    }
)

UNIMPLEMENTED_EE_SPEC_SETTINGS: frozenset[str] = frozenset()

UNIMPLEMENTED_ORDER_SPEC_SETTINGS: frozenset[str] = frozenset(
    {
        "capabilities.brokerSupportsStopOrders",
        "capabilities.brokerSupportsTakeProfitOrders",
    }
)

UNIMPLEMENTED_SIMULATION_SPEC_SETTINGS: frozenset[str] = frozenset(
    {
        "simulation_template.shadow_live",
        "profiles[].dataSource.live_feed_shadow",
    }
)


BUSINESS_NODE_SEMANTICS: dict[str, WorkflowNodeSemanticCoverage] = {
    "control.conditional_router": WorkflowNodeSemanticCoverage(
        "control.conditional_router", "signal", "src/common/workflow_runtime/workflow_engine.py"
    ),
    "decision.route_merge": WorkflowNodeSemanticCoverage(
        "decision.route_merge", "signal", "src/common/workflow_runtime/workflow_engine.py"
    ),
    "control.position_ownership_gate": WorkflowNodeSemanticCoverage(
        "control.position_ownership_gate", "execution", "src/common/workflow_runtime/workflow_engine.py"
    ),
    "feature.state_machine": WorkflowNodeSemanticCoverage(
        "feature.state_machine", "signal", "ati_shared_sdk.common.strategy_semantics.state_machine"
    ),
    "feature.asof_join": WorkflowNodeSemanticCoverage(
        "feature.asof_join", "signal", "ati_shared_sdk.common.strategy_semantics.asof_join"
    ),
    "feature.multi_asset_align": WorkflowNodeSemanticCoverage(
        "feature.multi_asset_align",
        "signal",
        "ati_shared_sdk.common.strategy_semantics.multi_asset.causal_multi_asset_align",
    ),
    "feature.synthetic_spread": WorkflowNodeSemanticCoverage(
        "feature.synthetic_spread",
        "signal",
        "ati_shared_sdk.common.strategy_semantics.multi_asset.compute_synthetic_spread",
    ),
    "feature.rolling_statistics": WorkflowNodeSemanticCoverage(
        "feature.rolling_statistics",
        "signal",
        "ati_shared_sdk.common.strategy_semantics.multi_asset.compute_rolling_statistics",
    ),
    "feature.volume_profile": WorkflowNodeSemanticCoverage(
        "feature.volume_profile",
        "signal",
        "ati_shared_sdk.common.strategy_semantics.volume_profile",
    ),
    "decision.position_group_state_machine": WorkflowNodeSemanticCoverage(
        "decision.position_group_state_machine",
        "signal",
        "ati_shared_sdk.common.basket_oms.replay_basket_oms_lifecycle",
    ),
    "feature.market_regime_classifier": WorkflowNodeSemanticCoverage(
        "feature.market_regime_classifier",
        "signal",
        "ati_shared_sdk.common.strategy_semantics.market_regime",
    ),
    "decision.signal_rule_engine": WorkflowNodeSemanticCoverage(
        "decision.signal_rule_engine",
        "signal",
        "src/common/strategy_semantics/signal_rule_engine_dsl.py",
    ),
    "decision.agent_signal": WorkflowNodeSemanticCoverage(
        "decision.agent_signal",
        "signal",
        "configured local LLM provider with decision.agent_signal.v1 validation",
    ),
    "decision.coded_signal": WorkflowNodeSemanticCoverage(
        "decision.coded_signal",
        "signal",
        "workflow node sourceCode sandbox",
    ),
    "decision.ee_signal_engine": WorkflowNodeSemanticCoverage(
        "decision.ee_signal_engine",
        "signal",
        "workflow node evaluator",
    ),
    "strategy.trend_tracker": WorkflowNodeSemanticCoverage(
        "strategy.trend_tracker",
        "signal",
        "src/common/strategy_semantics/trendtracker.py",
    ),
    "risk.signal_guardrails": WorkflowNodeSemanticCoverage(
        "risk.signal_guardrails",
        "risk",
        "workflow node evaluator",
    ),
    "risk.trend_guardrails": WorkflowNodeSemanticCoverage(
        "risk.trend_guardrails",
        "risk",
        "src/risk/pre_entry.py",
    ),
    "risk.runtime_rule": WorkflowNodeSemanticCoverage(
        "risk.runtime_rule",
        "risk",
        "src/common/risk_runtime.py",
    ),
    "risk.volatility_range_gate": WorkflowNodeSemanticCoverage(
        "risk.volatility_range_gate",
        "risk",
        "src/common/strategy_semantics/volatility_range_gate.py",
    ),
    "exit.ee_rule": WorkflowNodeSemanticCoverage(
        "exit.ee_rule",
        "exit_engine",
        "src/common/ee_engine.py",
    ),
    "execution.trade_signal_batch": WorkflowNodeSemanticCoverage(
        "execution.trade_signal_batch",
        "execution",
        "workflow node evaluator",
    ),
    "signal.trade_plan": WorkflowNodeSemanticCoverage(
        "signal.trade_plan",
        "execution",
        "workflow node evaluator",
    ),
}


LEGACY_RUNTIME_RULE_GAPS: dict[str, LegacyRuntimeRuleGap] = {
    "strategy.guardrails.manual_lockout": LegacyRuntimeRuleGap(
        "strategy.guardrails.manual_lockout",
        "src/strategy/guardrails.py",
        "risk.runtime_rule",
        "global_halt",
        "src/common/strategy_semantics/live_guardrails.py",
        "Legacy manual lockout now delegates entry blocking to shared semantics, but the configuration source is still the strategy runner supervisor instead of a workflow node property.",
    ),
    "strategy.guardrails.intent_pause": LegacyRuntimeRuleGap(
        "strategy.guardrails.intent_pause",
        "src/strategy/guardrails.py",
        "risk.runtime_rule",
        "global_halt",
        "src/common/strategy_semantics/live_guardrails.py",
        "Legacy operator pause now delegates entry blocking to shared semantics, but the configuration source is still the strategy runner supervisor instead of a workflow node property.",
    ),
    "strategy.guardrails.cooldown_active": LegacyRuntimeRuleGap(
        "strategy.guardrails.cooldown_active",
        "src/strategy/guardrails.py",
        "risk.runtime_rule",
        "cooldown_after_order",
        "src/common/strategy_semantics/live_guardrails.py",
        "Legacy post-order cooldown now delegates entry blocking to shared semantics, but cooldown state is still maintained by the strategy runner supervisor.",
    ),
    "strategy.guardrails.outside_allowed_window": LegacyRuntimeRuleGap(
        "strategy.guardrails.outside_allowed_window",
        "src/strategy/guardrails.py",
        "risk.runtime_rule",
        "time_window_gate",
        "src/common/strategy_semantics/live_guardrails.py",
        "Legacy entry-session filtering now delegates to shared semantics, but its configuration source is still outside the workflow graph.",
    ),
    "strategy.guardrails.data_quality_red": LegacyRuntimeRuleGap(
        "strategy.guardrails.data_quality_red",
        "src/strategy/guardrails.py",
        "risk.runtime_rule",
        "market_data_freshness_gate",
        "src/common/strategy_semantics/live_guardrails.py",
        "Legacy data-quality color gating now delegates to shared semantics, but still needs an explicit workflow property mapping.",
    ),
    "strategy.guardrails.low_volatility": LegacyRuntimeRuleGap(
        "strategy.guardrails.low_volatility",
        "src/strategy/guardrails.py",
        "risk.volatility_range_gate",
        "volatility_range_gate",
        "src/common/strategy_semantics/live_guardrails.py",
        "Legacy scalar volatility blocking now delegates to shared semantics, but still needs a first-class workflow property mapping.",
    ),
    "strategy.guardrails.wide_spread": LegacyRuntimeRuleGap(
        "strategy.guardrails.wide_spread",
        "src/strategy/guardrails.py",
        "risk.runtime_rule",
        "slippage_guard",
        "src/common/strategy_semantics/live_guardrails.py",
        "Legacy spread gating now delegates to shared semantics, but still needs an explicit quote/slippage workflow property mapping.",
    ),
    "strategy.guardrails.thin_depth": LegacyRuntimeRuleGap(
        "strategy.guardrails.thin_depth",
        "src/strategy/guardrails.py",
        "risk.trend_guardrails",
        "trend_alignment_gate",
        "src/common/strategy_semantics/live_guardrails.py",
        "Legacy order-book depth gating now delegates to shared semantics, but still needs migration to a first-class liquidity or pre-entry workflow property.",
    ),
    "strategy.guardrails.adaptive_stop_loss": LegacyRuntimeRuleGap(
        "strategy.guardrails.adaptive_stop_loss",
        "src/strategy/guardrails.py",
        "exit.ee_rule",
        "hard_stop.atr_multiple",
        "src/common/ee_engine.py",
        "Legacy position-management stop exits are still generated by the strategy runner supervisor.",
    ),
    "strategy.guardrails.adaptive_take_profit": LegacyRuntimeRuleGap(
        "strategy.guardrails.adaptive_take_profit",
        "src/strategy/guardrails.py",
        "exit.ee_rule",
        "take_profit.rr",
        "src/common/ee_engine.py",
        "Legacy position-management take-profit exits are still generated by the strategy runner supervisor.",
    ),
    "strategy.guardrails.partial_take_profit": LegacyRuntimeRuleGap(
        "strategy.guardrails.partial_take_profit",
        "src/strategy/guardrails.py",
        "exit.ee_rule",
        "partial_take_profit.rr_ladder",
        "src/common/ee_engine.py",
        "Legacy partial take-profit exits are still generated by the strategy runner supervisor.",
    ),
    "strategy.guardrails.time_stop": LegacyRuntimeRuleGap(
        "strategy.guardrails.time_stop",
        "src/strategy/guardrails.py",
        "exit.ee_rule",
        "time_stop.not_profitable",
        "src/common/ee_engine.py",
        "Legacy max-hold exits are still generated by the strategy runner supervisor.",
    ),
    "strategy.guardrails.no_progress": LegacyRuntimeRuleGap(
        "strategy.guardrails.no_progress",
        "src/strategy/guardrails.py",
        "exit.ee_rule",
        "time_stop.not_profitable",
        "src/common/ee_engine.py",
        "Legacy no-progress exits are still generated by the strategy runner supervisor.",
    ),
    "strategy.orders_client.exit_cooldown_active": LegacyRuntimeRuleGap(
        "strategy.orders_client.exit_cooldown_active",
        "src/strategy/orders_client.py",
        "risk.runtime_rule",
        "cooldown_after_order",
        "src/common/risk_runtime.py",
        "Legacy exit-intent cooldown memory decisions now delegate to shared runtime risk semantics, but the live state source and Redis atomic acquisition still live in the strategy order client.",
    ),
}


SIGNAL_RULE_ENGINE_DSL_OPERATORS: dict[str, str] = {
    "gt": "left > right",
    "gte": "left >= right",
    "lt": "left < right",
    "lte": "left <= right",
    "eq": "left == right",
    "neq": "left != right",
    "crosses_above": "left crosses from <= right to > right",
    "crosses_below": "left crosses from >= right to < right",
    "rising": "left is greater than its lookback value",
    "falling": "left is less than its lookback value",
    "is_true": "left is truthy",
    "is_false": "left is falsey",
}


RISK_RULE_SEMANTICS: dict[str, RuleSemanticCoverage] = {
    "trend_alignment_gate": RuleSemanticCoverage("trend_alignment_gate", "risk", "workflow_node", "risk.trend_guardrails", "src/risk/pre_entry.py"),
    "entry_location_gate": RuleSemanticCoverage("entry_location_gate", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "regime_filter_gate": RuleSemanticCoverage("regime_filter_gate", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "market_data_freshness_gate": RuleSemanticCoverage("market_data_freshness_gate", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "time_window_gate": RuleSemanticCoverage("time_window_gate", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "no_overnight_positions": RuleSemanticCoverage("no_overnight_positions", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "market_close_protection": RuleSemanticCoverage("market_close_protection", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "daily_trade_limit": RuleSemanticCoverage("daily_trade_limit", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "loss_streak_gate": RuleSemanticCoverage("loss_streak_gate", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "event_blackout_gate": RuleSemanticCoverage("event_blackout_gate", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "max_order_quantity": RuleSemanticCoverage("max_order_quantity", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "max_notional": RuleSemanticCoverage("max_notional", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "max_risk_per_trade": RuleSemanticCoverage("max_risk_per_trade", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "slippage_guard": RuleSemanticCoverage("slippage_guard", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "stale_quote_reject": RuleSemanticCoverage("stale_quote_reject", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "limit_price_band": RuleSemanticCoverage("limit_price_band", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "duplicate_order_guard": RuleSemanticCoverage("duplicate_order_guard", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "cooldown_after_order": RuleSemanticCoverage("cooldown_after_order", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "max_open_positions": RuleSemanticCoverage("max_open_positions", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "max_symbol_position": RuleSemanticCoverage("max_symbol_position", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "max_unrealized_loss": RuleSemanticCoverage("max_unrealized_loss", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "max_position_age": RuleSemanticCoverage("max_position_age", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "reduce_on_risk_score": RuleSemanticCoverage("reduce_on_risk_score", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "daily_max_loss": RuleSemanticCoverage("daily_max_loss", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "max_drawdown": RuleSemanticCoverage("max_drawdown", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "max_margin_usage": RuleSemanticCoverage("max_margin_usage", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "global_halt": RuleSemanticCoverage("global_halt", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
    "loss_streak_days": RuleSemanticCoverage("loss_streak_days", "risk", "workflow_node", "risk.runtime_rule", "src/common/risk_runtime.py"),
}


EE_RULE_SEMANTICS: dict[str, RuleSemanticCoverage] = {
    "source_execution.pine_atr_bracket.v1": RuleSemanticCoverage(
        "source_execution.pine_atr_bracket.v1", "exit_engine", "workflow_node",
        "exit.ee_rule", "src/common/source_execution_contract.py"),
    "hard_stop.fixed_points": RuleSemanticCoverage("hard_stop.fixed_points", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "hard_stop.percent": RuleSemanticCoverage("hard_stop.percent", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "hard_stop.atr_multiple": RuleSemanticCoverage("hard_stop.atr_multiple", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "max_unrealized_loss.points": RuleSemanticCoverage("max_unrealized_loss.points", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "time_stop.not_profitable": RuleSemanticCoverage("time_stop.not_profitable", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "stale_data.freeze_or_exit": RuleSemanticCoverage("stale_data.freeze_or_exit", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "take_profit.rr": RuleSemanticCoverage("take_profit.rr", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "take_profit.percent": RuleSemanticCoverage("take_profit.percent", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "partial_take_profit.rr_ladder": RuleSemanticCoverage("partial_take_profit.rr_ladder", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "break_even.after_rr": RuleSemanticCoverage("break_even.after_rr", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "trailing_stop.atr": RuleSemanticCoverage("trailing_stop.atr", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "profit_giveback.percent": RuleSemanticCoverage("profit_giveback.percent", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "reverse_signal.reduce_then_close": RuleSemanticCoverage("reverse_signal.reduce_then_close", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "trend_invalidation.close_confirmed": RuleSemanticCoverage("trend_invalidation.close_confirmed", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
    "emergency_exit.engine_or_order_error": RuleSemanticCoverage("emergency_exit.engine_or_order_error", "exit_engine", "workflow_node", "exit.ee_rule", "src/common/ee_engine.py"),
}

# Runtime evaluators are the authoritative executable registries. Keep the
# semantic coverage map synchronized by construction so adding a supported
# rule cannot leave validators, prompts, or node coverage checks behind.
RISK_RULE_SEMANTICS.update(
    {
        rule_id: RuleSemanticCoverage(
            rule_id,
            "risk",
            "workflow_node",
            "risk.runtime_rule",
            "src/common/risk_runtime.py",
        )
        for rule_id in sorted(SUPPORTED_RUNTIME_RISK_RULE_TYPES)
        if rule_id not in RISK_RULE_SEMANTICS
    }
)
EE_RULE_SEMANTICS.update(
    {
        rule_id: RuleSemanticCoverage(
            rule_id,
            "exit_engine",
            "workflow_node",
            "exit.ee_rule",
            "src/common/ee_engine.py",
        )
        for rule_id in sorted(SUPPORTED_EE_RULE_SEMANTICS)
        if rule_id not in EE_RULE_SEMANTICS
    }
)


def workflow_node_backed_rules() -> dict[str, RuleSemanticCoverage]:
    return {
        rule_id: coverage
        for rule_id, coverage in {**RISK_RULE_SEMANTICS, **EE_RULE_SEMANTICS}.items()
        if coverage.backing == "workflow_node"
    }


# Adapter requirements describe inputs, not a second implementation of nodes.
# Unclassified nodes deliberately require an unavailable capability until their
# context contract and causal batch behavior have been verified.
WORKFLOW_NODE_REPLAY_REQUIREMENTS: dict[str, frozenset[str]] = {
    node: frozenset({"unclassified_context"}) for node in WORKFLOW_NODE_TYPES
}
WORKFLOW_NODE_REPLAY_REQUIREMENTS.update({
    node: frozenset({"causal_single_asset_bars"}) for node in (
        "source.market_bars", "input.market_bars", "feature.indicator_pack",
        "feature.computation_transform", "feature.state_machine",
        "decision.signal_rule_engine", "execution.trade_signal_batch",
    )
})

WORKFLOW_NODE_REPLAY_REQUIREMENTS["source.execution_feedback"] = frozenset({
    "scoped_applied_entry_feedback_next_bar",
})

