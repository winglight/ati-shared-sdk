"""Shared Strategy Theory taxonomy and compact Prompt Profile registry.

This module is the single authority used by Strategy Audit, Research Idea, and
Agent Dialog.  Profiles are deliberately small deltas: operation-level prompt
rules and selected node contracts are composed elsewhere.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Final, Literal, Mapping, Sequence


STRATEGY_PROMPT_PROFILE_SCHEMA_VERSION: Final = "strategy-prompt-profile.v1"

STRATEGY_MECHANISMS: Final[tuple[str, ...]] = (
    "TREND_MOMENTUM",
    "MEAN_REVERSION",
    "BREAKOUT_VOLATILITY_EXPANSION",
    "CARRY_TERM_STRUCTURE",
    "VOLATILITY_RISK_PREMIUM",
    "CROSS_SECTIONAL_RELATIVE_VALUE",
    "SEASONAL_SESSION",
    "EVENT_DRIVEN",
    "MICROSTRUCTURE_ORDER_FLOW",
    "STATISTICAL_ML",
    "COMPOSITE_UNCLEAR",
)

StrategyMechanism = Literal[
    "TREND_MOMENTUM",
    "MEAN_REVERSION",
    "BREAKOUT_VOLATILITY_EXPANSION",
    "CARRY_TERM_STRUCTURE",
    "VOLATILITY_RISK_PREMIUM",
    "CROSS_SECTIONAL_RELATIVE_VALUE",
    "SEASONAL_SESSION",
    "EVENT_DRIVEN",
    "MICROSTRUCTURE_ORDER_FLOW",
    "STATISTICAL_ML",
    "COMPOSITE_UNCLEAR",
]

STRATEGY_MECHANISM_KEYWORDS: Final[Mapping[str, tuple[str, ...]]] = {
    "TREND_MOMENTUM": ("trend", "momentum", "ema", "sma", "moving average", "adx", "趋势", "动量"),
    "MEAN_REVERSION": ("mean reversion", "oversold", "overbought", "rsi", "z-score", "zscore", "bollinger", "回归", "超买", "超卖"),
    "BREAKOUT_VOLATILITY_EXPANSION": ("breakout", "break down", "donchian", "range high", "range low", "compression", "突破", "波动扩张"),
    "CARRY_TERM_STRUCTURE": ("carry", "basis", "roll yield", "funding rate", "term structure", "期限结构"),
    "VOLATILITY_RISK_PREMIUM": ("implied volatility", "realized volatility", "skew", "variance risk", "波动率风险溢价"),
    "CROSS_SECTIONAL_RELATIVE_VALUE": ("relative value", "pairs", "spread", "rank", "cross-sectional", "相对价值", "配对"),
    "SEASONAL_SESSION": ("session", "opening", "close auction", "day of week", "seasonal", "时段", "季节"),
    "EVENT_DRIVEN": ("earnings", "economic release", "news", "event", "财报", "事件"),
    "MICROSTRUCTURE_ORDER_FLOW": ("order flow", "imbalance", "bid ask", "spread", "volume delta", "订单流", "盘口"),
    "STATISTICAL_ML": ("machine learning", "model score", "regression", "classifier", "neural", "机器学习", "回归"),
    "COMPOSITE_UNCLEAR": (),
}

STRATEGY_MECHANISM_NARRATIVES: Final[Mapping[str, str]] = {
    "TREND_MOMENTUM": "The rules hypothesize that price and information flows persist over the stated horizon.",
    "MEAN_REVERSION": "The rules hypothesize that a temporary displacement from an anchor will revert.",
    "BREAKOUT_VOLATILITY_EXPANSION": "The rules hypothesize that boundary breaks initiate price discovery and volatility expansion.",
    "CARRY_TERM_STRUCTURE": "The rules hypothesize that financing, basis, or curve structure provides a persistent holding return.",
    "VOLATILITY_RISK_PREMIUM": "The rules hypothesize a systematic difference between priced and realized volatility risk.",
    "CROSS_SECTIONAL_RELATIVE_VALUE": "The rules hypothesize that relative mispricing within a defined universe converges or persists predictably.",
    "SEASONAL_SESSION": "The rules hypothesize that repeated institutional or session flows create a time-dependent pattern.",
    "EVENT_DRIVEN": "The rules hypothesize that information from a defined event is incorporated with a measurable delay or overreaction.",
    "MICROSTRUCTURE_ORDER_FLOW": "The rules hypothesize that short-horizon supply, demand, inventory, or liquidity imbalance affects the price path.",
    "STATISTICAL_ML": "The rules hypothesize that a multivariate conditional relationship remains stable under strict time-ordered validation.",
    "COMPOSITE_UNCLEAR": "No single testable market mechanism can yet be assigned from the submitted definition.",
}


@dataclass(frozen=True)
class StrategyPromptProfile:
    profile_id: str
    primary_mechanisms: tuple[str, ...]
    hypothesis_shape: str
    semantic_focus: tuple[str, ...]
    clock_and_state_rules: tuple[str, ...]
    capability_families: tuple[str, ...]
    forbidden_substitutions: tuple[str, ...]
    risk_template_candidates: tuple[str, ...]
    ee_template_candidates: tuple[str, ...]
    order_template_candidates: tuple[str, ...]

    def to_contract(self) -> dict[str, object]:
        value = asdict(self)
        value["schemaVersion"] = STRATEGY_PROMPT_PROFILE_SCHEMA_VERSION
        value["profileId"] = value.pop("profile_id")
        value["primaryMechanisms"] = list(value.pop("primary_mechanisms"))
        value["hypothesisShape"] = value.pop("hypothesis_shape")
        value["semanticFocus"] = list(value.pop("semantic_focus"))
        value["clockAndStateRules"] = list(value.pop("clock_and_state_rules"))
        value["capabilityFamilies"] = list(value.pop("capability_families"))
        value["forbiddenSubstitutions"] = list(value.pop("forbidden_substitutions"))
        value["runtimeTemplateCandidates"] = {
            "risk": list(value.pop("risk_template_candidates")),
            "ee": list(value.pop("ee_template_candidates")),
            "order": list(value.pop("order_template_candidates")),
        }
        return value


def _profile(
    mechanism: str,
    slug: str,
    shape: str,
    focus: Sequence[str],
    clock: Sequence[str],
    capabilities: Sequence[str],
    forbidden: Sequence[str],
    risk: Sequence[str],
    ee: Sequence[str],
    order: Sequence[str],
) -> StrategyPromptProfile:
    return StrategyPromptProfile(
        profile_id=f"prompt_profile.{slug}.v1",
        primary_mechanisms=(mechanism,),
        hypothesis_shape=shape,
        semantic_focus=tuple(focus),
        clock_and_state_rules=tuple(clock),
        capability_families=tuple(capabilities),
        forbidden_substitutions=tuple(forbidden),
        risk_template_candidates=tuple(risk),
        ee_template_candidates=tuple(ee),
        order_template_candidates=tuple(order),
    )


STRATEGY_PROMPT_PROFILE_REGISTRY: Final[Mapping[str, StrategyPromptProfile]] = {
    item.primary_mechanisms[0]: item
    for item in (
        _profile("TREND_MOMENTUM", "trend_momentum", "continuation_after_directional_confirmation", ("direction", "continuation", "pullback or break", "trend invalidation"), ("slope and trigger must be causal on the decision clock",), ("registered_indicator", "formula", "ordered_lifecycle"), ("do not replace a source trigger with a generic moving-average cross",), ("risk_template.balanced_intraday", "risk_template.minimal_guardrails"), ("ee_template.intraday_trend_atr_trailing", "ee_template.atr_rr"), ("order_template.market", "order_template.marketable_limit")),
        _profile("MEAN_REVERSION", "mean_reversion", "anchor_displacement_then_reversion", ("authoritative anchor", "deviation", "re-entry or rejection", "bounded horizon"), ("anchor and trigger must share the declared decision clock",), ("registered_indicator", "formula", "ordered_lifecycle"), ("do not reinterpret an anchor as a trend trigger",), ("risk_template.conservative_intraday", "risk_template.minimal_guardrails"), ("ee_template.mean_reversion_time_stop", "ee_template.atr_rr"), ("order_template.marketable_limit", "order_template.market")),
        _profile("BREAKOUT_VOLATILITY_EXPANSION", "breakout_volatility", "compression_boundary_then_confirmed_break", ("boundary", "compression", "confirmed break", "false-break invalidation"), ("the boundary must be frozen before the break is evaluated",), ("registered_indicator", "formula", "ordered_lifecycle"), ("do not substitute an unconfirmed touch for the source breakout",), ("risk_template.balanced_intraday", "risk_template.minimal_guardrails"), ("ee_template.breakout_partial_profit", "ee_template.atr_rr"), ("order_template.market", "order_template.marketable_limit")),
        _profile("CARRY_TERM_STRUCTURE", "carry_term_structure", "curve_or_basis_holding_return", ("curve alignment", "basis", "holding horizon", "roll timing"), ("all legs must use causally aligned observations",), ("formula", "multi_asset_alignment"), ("do not turn carry into directional momentum",), ("risk_template.minimal_guardrails",), ("ee_template.atr_rr",), ("order_template.marketable_limit",)),
        _profile("VOLATILITY_RISK_PREMIUM", "volatility_risk_premium", "priced_vs_realized_volatility", ("IV/RV", "skew", "expiry clock", "tail risk"), ("option and underlying clocks must be causally aligned",), ("formula", "multi_asset_alignment"), ("do not claim support without executable option data and asset capability",), ("risk_template.minimal_guardrails",), ("ee_template.atr_rr",), ("order_template.marketable_limit",)),
        _profile("CROSS_SECTIONAL_RELATIVE_VALUE", "relative_value", "relative_mispricing_then_convergence", ("alignment", "spread or residual", "rank", "convergence"), ("all symbols must be row-aligned before computation",), ("formula", "multi_asset_alignment", "ordered_lifecycle"), ("do not compute relative features from unaligned rows",), ("risk_template.minimal_guardrails", "risk_template.balanced_intraday"), ("ee_template.mean_reversion_time_stop", "ee_template.atr_rr"), ("order_template.marketable_limit",)),
        _profile("SEASONAL_SESSION", "seasonal_session", "calendar_conditioned_response", ("exchange calendar", "timezone", "DST", "session boundary"), ("session calculations must use the declared exchange timezone",), ("registered_indicator", "formula"), ("do not use host-local time as exchange time",), ("risk_template.conservative_intraday",), ("ee_template.fixed_rr", "ee_template.mean_reversion_time_stop"), ("order_template.marketable_limit",)),
        _profile("EVENT_DRIVEN", "event_driven", "timestamped_information_surprise", ("authoritative timestamp", "surprise", "reaction horizon", "leakage prevention"), ("event availability must precede the decision timestamp",), ("formula", "ordered_lifecycle"), ("do not invent an event feed or use future publication data",), ("risk_template.conservative_intraday",), ("ee_template.news_event_emergency",), ("order_template.market",)),
        _profile("MICROSTRUCTURE_ORDER_FLOW", "microstructure_order_flow", "short_horizon_liquidity_imbalance", ("data availability", "latency", "imbalance", "short horizon"), ("quote/trade features must share an explicit event clock",), ("formula", "ordered_lifecycle"), ("do not infer order flow from unavailable bar-only data",), ("risk_template.balanced_intraday",), ("ee_template.scalping_fixed_rr",), ("order_template.marketable_limit",)),
        _profile("STATISTICAL_ML", "statistical_ml", "time_ordered_conditional_prediction", ("feature provenance", "inference clock", "OOS boundary", "model version"), ("training observations and target outcomes must precede live inference",), ("formula", "multi_asset_alignment"), ("do not materialize an unregistered model from prose",), ("risk_template.minimal_guardrails",), ("ee_template.atr_rr",), ("order_template.marketable_limit",)),
        _profile("COMPOSITE_UNCLEAR", "composite_exact_entry", "confirmed_entry_only", ("preserve confirmed entry", "disclose ambiguity"), ("every entry dependency must declare its decision clock",), ("registered_indicator", "formula", "ordered_lifecycle"), ("do not invent a mechanism or replacement entry signal",), ("risk_template.minimal_guardrails",), ("ee_template.atr_rr",), ("order_template.market",)),
    )
}


def get_strategy_prompt_profile(mechanism: str) -> StrategyPromptProfile:
    return STRATEGY_PROMPT_PROFILE_REGISTRY.get(
        str(mechanism or "").strip().upper(),
        STRATEGY_PROMPT_PROFILE_REGISTRY["COMPOSITE_UNCLEAR"],
    )


def strategy_prompt_profile_registry_digest() -> str:
    payload = {
        mechanism: profile.to_contract()
        for mechanism, profile in sorted(STRATEGY_PROMPT_PROFILE_REGISTRY.items())
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


__all__ = [
    "STRATEGY_MECHANISMS",
    "STRATEGY_MECHANISM_KEYWORDS",
    "STRATEGY_MECHANISM_NARRATIVES",
    "STRATEGY_PROMPT_PROFILE_REGISTRY",
    "STRATEGY_PROMPT_PROFILE_SCHEMA_VERSION",
    "StrategyMechanism",
    "StrategyPromptProfile",
    "get_strategy_prompt_profile",
    "strategy_prompt_profile_registry_digest",
]
