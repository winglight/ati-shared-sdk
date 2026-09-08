"""Pydantic schemas used by the Strategy Studio service."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from ati_shared_sdk.common.schemas import (
    StrategySpecCompatibilityReport,
    StrategySpecDocument,
    StrategySpecRuntimeProfile,
    RuntimeSemanticsSpec,
    build_subscription_item_id,
)

STRATEGY_STUDIO_SPEC_TEMPLATE_ID = "stage_graph_spec"
_LEGACY_STRATEGY_STUDIO_TEMPLATE_IDS = {"strategy_studio_signal"}


def normalize_strategy_studio_template_id(value: str | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return text
    if text in _LEGACY_STRATEGY_STUDIO_TEMPLATE_IDS:
        return STRATEGY_STUDIO_SPEC_TEMPLATE_ID
    return text


def normalize_workflow_edge_from_path(value: Any) -> str:
    text = str(value or "$").strip() or "$"
    if text == "data":
        return "$.data"
    if text == ".data":
        return "$.data"
    if text == "$.rows":
        return "$.data.rows"
    if text == "$.bars":
        return "$.data.bars"
    return text


_NODE_OUTPUT_CONTRACT_LIBRARY: dict[str, dict[str, Any]] = {
    "market_bars": {
        "objectType": "market_bars",
        "envelopePath": "$",
        "primaryFromPath": "$.data.bars",
        "compatibleFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"],
        "summary": "Bars nodes emit a standard envelope and downstream bars consumers should normally read `$.data.bars`.",
    },
    "market_snapshot": {
        "objectType": "market_snapshot",
        "envelopePath": "$",
        "primaryFromPath": "$.data",
        "compatibleFromPaths": ["$.data", "$"],
        "summary": "Snapshot-style source nodes should usually connect via `$.data`.",
    },
    "position_context": {
        "objectType": "position_context",
        "envelopePath": "$",
        "primaryFromPath": "$",
        "compatibleFromPaths": ["$", "$.data"],
        "summary": "Canonical execution-ledger position state including optional route ownership metadata.",
    },
    "route_context": {
        "objectType": "route_context",
        "envelopePath": "$",
        "primaryFromPath": "$",
        "compatibleFromPaths": ["$", "$.data", "$.data.context"],
        "conditionPaths": {
            "$.data.mode": "string",
            "$.data.candidateRouteKey": "string",
            "$.data.effectiveRouteKey": "string",
            "$.data.positionOwnerRouteKey": "string_or_null",
            "$.data.routeChanged": "boolean",
            "$.data.entryAllowed": "boolean",
            "$.data.managePosition": "boolean",
        },
        "summary": "Conditional router output containing candidate/effective route keys and routed context.",
    },
    "content_bundle": {
        "objectType": "content_bundle",
        "envelopePath": "$",
        "primaryFromPath": "$.data",
        "compatibleFromPaths": ["$.data", "$"],
        "summary": "Content bundles should usually connect via `$.data`.",
    },
    "feature_set": {
        "objectType": "feature_set",
        "envelopePath": "$",
        "primaryFromPath": "$",
        "compatibleFromPaths": ["$", "$.data"],
        "summary": "Feature nodes should normally pass the full envelope so downstream nodes keep both `data` and artifacts.",
    },
    "analysis_result": {
        "objectType": "analysis_result",
        "envelopePath": "$",
        "primaryFromPath": "$",
        "compatibleFromPaths": ["$", "$.data"],
        "summary": "Analysis nodes should normally pass the full envelope.",
    },
    "selection_result": {
        "objectType": "selection_result",
        "envelopePath": "$",
        "primaryFromPath": "$",
        "compatibleFromPaths": ["$", "$.data"],
        "summary": "Selection nodes should normally pass the full envelope.",
    },
    "decision_result": {
        "objectType": "decision_result",
        "envelopePath": "$",
        "primaryFromPath": "$",
        "compatibleFromPaths": ["$", "$.data"],
        "summary": "Decision nodes should normally pass the full envelope; legacy `$.data` is still accepted by runtime consumers.",
    },
    "exit_decision": {
        "objectType": "exit_decision",
        "envelopePath": "$",
        "primaryFromPath": "$",
        "compatibleFromPaths": ["$", "$.data"],
        "summary": "Exit decision nodes should normally pass the full envelope so downstream execution planning keeps action, source, and safety metadata together.",
    },
    "trade_signal_batch": {
        "objectType": "trade_signal_batch",
        "envelopePath": "$",
        "primaryFromPath": "$",
        "compatibleFromPaths": ["$", "$.data"],
        "summary": "Trade signal batches should normally pass the full envelope. `signals` may retain analysis history, while runtime consumers should read `runtimeSignals`/`latestSignal` for current-run emissions.",
    },
    "trade_signal": {
        "objectType": "trade_signal",
        "envelopePath": "$",
        "primaryFromPath": "$",
        "compatibleFromPaths": ["$", "$.data"],
        "summary": "Signal-style strategy/output nodes should normally pass the full envelope; `latestSignal` is the canonical current-run signal when present.",
    },
    "generic_object": {
        "objectType": "generic_object",
        "envelopePath": "$",
        "primaryFromPath": "$",
        "compatibleFromPaths": ["$"],
        "summary": "Generic nodes should pass the full object unless the node documentation specifies a narrower child path.",
    },
}

_NODE_OUTPUT_CONTRACT_BY_TYPE: dict[str, str] = {
    "input.market_bars": "market_bars",
    "source.market_bars": "market_bars",
    "source.market_quote": "market_snapshot",
    "source.option_chain": "market_snapshot",
    "source.crypto_mark": "market_snapshot",
    "source.crypto_index": "market_snapshot",
    "source.crypto_funding": "market_snapshot",
    "source.option_greeks": "market_snapshot",
    "source.realtime_subscription": "market_snapshot",
    "source.account_positions": "market_snapshot",
    "source.position_context": "position_context",
    "content.news_fetch": "content_bundle",
    "analysis.news_sentiment": "analysis_result",
    "analysis.market_regime": "analysis_result",
    "selector.symbol_ranker": "selection_result",
    "feature.indicator_pack": "feature_set",
    "feature.row_merge": "feature_set",
    "feature.computation_transform": "feature_set",
    "feature.state_machine": "feature_set",
    "feature.asof_join": "feature_set",
    "feature.multi_asset_align": "feature_set",
    "feature.synthetic_spread": "feature_set",
    "feature.rolling_statistics": "feature_set",
    "feature.volume_profile": "feature_set",
    "decision.position_group_state_machine": "position_group_state",
    "feature.market_regime_classifier": "feature_set",
    "decision.signal_rule_engine": "decision_result",
    "decision.agent_signal": "decision_result",
    "decision.ml_signal_score": "decision_result",
    "decision.ml_target_position": "decision_result",
    "decision.coded_signal": "decision_result",
    "control.conditional_router": "route_context",
    "decision.route_merge": "decision_result",
    "control.position_ownership_gate": "decision_result",
    "decision.ee_signal_engine": "decision_result",
    "exit.ee_rule": "exit_decision",
    "risk.signal_guardrails": "decision_result",
    "risk.trend_guardrails": "decision_result",
    "risk.runtime_rule": "decision_result",
    "risk.volatility_range_gate": "decision_result",
    "execution.trade_signal_batch": "trade_signal_batch",
    "strategy.trend_tracker": "decision_result",
    "signal.trade_plan": "trade_signal",
    "workflow.subflow": "generic_object",
}

_NODE_INPUT_CONTRACTS_BY_TYPE: dict[str, dict[str, dict[str, Any]]] = {
    "control.conditional_router": {
        "context": {
            "expectedObjectTypes": ["feature_set", "analysis_result", "generic_object", "market_snapshot"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Generic causal context evaluated by configured route conditions.",
        },
        "position": {
            "expectedObjectTypes": ["position_context"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Optional authoritative position state used to pin the effective route to its owner.",
        },
    },
    "decision.route_merge": {
        "decisions": {
            "expectedObjectTypes": ["decision_result"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "allowMultiple": True,
            "maxConnections": 64,
            "summary": "Aliased decision outputs from conditionally selected routes.",
        },
        "routeContext": {
            "expectedObjectTypes": ["route_context"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Router output selecting the single effective route.",
        },
    },
    "control.position_ownership_gate": {
        "decision": {
            "expectedObjectTypes": ["decision_result"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Merged route decision to validate before publication.",
        },
        "position": {
            "expectedObjectTypes": ["position_context"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Authoritative position and owner route state.",
        },
        "routeContext": {
            "expectedObjectTypes": ["route_context"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Candidate and effective route state used for entry validation.",
        },
    },
    "analysis.news_sentiment": {
        "content": {
            "expectedObjectTypes": ["content_bundle"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "News sentiment consumes content bundles; prefer `$.data` from content sources.",
        }
    },
    "analysis.market_regime": {
        "bars": {
            "expectedObjectTypes": ["market_bars"],
            "preferredFromPaths": ["$.data.bars"],
            "acceptedFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"],
            "summary": "Market regime reads bars input; prefer `$.data.bars` from bars sources.",
        },
        "content": {
            "expectedObjectTypes": ["content_bundle"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "Optional content input should usually use `$.data`.",
        },
    },
    "selector.symbol_ranker": {
        "features": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Rankers should normally receive the full feature envelope.",
        },
        "analysis": {
            "expectedObjectTypes": ["analysis_result"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Rankers should normally receive the full analysis envelope.",
        },
    },
    "feature.indicator_pack": {
        "bars": {
            "expectedObjectTypes": ["market_bars"],
            "preferredFromPaths": ["$.data.bars"],
            "acceptedFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"],
            "summary": "Indicator pack reads bars arrays; prefer `$.data.bars`.",
        }
    },
    "feature.state_machine": {
        "features": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "State machines consume complete feature envelopes to preserve bars and feature rows.",
        }
    },
    "feature.row_merge": {
        "features": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "allowMultiple": True,
            "maxConnections": 16,
            "summary": "Two or more exactly row-aligned decision-clock feature sets with stable toInputAlias values.",
        }
    },
    "feature.computation_transform": {
        "features": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "One row-aligned feature set whose fields are available through source.* computation references.",
        }
    },
    "feature.asof_join": {
        "primary": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "The primary timeframe feature envelope defines output row cardinality.",
        },
        "contextFeatures": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "allowMultiple": True,
            "maxConnections": 10,
            "summary": "One or more closed higher-timeframe feature envelopes joined causally backward.",
        },
    },
    "feature.multi_asset_align": {
        "frames": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "allowMultiple": True,
            "maxConnections": 16,
            "summary": "Two or more asset feature frames, each routed by a stable toInputAlias.",
        },
    },
    "feature.synthetic_spread": {
        "aligned": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Causally aligned multi-asset rows.",
        },
    },
    "feature.rolling_statistics": {
        "features": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Feature rows containing a Decimal value field such as spreadDecimal.",
        },
    },
    "feature.volume_profile": {
        "anchorBars": {
            "expectedObjectTypes": ["market_bars"],
            "preferredFromPaths": ["$.data.bars"],
            "acceptedFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"],
            "summary": "Anchor bars define output cardinality and the decision clock.",
        },
        "distributionBars": {
            "expectedObjectTypes": ["market_bars"],
            "preferredFromPaths": ["$.data.bars"],
            "acceptedFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"],
            "summary": "Optional strictly lower-timeframe closed bars used only in distribution_bars mode.",
        },
    },
    "decision.position_group_state_machine": {
        "strategyIntent": {
            "expectedObjectTypes": ["generic_object"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "A coordinated StrategyIntentV2 payload.",
        },
        "orderIntents": {
            "expectedObjectTypes": ["generic_object"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "The complete stable-leg OrderIntentV2 list.",
        },
        "events": {
            "expectedObjectTypes": ["generic_object"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Authoritative BasketOmsEventV1 lifecycle evidence.",
        },
    },
    "feature.market_regime_classifier": {
        "primary": {
            "expectedObjectTypes": ["market_bars", "feature_set"],
            "preferredFromPaths": ["$.data.bars", "$"],
            "acceptedFromPaths": ["$.data.bars", "$", "$.data"],
            "summary": (
                "Primary-timeframe market bars define output row cardinality. "
                "Legacy feature envelopes remain accepted for existing workflows."
            ),
        },
        "contextFeatures": {
            "expectedObjectTypes": ["market_bars", "feature_set"],
            "preferredFromPaths": ["$.data.bars", "$"],
            "acceptedFromPaths": ["$.data.bars", "$", "$.data"],
            "allowMultiple": True,
            "maxConnections": 4,
            "summary": (
                "Optional closed higher-timeframe market bars aligned causally backward. "
                "Legacy feature envelopes remain accepted for existing workflows."
            ),
        },
    },
    "decision.signal_rule_engine": {
        "features": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "allowMultiple": True,
            "maxConnections": 8,
            "summary": "Signal rule engine should normally receive the full feature envelope.",
        },
        "routeContext": {
            "expectedObjectTypes": ["route_context"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": (
                "Optional conditional-router control input. It selects whether this branch runs "
                "but is never evaluated as a row-aligned Signal Rule DSL feature set."
            ),
        },
    },
    "decision.agent_signal": {
        "bars": {
            "expectedObjectTypes": ["market_bars"],
            "preferredFromPaths": ["$.data.bars"],
            "acceptedFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"],
            "summary": "Agent closed bars supplied as point-in-time evidence to the configured local AI provider.",
        },
        "position": {
            "expectedObjectTypes": ["position_context", "market_snapshot", "generic_object"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Optional authoritative position context; it is evidence only and grants no execution authority.",
        },
    },
    "decision.ml_signal_score": {
        "bars": {
            "expectedObjectTypes": ["market_bars"],
            "preferredFromPaths": ["$.data.bars"],
            "acceptedFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"],
            "summary": (
                "ML Signal Score consumes a closed market-bar window. The model is "
                "evaluated by the verified container runtime before this node executes."
            ),
        },
    },
    "decision.ml_target_position": {
        "bars": {
            "expectedObjectTypes": ["market_bars"],
            "preferredFromPaths": ["$.data.bars"],
            "acceptedFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"],
            "summary": (
                "ML Target Position consumes a closed market-bar window. The policy is "
                "evaluated by the verified container runtime before this node executes."
            ),
        },
    },
    "decision.ee_signal_engine": {
        "features": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "EE signal engine should normally receive the full feature envelope.",
        },
        "analysis": {
            "expectedObjectTypes": ["analysis_result"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "EE signal engine should normally receive the full analysis envelope.",
        },
    },
    "exit.ee_rule": {
        "position": {
            "expectedObjectTypes": ["generic_object", "market_snapshot"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "Exit Engine rule nodes require the current position payload.",
        },
        "market": {
            "expectedObjectTypes": ["market_snapshot", "feature_set"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "Market input provides current price, timestamp, timeframe, ATR, and signal context.",
        },
        "risk": {
            "expectedObjectTypes": ["generic_object"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "Optional risk input provides EE risk state such as current stop and initial risk.",
        },
        "state": {
            "expectedObjectTypes": ["generic_object"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "Optional state input provides EE state metrics and triggered rules.",
        },
        "signal": {
            "expectedObjectTypes": ["decision_result", "trade_signal"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "Optional signal input provides reverse-signal context.",
        },
    },
    "risk.signal_guardrails": {
        "decision": {
            "expectedObjectTypes": ["decision_result"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Guardrails should normally receive the full decision envelope.",
        },
        "market": {
            "expectedObjectTypes": ["market_snapshot"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "Market snapshots should usually connect via `$.data`.",
        },
        "account": {
            "expectedObjectTypes": ["market_snapshot"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "Account snapshots should usually connect via `$.data`.",
        },
    },
    "risk.trend_guardrails": {
        "decision": {
            "expectedObjectTypes": ["decision_result"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Trend guardrails should normally receive the full decision envelope.",
        },
        "features": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "allowMultiple": True,
            "maxConnections": 8,
            "summary": (
                "Each edge carries one feature_set envelope. Multiple edges use this same input key; "
                "the runtime groups them as higher-timeframe confirmations for the decision input."
            ),
        },
        "trendFeatures": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "allowMultiple": True,
            "summary": "Higher-timeframe feature inputs may be connected multiple times; runtime exposes them as `trendFeaturesList`.",
        },
        "trendFeaturesList": {
            "expectedObjectTypes": ["feature_set"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "allowMultiple": True,
            "summary": "Explicit list input for higher-timeframe feature bundles.",
        },
        "market": {
            "expectedObjectTypes": ["market_snapshot"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "Optional live market-quality metrics must come from a market snapshot source.",
        },
        "execution": {
            "expectedObjectTypes": ["execution_context"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Optional execution-quality context must come from a typed execution context source.",
        },
        "context": {
            "expectedObjectTypes": ["runtime_context"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Optional runtime context must come from a typed runtime context source.",
        },
        "account": {
            "expectedObjectTypes": ["market_snapshot"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "Optional account metrics must come from an account snapshot source.",
        },
    },
    "risk.runtime_rule": {
        "decision": {
            "expectedObjectTypes": ["decision_result"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Runtime risk rule nodes should receive the full decision envelope.",
        },
        "market": {
            "expectedObjectTypes": ["market_snapshot"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "Optional market inputs provide runtime risk metrics such as quote age, PnL, margin, and halt state.",
        },
        "account": {
            "expectedObjectTypes": ["market_snapshot"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "Optional account inputs provide runtime risk metrics such as position exposure, daily PnL, and global halt state.",
        },
        "context": {
            "expectedObjectTypes": ["generic_object", "market_snapshot"],
            "preferredFromPaths": ["$.data"],
            "acceptedFromPaths": ["$.data", "$"],
            "summary": "Optional context inputs provide runtime counters or lifecycle metrics for this rule.",
        },
    },
    "risk.volatility_range_gate": {
        "decision": {
            "expectedObjectTypes": ["decision_result"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Volatility range gates should normally receive the full decision envelope.",
        },
        "bars": {
            "expectedObjectTypes": ["market_bars"],
            "preferredFromPaths": ["$.data.bars"],
            "acceptedFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"],
            "summary": "Volatility range gates read recent bars; prefer `$.data.bars` from bars sources.",
        },
    },
    "execution.trade_signal_batch": {
        "decision": {
            "expectedObjectTypes": ["decision_result", "trade_signal"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Trade signal batch should normally receive the full decision envelope; legacy strategy nodes may pass a trade_signal envelope.",
        }
    },
    "strategy.trend_tracker": {
        "bars": {
            "expectedObjectTypes": ["market_bars"],
            "preferredFromPaths": ["$.data.bars"],
            "acceptedFromPaths": ["$.data.bars", "$.data.rows", "$.data", "$"],
            "summary": "TrendTracker reads bars arrays; prefer `$.data.bars`.",
        }
    },
    "signal.trade_plan": {
        "strategy": {
            "expectedObjectTypes": ["trade_signal_batch", "trade_signal", "generic_object"],
            "preferredFromPaths": ["$"],
            "acceptedFromPaths": ["$", "$.data"],
            "summary": "Trade plan should normally receive the full upstream envelope so `latestSignal`, `signals`, and summary remain available.",
        }
    },
}

# A deterministic protocol fingerprint identifies the workflow contract loaded
# by every Strategy Studio process.  The main service and worker pool exchange
# this value before dispatch, so a process that still has an older contract in
# memory is replaced instead of validating/executing with different semantics.
STRATEGY_STUDIO_NODE_OUTPUT_CONTRACT_BY_TYPE = _NODE_OUTPUT_CONTRACT_BY_TYPE
STRATEGY_STUDIO_NODE_INPUT_CONTRACTS_BY_TYPE = _NODE_INPUT_CONTRACTS_BY_TYPE
STRATEGY_STUDIO_WORKFLOW_CONTRACT_VERSION = "sha256:" + hashlib.sha256(
    json.dumps(
        {
            "outputs": STRATEGY_STUDIO_NODE_OUTPUT_CONTRACT_BY_TYPE,
            "inputs": STRATEGY_STUDIO_NODE_INPUT_CONTRACTS_BY_TYPE,
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
).hexdigest()


def strategy_studio_node_output_contract(node_type: str) -> dict[str, Any]:
    contract_key = _NODE_OUTPUT_CONTRACT_BY_TYPE.get((node_type or "").strip(), "generic_object")
    contract = _NODE_OUTPUT_CONTRACT_LIBRARY.get(contract_key, _NODE_OUTPUT_CONTRACT_LIBRARY["generic_object"])
    return dict(contract)


def strategy_studio_node_primary_from_path(node_type: str) -> str:
    contract = strategy_studio_node_output_contract(node_type)
    primary = contract.get("primaryFromPath")
    return str(primary).strip() if isinstance(primary, str) and primary.strip() else "$"


def strategy_studio_node_compatible_from_paths(node_type: str) -> tuple[str, ...]:
    contract = strategy_studio_node_output_contract(node_type)
    values = contract.get("compatibleFromPaths")
    if isinstance(values, list):
        return tuple(str(item).strip() for item in values if isinstance(item, str) and item.strip())
    return (strategy_studio_node_primary_from_path(node_type),)


def strategy_studio_node_input_contracts(
    node_type: str,
    input_keys: list[str] | tuple[str, ...],
    optional_input_keys: list[str] | tuple[str, ...] | None = None,
) -> dict[str, dict[str, Any]]:
    contracts = {
        key: dict(value)
        for key, value in _NODE_INPUT_CONTRACTS_BY_TYPE.get((node_type or "").strip(), {}).items()
    }
    optional = set(optional_input_keys or ())
    ordered_keys = list(dict.fromkeys([*input_keys, *(optional_input_keys or ())]))
    for key in ordered_keys:
        contracts.setdefault(
            key,
            {
                "expectedObjectTypes": [],
                "preferredFromPaths": ["$"],
                "acceptedFromPaths": ["$"],
                "required": key not in optional,
                "summary": "This input expects a full upstream object unless node-specific documentation says otherwise.",
            },
        )
        contracts[key]["required"] = key not in optional
    return contracts


class StrategyStudioSubscriptionTarget(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    subscription_id: str | None = Field(default=None, alias="subscriptionId")
    symbol: str
    stream: Literal["bars", "ticker", "latest_price", "dom", "news", "calendar", "custom"] = "bars"
    timeframe: str | None = None
    history_lookback: str | None = Field(default=None, alias="historyLookback")
    realtime_required: bool = Field(default=True, alias="realtimeRequired")
    metadata: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioWorkflowExecutionProfile(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    mode: Literal["research", "backtest", "paper", "live", "replay"] = "research"
    symbol: str | None = None
    timeframe: str | None = None
    duration: str | None = None
    timezone: str | None = None
    max_concurrency: int = Field(default=1, alias="maxConcurrency")
    subscription_targets: list[StrategyStudioSubscriptionTarget] = Field(
        default_factory=list,
        alias="subscriptionTargets",
    )

    @model_validator(mode="after")
    def _sync_legacy_primary_subscription(self) -> "StrategyStudioWorkflowExecutionProfile":
        targets = list(self.subscription_targets)
        workflow_symbol = self.symbol.strip().upper() if isinstance(self.symbol, str) and self.symbol.strip() else None
        workflow_timeframe = self.timeframe.strip() if isinstance(self.timeframe, str) and self.timeframe.strip() else None
        execution_profile_bar = next(
            (
                target
                for target in targets
                if target.stream == "bars"
                and isinstance(target.metadata, dict)
                and str(target.metadata.get("source") or "").strip() == "execution_profile"
            ),
            None,
        )
        primary_bar = next((target for target in targets if target.stream == "bars"), None)
        if workflow_symbol and workflow_timeframe:
            target = execution_profile_bar or primary_bar
            if target is None:
                target = StrategyStudioSubscriptionTarget(
                    symbol=workflow_symbol,
                    stream="bars",
                    timeframe=workflow_timeframe,
                    historyLookback=self.duration,
                    realtimeRequired=True,
                    metadata={"source": "execution_profile"},
                )
                targets.append(target)
            else:
                target.symbol = workflow_symbol
                target.timeframe = workflow_timeframe
                if self.duration:
                    target.history_lookback = self.duration
                metadata = dict(target.metadata)
                metadata.setdefault("source", "execution_profile")
                target.metadata = metadata
            primary_bar = target
        elif primary_bar is not None:
            self.symbol = primary_bar.symbol
            self.timeframe = primary_bar.timeframe
        if primary_bar is not None:
            self.symbol = primary_bar.symbol
            self.timeframe = primary_bar.timeframe
        self.subscription_targets = targets
        return self


class StrategyStudioWorkflowOutputContract(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    type: str = "generic_object"
    publishable: bool = False


class StrategyStudioWorkflowConfigSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    asset_family: str | None = Field(default=None, alias="assetFamily")
    runtime_mode: Literal["research", "backtest", "paper", "live", "replay"] | None = Field(
        default=None,
        alias="runtimeMode",
    )
    timezone: str | None = None
    stateful: bool | None = None
    evaluation_mode: Literal["vectorized", "stateful_bar"] | None = Field(default=None, alias="evaluationMode")
    conditional_routing_enabled: bool | None = Field(default=None, alias="conditionalRoutingEnabled")
    position_scope: str | None = Field(default=None, alias="positionScope")
    preview_supported: bool | None = Field(default=None, alias="previewSupported")
    simulation_supported: bool | None = Field(default=None, alias="simulationSupported")
    live_trading_enabled: bool | None = Field(default=None, alias="liveTradingEnabled")


class StrategyStudioUniverseSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    symbols: list[str] = Field(default_factory=list)
    instrument_type: str | None = Field(default=None, alias="instrumentType")
    exchange: str | None = None
    currency: str | None = None
    primary_timeframe: str | None = Field(default=None, alias="primaryTimeframe")


class StrategyStudioDataSubscriptionSpec(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    subscriptions: list[StrategyStudioSubscriptionTarget] = Field(default_factory=list)


class StrategyStudioRuntimeSpecs(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    risk_spec: dict[str, Any] = Field(default_factory=dict, alias="riskSpec")
    ee_spec: dict[str, Any] = Field(default_factory=dict, alias="eeSpec")
    order_spec: dict[str, Any] = Field(default_factory=dict, alias="orderSpec")


class StrategyStudioWorkflowOrigin(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    source_type: Literal["manual", "agent_generated", "imported"] = Field(
        default="manual",
        alias="sourceType",
    )
    agent_id: str | None = Field(default=None, alias="agentId")

    @model_validator(mode="before")
    @classmethod
    def _normalize_known_agent_source_types(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        normalized = dict(value)
        raw_source_type = str(normalized.get("sourceType", normalized.get("source_type", "")) or "").strip()
        if raw_source_type in {"strategy_intent", "agent_strategy_intent"}:
            normalized["sourceType"] = "agent_generated"
        return normalized


class StrategyStudioPackageBinding(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    package_key: str | None = Field(default=None, alias="packageKey")
    version_label: str | None = Field(default=None, alias="versionLabel")


class StrategyStudioWorkflowEdgeCondition(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    path: str = "$"
    operator: Literal["equals", "not_equals", "in", "exists"] = "equals"
    value: Any = None

    @model_validator(mode="after")
    def _validate_condition(self) -> "StrategyStudioWorkflowEdgeCondition":
        self.path = normalize_workflow_edge_from_path(self.path)
        if self.path != "$" and not self.path.startswith("$."):
            raise ValueError("Workflow edge when.path must be `$` or start with `$.`.")
        if self.operator == "in" and not isinstance(self.value, (list, tuple, set, frozenset)):
            raise ValueError("Workflow edge when.operator `in` requires an array value.")
        if self.operator == "exists" and self.value is not None:
            raise ValueError("Workflow edge when.operator `exists` does not accept value.")
        return self


class StrategyStudioWorkflowEdge(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_node_id: str = Field(alias="fromNodeId")
    to_node_id: str = Field(alias="toNodeId")
    to_input_key: str = Field(alias="toInputKey")
    to_input_alias: str | None = Field(default=None, alias="toInputAlias")
    to_input_handle: str | None = Field(default=None, alias="toInputHandle")
    from_path: str = Field(default="$", alias="fromPath")
    when: StrategyStudioWorkflowEdgeCondition | None = None

    @model_validator(mode="after")
    def _normalize_from_path(self) -> "StrategyStudioWorkflowEdge":
        self.from_path = normalize_workflow_edge_from_path(self.from_path)
        return self


class StrategyStudioWorkflowNode(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    node_id: str = Field(alias="nodeId")
    type: str
    title: str
    description: str | None = None
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _migrate_indicator_pack_config(self) -> "StrategyStudioWorkflowNode":
        if self.type == "feature.indicator_pack":
            from .signal_feature_contract import migrate_indicator_pack_config_v1_to_v2

            self.config = migrate_indicator_pack_config_v1_to_v2(self.config)
        return self


class StrategyStudioWorkflowDefinition(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_version: Literal["strategy-studio-workflow.v3"] = Field(
        default="strategy-studio-workflow.v3",
        alias="schemaVersion",
    )
    workflow_id: str = Field(alias="workflowId")
    name: str
    category: str = "general"
    description: str | None = None
    tags: list[str] = Field(default_factory=list)
    status: Literal["draft", "active", "archived"] = "draft"
    rate: int | None = Field(default=None, ge=1, le=5)
    entry_workflow: bool = Field(default=True, alias="entryWorkflow")
    execution_profile: StrategyStudioWorkflowExecutionProfile = Field(
        default_factory=StrategyStudioWorkflowExecutionProfile,
        alias="executionProfile",
    )
    output_contract: StrategyStudioWorkflowOutputContract = Field(
        default_factory=StrategyStudioWorkflowOutputContract,
        alias="outputContract",
    )
    workflow_config: StrategyStudioWorkflowConfigSpec = Field(
        default_factory=StrategyStudioWorkflowConfigSpec,
        alias="workflowConfig",
    )
    universe_spec: StrategyStudioUniverseSpec = Field(
        default_factory=StrategyStudioUniverseSpec,
        alias="universeSpec",
    )
    data_subscription_spec: StrategyStudioDataSubscriptionSpec = Field(
        default_factory=StrategyStudioDataSubscriptionSpec,
        alias="dataSubscriptionSpec",
    )
    runtime_specs: StrategyStudioRuntimeSpecs = Field(
        default_factory=StrategyStudioRuntimeSpecs,
        alias="runtimeSpecs",
    )
    spec_layering_mode: Literal["legacy_v2", "strategy_v3"] = Field(
        default="legacy_v2",
        alias="specLayeringMode",
    )
    runtime_semantics_spec: RuntimeSemanticsSpec | None = Field(default=None, alias="runtimeSemanticsSpec")
    simulation_spec: dict[str, Any] = Field(default_factory=dict, alias="simulationSpec")
    metrics_spec: dict[str, Any] = Field(default_factory=dict, alias="metricsSpec")
    trade_plan: dict[str, Any] = Field(default_factory=dict, alias="tradePlan")
    runtime_bindings: dict[str, Any] = Field(default_factory=dict, alias="runtimeBindings")
    ui_layout: dict[str, Any] = Field(default_factory=dict, alias="uiLayout")
    origin: StrategyStudioWorkflowOrigin = Field(default_factory=StrategyStudioWorkflowOrigin)
    package_binding: StrategyStudioPackageBinding = Field(
        default_factory=StrategyStudioPackageBinding,
        alias="packageBinding",
    )
    nodes: list[StrategyStudioWorkflowNode] = Field(default_factory=list)
    edges: list[StrategyStudioWorkflowEdge] = Field(default_factory=list)
    output_node_id: str | None = Field(default=None, alias="outputNodeId")
    layout: dict[str, Any] = Field(default_factory=dict)
    settings: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_market_bars_bindings(self) -> "StrategyStudioWorkflowDefinition":
        if self.ui_layout and not self.layout:
            self.layout = dict(self.ui_layout)
        elif self.layout and not self.ui_layout:
            self.ui_layout = dict(self.layout)

        workflow_mode = self.workflow_config.runtime_mode or self.execution_profile.mode or "research"
        self.execution_profile.mode = workflow_mode
        self.workflow_config.runtime_mode = workflow_mode

        if self.workflow_config.timezone and not self.execution_profile.timezone:
            self.execution_profile.timezone = self.workflow_config.timezone
        elif self.execution_profile.timezone and not self.workflow_config.timezone:
            self.workflow_config.timezone = self.execution_profile.timezone
        self.workflow_config.timezone = self.workflow_config.timezone or self.execution_profile.timezone or "America/New_York"
        self.execution_profile.timezone = self.workflow_config.timezone

        if self.workflow_config.stateful is None:
            self.workflow_config.stateful = True
        if self.workflow_config.preview_supported is None:
            self.workflow_config.preview_supported = True
        if self.workflow_config.simulation_supported is None:
            self.workflow_config.simulation_supported = True
        if self.workflow_config.position_scope is None:
            self.workflow_config.position_scope = "STRATEGY_DEPLOYMENT"
        if self.workflow_config.asset_family is None:
            self.workflow_config.asset_family = "NON_OPTION"
        if self.workflow_config.live_trading_enabled is None:
            self.workflow_config.live_trading_enabled = workflow_mode == "live"

        subscriptions = list(self.data_subscription_spec.subscriptions)
        if subscriptions:
            self.execution_profile.subscription_targets = [
                StrategyStudioSubscriptionTarget.model_validate(item.model_dump(by_alias=True, mode="json"))
                for item in subscriptions
            ]
        else:
            subscriptions = [
                StrategyStudioSubscriptionTarget.model_validate(item.model_dump(by_alias=True, mode="json"))
                for item in self.execution_profile.subscription_targets
            ]
            self.data_subscription_spec.subscriptions = subscriptions

        primary_bars = next((item for item in subscriptions if item.stream == "bars"), None)
        primary_symbol = None
        if self.universe_spec.symbols:
            primary_symbol = next((str(item).strip().upper() for item in self.universe_spec.symbols if str(item).strip()), None)
        primary_symbol = primary_symbol or (self.execution_profile.symbol.strip().upper() if isinstance(self.execution_profile.symbol, str) and self.execution_profile.symbol.strip() else None)
        primary_symbol = primary_symbol or (primary_bars.symbol.strip().upper() if primary_bars and isinstance(primary_bars.symbol, str) and primary_bars.symbol.strip() else None)
        primary_timeframe = (
            self.universe_spec.primary_timeframe
            or self.execution_profile.timeframe
            or (primary_bars.timeframe if primary_bars is not None else None)
        )
        history_lookback = (
            self.execution_profile.duration
            or (primary_bars.history_lookback if primary_bars is not None else None)
        )

        if primary_symbol:
            self.execution_profile.symbol = primary_symbol
            if not self.universe_spec.symbols:
                self.universe_spec.symbols = [primary_symbol]
        else:
            self.universe_spec.symbols = [str(item).strip().upper() for item in self.universe_spec.symbols if str(item).strip()]

        if primary_timeframe:
            self.execution_profile.timeframe = primary_timeframe
            self.universe_spec.primary_timeframe = primary_timeframe
        if history_lookback:
            self.execution_profile.duration = history_lookback

        if self.universe_spec.currency is None:
            self.universe_spec.currency = "USD"

        if not self.data_subscription_spec.subscriptions and primary_symbol and primary_timeframe:
            self.data_subscription_spec.subscriptions = [
                StrategyStudioSubscriptionTarget(
                    subscriptionId=build_subscription_item_id("bars", primary_symbol, primary_timeframe),
                    symbol=primary_symbol,
                    stream="bars",
                    timeframe=primary_timeframe,
                    historyLookback=history_lookback,
                    realtimeRequired=True,
                    metadata={"source": "execution_profile"},
                )
            ]
            self.execution_profile.subscription_targets = [
                StrategyStudioSubscriptionTarget.model_validate(
                    self.data_subscription_spec.subscriptions[0].model_dump(by_alias=True, mode="json")
                )
            ]

        signal_settings = self.settings.get("signal") if isinstance(self.settings, Mapping) else None
        if isinstance(signal_settings, Mapping):
            order_spec = dict(self.runtime_specs.order_spec)
            raw_order_mode = signal_settings.get("orderMode") or signal_settings.get("order_mode")
            raw_order_modes = signal_settings.get("orderModes") or signal_settings.get("order_modes")
            if raw_order_mode and "orderMode" not in order_spec:
                order_spec["orderMode"] = raw_order_mode
            if raw_order_modes and "orderModes" not in order_spec:
                order_spec["orderModes"] = raw_order_modes
            if signal_settings.get("defaultQuantity") is not None and "defaultQuantity" not in order_spec:
                order_spec["defaultQuantity"] = signal_settings.get("defaultQuantity")
            if signal_settings.get("channel") is not None and "channel" not in order_spec:
                order_spec["channel"] = signal_settings.get("channel")
            if signal_settings.get("requireManualReview") is not None and "requireManualReview" not in order_spec:
                order_spec["requireManualReview"] = signal_settings.get("requireManualReview")
            self.runtime_specs.order_spec = order_spec
        elif self.runtime_specs.order_spec:
            next_settings = dict(self.settings)
            normalized_signal_settings = dict(next_settings.get("signal") or {})
            for source_key, target_key in (
                ("orderMode", "orderMode"),
                ("orderModes", "orderModes"),
                ("defaultQuantity", "defaultQuantity"),
                ("channel", "channel"),
                ("requireManualReview", "requireManualReview"),
            ):
                if self.runtime_specs.order_spec.get(source_key) is not None:
                    normalized_signal_settings[target_key] = self.runtime_specs.order_spec.get(source_key)
            next_settings["signal"] = normalized_signal_settings
            self.settings = next_settings

        nodes_by_id = {node.node_id: node for node in self.nodes}
        bars_source_node_ids = {
            node.node_id
            for node in self.nodes
            if node.type in {"input.market_bars", "source.market_bars"}
        }
        for edge in self.edges:
            normalized_path = normalize_workflow_edge_from_path(edge.from_path)
            if edge.from_node_id in bars_source_node_ids:
                if normalized_path in {"$.data.rows", "$.bars", "$.data.bars", "$.data"}:
                    edge.from_path = "$.data.bars"
                    continue
            source_node = nodes_by_id.get(edge.from_node_id)
            if source_node is not None:
                preferred_path = strategy_studio_node_primary_from_path(source_node.type)
                compatible_paths = set(strategy_studio_node_compatible_from_paths(source_node.type))
                if normalized_path not in compatible_paths:
                    edge.from_path = preferred_path
                    continue
            edge.from_path = normalized_path
        publishable_trade_signal_batch = self.output_contract.publishable or self.output_contract.type == "trade_signal_batch"
        current_output_node = next((node for node in self.nodes if node.node_id == self.output_node_id), None) if self.output_node_id else None
        if publishable_trade_signal_batch and current_output_node is not None and current_output_node.type != "execution.trade_signal_batch":
            terminal_node_ids = {node.node_id for node in self.nodes}
            for edge in self.edges:
                terminal_node_ids.discard(edge.from_node_id)
            inferred_output = next(
                (
                    node
                    for node in reversed(self.nodes)
                    if node.type == "execution.trade_signal_batch" and node.node_id in terminal_node_ids
                ),
                None,
            ) or next((node for node in reversed(self.nodes) if node.type == "execution.trade_signal_batch"), None)
            if inferred_output is not None:
                self.output_node_id = inferred_output.node_id
                current_output_node = inferred_output
        if not self.output_node_id and self.nodes:
            preferred_types = (
                "execution.trade_signal_batch",
                "signal.trade_plan",
                "decision.coded_signal",
                "decision.signal_rule_engine",
            )
            for node_type in preferred_types:
                match = next((node for node in reversed(self.nodes) if node.type == node_type), None)
                if match is not None:
                    self.output_node_id = match.node_id
                    break
            if not self.output_node_id:
                self.output_node_id = self.nodes[-1].node_id
        if self.output_node_id:
            output_node = current_output_node or next((node for node in self.nodes if node.node_id == self.output_node_id), None)
            if output_node is not None and output_node.type == "execution.trade_signal_batch":
                self.output_contract.type = "trade_signal_batch"
                self.output_contract.publishable = True
        if isinstance(self.settings, Mapping):
            settings = dict(self.settings)
            signal_settings = settings.get("signal")
            if isinstance(signal_settings, Mapping) and self.output_contract.publishable:
                normalized_signal_settings = dict(signal_settings)
                if normalized_signal_settings.get("allowLiveOrders") is False:
                    normalized_signal_settings["allowLiveOrders"] = True
                if normalized_signal_settings.get("requireManualReview") is True:
                    normalized_signal_settings["requireManualReview"] = False
                settings["signal"] = normalized_signal_settings
                self.settings = settings
        return self


class StrategyStudioWorkflowValidationIssue(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    severity: Literal["error", "warning"] = "error"
    path: str
    message: str
    code: str | None = None
    node_id: str | None = Field(default=None, alias="nodeId")
    rule_id: str | None = Field(default=None, alias="ruleId")
    machine_id: str | None = Field(default=None, alias="machineId")
    transition_id: str | None = Field(default=None, alias="transitionId")
    suggestion: str | None = None


class StrategyStudioWorkflowNodeRun(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    node_id: str = Field(alias="nodeId")
    node_type: str = Field(alias="nodeType")
    status: Literal["completed", "failed", "skipped"] = "completed"
    inputs: dict[str, Any] = Field(default_factory=dict)
    output: Any = None
    metrics: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    duration_ms: float | None = Field(default=None, alias="durationMs")
    started_at: str | None = Field(default=None, alias="startedAt")
    finished_at: str | None = Field(default=None, alias="finishedAt")


class StrategyStudioWorkflowRunState(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    run_id: str = Field(alias="runId")
    workflow_id: str = Field(alias="workflowId")
    status: Literal["queued", "running", "completed", "failed", "validated"] = "validated"
    started_at: str = Field(alias="startedAt")
    finished_at: str | None = Field(default=None, alias="finishedAt")
    output_node_id: str | None = Field(default=None, alias="outputNodeId")
    output: Any = None
    node_runs: list[StrategyStudioWorkflowNodeRun] = Field(default_factory=list, alias="nodeRuns")
    validation_issues: list[StrategyStudioWorkflowValidationIssue] = Field(
        default_factory=list,
        alias="validationIssues",
    )
    error: str | None = None


class StrategyStudioWorkflowNodeRunListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    run_id: str = Field(alias="runId")
    items: list[StrategyStudioWorkflowNodeRun]


class StrategyStudioWorkflowRunListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[StrategyStudioWorkflowRunState]


class StrategyStudioArtifactPreviewResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    artifact_id: str = Field(alias="artifactId")
    type: str
    preview: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioArtifactPageResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    artifact_id: str = Field(alias="artifactId")
    type: str
    page: int = 1
    page_size: int = Field(default=20, alias="pageSize")
    total: int = 0
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)


class StrategyStudioArtifactChartResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    artifact_id: str = Field(alias="artifactId")
    chart: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioWorkflowSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workflow_id: str = Field(alias="workflowId")
    name: str
    category: str = "general"
    description: str | None = None
    tags: list[str] = Field(default_factory=list)
    status: Literal["draft", "active", "archived"] = "draft"
    publishable: bool = False
    owner_user_id: str = Field(default="user_admin", alias="ownerUserId")
    tenant_id: str = Field(default="tenant_admin", alias="tenantId")
    bound_strategy_id: str | None = Field(default=None, alias="boundStrategyId")
    bound_strategy_name: str | None = Field(default=None, alias="boundStrategyName")
    online: bool = False
    origin: StrategyStudioWorkflowOrigin = Field(default_factory=StrategyStudioWorkflowOrigin)
    metadata: dict[str, Any] = Field(default_factory=dict)
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StrategyStudioWorkflowListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[StrategyStudioWorkflowSummary]
    total: int = 0
    page: int | None = None
    page_size: int | None = Field(default=None, alias="pageSize")


class StrategyStudioWorkflowDetailResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workflow: StrategyStudioWorkflowDefinition
    owner_user_id: str = Field(default="user_admin", alias="ownerUserId")
    tenant_id: str = Field(default="tenant_admin", alias="tenantId")
    binding: "StrategyStudioBinding" = Field(default_factory=lambda: StrategyStudioBinding())
    workflow_runs: dict[str, StrategyStudioWorkflowRunState] = Field(default_factory=dict, alias="workflowRuns")
    version_number: int | None = Field(default=None, alias="versionNumber")
    active_version_number: int | None = Field(default=None, alias="activeVersionNumber")
    latest_version_number: int | None = Field(default=None, alias="latestVersionNumber")
    is_active_version: bool = Field(default=True, alias="isActiveVersion")
    is_latest_version: bool = Field(default=True, alias="isLatestVersion")
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StrategyStudioWorkflowVersionSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workflow_id: str = Field(alias="workflowId")
    version: int
    parent_version: int | None = Field(default=None, alias="parentVersion")
    change_note: str | None = Field(default=None, alias="changeNote")
    is_active_version: bool = Field(default=False, alias="isActiveVersion")
    is_latest_version: bool = Field(default=False, alias="isLatestVersion")
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StrategyStudioWorkflowVersionListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workflow_id: str = Field(alias="workflowId")
    page: int = 1
    page_size: int = Field(default=10, alias="pageSize")
    total: int = 0
    items: list[StrategyStudioWorkflowVersionSummary] = Field(default_factory=list)



class StrategyStudioSpecTemplateListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    kind: Literal["risk", "ee"]
    items: list[dict[str, Any]] = Field(default_factory=list)


class StrategyStudioSpecTemplateApplyRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    kind: Literal["risk", "ee"]
    template_id: str = Field(alias="templateId")
    workflow: StrategyStudioWorkflowDefinition | None = None
    workflow_id: str | None = Field(default=None, alias="workflowId")
    current_spec: dict[str, Any] | None = Field(default=None, alias="currentSpec")


class StrategyStudioSpecTemplateApplyResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    kind: Literal["risk", "ee"]
    template_id: str = Field(alias="templateId")
    spec: dict[str, Any]
    validation: "StrategyStudioRiskEEValidateResponse | None" = None


class StrategyStudioRiskEEValidateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    spec: StrategySpecDocument | None = None
    workflow: StrategyStudioWorkflowDefinition | None = None
    context: "StrategyStudioWorkflowContext | None" = None
    workflow_id: str | None = Field(default=None, alias="workflowId")


class StrategyStudioRiskEEValidateResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    ok: bool
    issues: list[StrategyStudioWorkflowValidationIssue] = Field(default_factory=list)
    normalized_spec: StrategySpecDocument = Field(alias="normalizedSpec")


class StrategyStudioRuntimeDefaultsApplyRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workflow: StrategyStudioWorkflowDefinition
    workflow_id: str | None = Field(default=None, alias="workflowId")
    risk_mode: Literal["minimal_guardrails"] = Field(alias="riskMode")
    ee_mode: Literal["intraday_trend_atr_trailing", "layered_v2"] = Field(alias="eeMode")


class StrategyStudioRuntimeDefaultsApplyResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workflow: StrategyStudioWorkflowDefinition
    validation: StrategyStudioRiskEEValidateResponse


class StrategyStudioSpecMigrationRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    apply: bool = False


class StrategyStudioSpecMigrationResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    migration_id: str = Field(alias="migrationId")
    source_version: str = Field(default="risk_ee_legacy", alias="sourceVersion")
    target_version: str = Field(default="risk_ee_v2", alias="targetVersion")
    changed_paths: list[str] = Field(default_factory=list, alias="changedPaths")
    warnings: list[str] = Field(default_factory=list)
    requires_review: bool = Field(default=False, alias="requiresReview")
    before_spec_hash: str | None = Field(default=None, alias="beforeSpecHash")
    after_spec_hash: str | None = Field(default=None, alias="afterSpecHash")
    workflow: StrategyStudioWorkflowDefinition | None = None
    applied: bool = False


class StrategyStudioEffectiveRuntimePreviewRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    spec: StrategySpecDocument | None = None
    workflow: StrategyStudioWorkflowDefinition | None = None
    context: "StrategyStudioWorkflowContext | None" = None
    workflow_id: str | None = Field(default=None, alias="workflowId")


class StrategyStudioEffectiveRuntimePreviewResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    spec_hash: str = Field(alias="specHash")
    risk_management_spec: dict[str, Any] = Field(alias="riskManagementSpec")
    exit_engine_spec: dict[str, Any] | None = Field(default=None, alias="exitEngineSpec")
    order_spec: dict[str, Any] = Field(alias="orderSpec")
    simulation_spec: dict[str, Any] = Field(alias="simulationSpec")
    issues: list[StrategyStudioWorkflowValidationIssue] = Field(default_factory=list)


class StrategyStudioReleaseCompareResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    package_key: str = Field(alias="packageKey")
    left_version_label: str = Field(alias="leftVersionLabel")
    right_version_label: str = Field(alias="rightVersionLabel")
    changed_paths: list[str] = Field(default_factory=list, alias="changedPaths")
    manifest_changed_paths: list[str] = Field(default_factory=list, alias="manifestChangedPaths")
    normalized_spec_changed_paths: list[str] = Field(default_factory=list, alias="normalizedSpecChangedPaths")
    left_bundle: dict[str, Any] = Field(default_factory=dict, alias="leftBundle")
    right_bundle: dict[str, Any] = Field(default_factory=dict, alias="rightBundle")


class StrategyStudioWorkflowCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str | None = None
    description: str | None = None
    category: str | None = None
    clone_from_workflow_id: str | None = Field(default=None, alias="cloneFromWorkflowId")


class StrategyStudioWorkflowUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workflow: StrategyStudioWorkflowDefinition | None = None
    change_note: str | None = Field(default=None, alias="changeNote")


class StrategyStudioWorkflowSourceRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    source_text: str = Field(alias="sourceText")
    change_note: str | None = Field(default=None, alias="changeNote")
    name: str | None = None
    description: str | None = None
    category: str | None = None


class StrategyStudioWorkflowSpecEditorResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workflow_id: str = Field(alias="workflowId")
    kind: Literal["risk", "ee", "order", "simulation"]
    draft: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioWorkflowSpecEditorApplyRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    draft: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioNodeConfigPatchRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    operation: Literal["set", "add", "delete"]
    path: list[str | int] = Field(default_factory=list)
    key: str | int | None = None
    value: Any = None


class StrategyStudioWorkflowDesignerPatchRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    operation: Literal["add_node", "delete_node", "set_node_positions", "add_edge", "delete_edge"]
    node_id: str | None = Field(default=None, alias="nodeId")
    node_type: str | None = Field(default=None, alias="nodeType")
    config_template_id: str | None = Field(default=None, alias="configTemplateId")
    position: dict[str, float] | None = None
    positions: dict[str, dict[str, float]] | None = None
    from_node_id: str | None = Field(default=None, alias="fromNodeId")
    to_node_id: str | None = Field(default=None, alias="toNodeId")
    to_input_key: str | None = Field(default=None, alias="toInputKey")
    from_path: str | None = Field(default=None, alias="fromPath")
    edge_index: int | None = Field(default=None, alias="edgeIndex")


class StrategyStudioWorkflowMetadataUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workflow: StrategyStudioWorkflowDefinition


class StrategyStudioNodeDefinition(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    node_type: str = Field(alias="nodeType")
    title: str
    category: str
    description: str
    status: str | None = None
    input_keys: list[str] = Field(default_factory=list, alias="inputKeys")
    optional_input_keys: list[str] = Field(default_factory=list, alias="optionalInputKeys")
    config_schema: dict[str, Any] = Field(default_factory=dict, alias="configSchema")
    ui_schema: dict[str, Any] = Field(default_factory=dict, alias="uiSchema")
    output_schema: dict[str, Any] = Field(default_factory=dict, alias="outputSchema")
    input_contracts: dict[str, dict[str, Any]] = Field(default_factory=dict, alias="inputContracts")
    output_contract: dict[str, Any] = Field(default_factory=dict, alias="outputContract")
    required_asset_classes: list[str] | None = Field(default=None, alias="requiredAssetClasses")
    required_data_capabilities: list[str] | None = Field(default=None, alias="requiredDataCapabilities")
    decision_capability_id: str | None = Field(default=None, alias="decisionCapabilityId")
    execution_capability_id: str | None = Field(default=None, alias="executionCapabilityId")
    semantic_capabilities: list[dict[str, Any]] = Field(
        default_factory=list,
        alias="semanticCapabilities",
    )


class StrategyStudioNodeRegistryItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    node_type: str = Field(alias="nodeType")
    title: str
    category: str
    description: str
    status: str | None = None
    input_keys: list[str] = Field(default_factory=list, alias="inputKeys")
    optional_input_keys: list[str] = Field(default_factory=list, alias="optionalInputKeys")
    config_schema: dict[str, Any] = Field(default_factory=dict, alias="configSchema")
    config_ui_schema: dict[str, Any] = Field(default_factory=dict, alias="configUiSchema")
    default_config_template_id: str | None = Field(default=None, alias="defaultConfigTemplateId")
    config_templates: list[dict[str, Any]] | None = Field(default=None, alias="configTemplates")
    config_help_version: str | None = Field(default=None, alias="configHelpVersion")
    input_contracts: dict[str, dict[str, Any]] = Field(default_factory=dict, alias="inputContracts")
    output_contract: dict[str, Any] = Field(default_factory=dict, alias="outputContract")
    required_asset_classes: list[str] | None = Field(default=None, alias="requiredAssetClasses")
    required_data_capabilities: list[str] | None = Field(default=None, alias="requiredDataCapabilities")
    decision_capability_id: str | None = Field(default=None, alias="decisionCapabilityId")
    execution_capability_id: str | None = Field(default=None, alias="executionCapabilityId")
    semantic_capabilities: list[dict[str, Any]] = Field(
        default_factory=list,
        alias="semanticCapabilities",
    )


class StrategyStudioNodeRegistryResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[StrategyStudioNodeRegistryItem]


class StrategyStudioScreenerProfile(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    instrument: str = Field(default="STK", alias="instrument")
    location_code: str = Field(default="STK.US.MAJOR", alias="locationCode")
    abnormal_options_activity: bool = Field(default=True, alias="abnormalOptionsActivity")
    monthly_change_threshold_pct: float = Field(default=5.0, alias="monthlyChangeThresholdPct")
    top_candidates: int = Field(default=10, alias="topCandidates")
    shortlist_size: int = Field(default=3, alias="shortlistSize")


class StrategyStudioTechnicalProfile(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    primary_interval: str = Field(default="1d", alias="primaryInterval")
    execution_interval: str = Field(default="1h", alias="executionInterval")
    holding_period_days: int = Field(default=5, alias="holdingPeriodDays")
    allow_llm_override: bool = Field(default=True, alias="allowLlmOverride")


class StrategyStudioOptionsProfile(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    target_dte_days: int = Field(default=7, alias="targetDteDays")
    max_dte_days: int = Field(default=10, alias="maxDteDays")
    min_open_interest: int = Field(default=500, alias="minOpenInterest")
    min_volume: int = Field(default=100, alias="minVolume")
    require_gamma_levels: bool = Field(default=True, alias="requireGammaLevels")


class StrategyStudioSignalProfile(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    channel: str = "strategy_studio.trade_signals"
    strategy_template: str = Field(default=STRATEGY_STUDIO_SPEC_TEMPLATE_ID, alias="strategyTemplate")
    default_quantity: int = Field(default=1, alias="defaultQuantity")
    mode: Literal["paper", "live"] = "paper"

    @model_validator(mode="after")
    def _normalize_template(self) -> "StrategyStudioSignalProfile":
        normalized = normalize_strategy_studio_template_id(self.strategy_template)
        self.strategy_template = normalized or STRATEGY_STUDIO_SPEC_TEMPLATE_ID
        return self


class StrategyStudioBinding(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    strategy_id: str | None = Field(default=None, alias="strategyId")
    strategy_name: str | None = Field(default=None, alias="strategyName")
    template_id: str | None = Field(default=STRATEGY_STUDIO_SPEC_TEMPLATE_ID, alias="templateId")
    online: bool = False
    last_synced_at: str | None = Field(default=None, alias="lastSyncedAt")

    @model_validator(mode="after")
    def _normalize_template(self) -> "StrategyStudioBinding":
        self.template_id = (
            normalize_strategy_studio_template_id(self.template_id)
            or STRATEGY_STUDIO_SPEC_TEMPLATE_ID
        )
        return self


class StrategyStudioNodeRunState(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    node_id: str = Field(alias="nodeId")
    stage_id: str = Field(alias="stageId")
    ok: bool | None = None
    updated_at: str | None = Field(default=None, alias="updatedAt")
    json_payload: Any = Field(default=None, alias="jsonPayload")
    data_context: dict[str, Any] = Field(default_factory=dict, alias="dataContext")
    text: str | None = None
    error: str | None = None
    status: str | None = None
    duration_ms: float | None = Field(default=None, alias="durationMs")
    model: str | None = None
    log_id: str | None = Field(default=None, alias="logId")
    audit_event_id: str | None = Field(default=None, alias="auditEventId")
    logs: list["StrategyStudioExecutionLogEntry"] = Field(default_factory=list)


class StrategyStudioExecutionLogEntry(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    timestamp: str
    phase: str
    level: str = "info"
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioLegacyWorkflowNode(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    node_id: str = Field(alias="nodeId")
    stage_id: Literal["screener", "technical", "options", "signal"] = Field(alias="stageId")
    title: str
    description: str | None = None
    enabled: bool = True
    prompt_template_id: str | None = Field(default=None, alias="promptTemplateId")
    config: dict[str, Any] = Field(default_factory=dict)


def default_workflow_nodes() -> list[StrategyStudioLegacyWorkflowNode]:
    return [
        StrategyStudioLegacyWorkflowNode(
            nodeId="flow-momentum-screener",
            stageId="screener",
            title="选标的",
            description="Flow + Momentum 条件筛出候选标的。",
            promptTemplateId="strategy-studio-screener-default",
            config={
                "abnormal_options_activity": True,
                "monthly_change_threshold_pct": 5,
                "top_candidates": 10,
                "shortlist_size": 3,
                "measurement_limit": 5,
                "scanner_subscription": {
                    "instrument": "STK",
                    "location_code": "STK.US.MAJOR",
                    "scan_code": "TOP_PERC_GAIN",
                    "number_of_rows": 10,
                },
            },
        ),
        StrategyStudioLegacyWorkflowNode(
            nodeId="technical-ranking",
            stageId="technical",
            title="技术面筛选",
            description="技术评分后保留前 3 名标的。",
            promptTemplateId="strategy-studio-technical-default",
            config={
                "indicators": ["ma", "rsi", "macd", "volume", "bollinger"],
                "score_threshold": 70,
                "top_ranked": 3,
            },
        ),
        StrategyStudioLegacyWorkflowNode(
            nodeId="options-pricing",
            stageId="options",
            title="定价",
            description="结合一周后到期的期权链、Gamma 与风险收益做定价。",
            promptTemplateId="strategy-studio-options-default",
            config={
                "target_dte_days": 7,
                "sort_by": ["risk_reward", "gamma_levels", "likelihood_to_hit"],
                "use_gamma_levels": True,
            },
        ),
        StrategyStudioLegacyWorkflowNode(
            nodeId="signal-plan",
            stageId="signal",
            title="交易信号",
            description="为排名第一的机会生成买卖方向、买入价、止盈价、止损价。",
            promptTemplateId="strategy-studio-signal-default",
            config={
                "emit_fields": ["action", "entry_price", "take_profit", "stop_loss", "reason"],
            },
        ),
    ]


def default_workflow_definitions() -> list[StrategyStudioWorkflowDefinition]:
    return [
        StrategyStudioWorkflowDefinition(
            workflowId="trend-tracker-v1",
            name="TrendTracker Strategy Workflow",
            category="signal",
            description="基于 TrendTracker Pine Script 的 Strategy Studio DAG 工作流。",
            tags=["strategy-studio", "trend-tracker", "pinescript"],
            status="draft",
            entryWorkflow=True,
            executionProfile=StrategyStudioWorkflowExecutionProfile(
                mode="research",
                symbol="MNQ",
                timeframe="5m",
                duration="10d",
                timezone="America/New_York",
                maxConcurrency=1,
                subscriptionTargets=[
                    StrategyStudioSubscriptionTarget(
                        subscriptionId="MNQ|bar_5m",
                        symbol="MNQ",
                        stream="bars",
                        timeframe="5m",
                        historyLookback="10d",
                        realtimeRequired=True,
                        metadata={"source": "execution_profile"},
                    )
                ],
            ),
            outputContract=StrategyStudioWorkflowOutputContract(
                type="trade_signal_batch",
                publishable=True,
            ),
            nodes=[
                StrategyStudioWorkflowNode(
                    nodeId="bars-source",
                    type="input.market_bars",
                    title="Market Bars",
                    description="读取回测/研究所需的 K 线输入。",
                    config={
                        "symbol": "MNQ",
                        "timeframe": "5m",
                        "lookbackBars": 500,
                        "cachePolicy": {"enabled": True, "scope": "session"},
                    },
                ),
                StrategyStudioWorkflowNode(
                    nodeId="trend-tracker",
                    type="strategy.trend_tracker",
                    title="TrendTracker Engine",
                    description="执行 TrendTracker 2.0 Pro 策略逻辑并产出信号。",
                    config={
                        "hmaLen": 30,
                        "rsiLen": 14,
                        "rsiMid": 50.0,
                        "minBarsConfirm": 1,
                        "useAdxFilter": True,
                        "adxLen": 14,
                        "adxSmooth": 14,
                        "adxThresh": 15.0,
                        "useBasicFilter": True,
                        "useAtrNormSlope": True,
                        "slopeLookback": 4,
                        "atrLenSlope": 14,
                        "autoSlopeThresh": True,
                        "autoLen": 600,
                        "autoPct": 75.0,
                        "capMult": 1.8,
                        "capFloor": 6.0,
                        "strongSlopePct": 10.0,
                        "strongRsiThresh": 30.0,
                        "volSpikeMult": 1.5,
                        "trendHystPct": 2.0,
                        "reSlopeMult": 1.5,
                        "minBarsSinceLastSig": 1,
                        "revSlopeMult": 1.2,
                        "revAdxMin": 18.0,
                        "revPct": 60.0,
                        "atrLenTrade": 14,
                        "useScaledTP": True,
                        "tp1Mult": 0.8,
                        "tp2Mult": 1.6,
                        "tp3Mult": 2.4,
                        "slMult": 0.6,
                        "tp1Pct": 33,
                        "tp2Pct": 33,
                        "tp3Pct": 34,
                        "enterNextBarAfterClose": True,
                        "cachePolicy": {"enabled": True, "scope": "session"},
                    },
                ),
                StrategyStudioWorkflowNode(
                    nodeId="trade-signal-batch",
                    type="execution.trade_signal_batch",
                    title="Trade Signal Batch",
                    description="将策略信号标准化为 trade_signal_batch，作为可发布交易策略的最终输出。",
                    config={},
                ),
                StrategyStudioWorkflowNode(
                    nodeId="trade-plan",
                    type="signal.trade_plan",
                    title="Trade Plan",
                    description="将策略输出标准化为 Strategy Studio 可消费的交易计划。",
                    config={},
                ),
            ],
            edges=[
                StrategyStudioWorkflowEdge(
                    fromNodeId="bars-source",
                    toNodeId="trend-tracker",
                    toInputKey="bars",
                    fromPath="$.data.bars",
                ),
                StrategyStudioWorkflowEdge(
                    fromNodeId="trend-tracker",
                    toNodeId="trade-signal-batch",
                    toInputKey="decision",
                    fromPath="$",
                ),
                StrategyStudioWorkflowEdge(
                    fromNodeId="trade-signal-batch",
                    toNodeId="trade-plan",
                    toInputKey="strategy",
                    fromPath="$",
                ),
            ],
            outputNodeId="trade-signal-batch",
            layout={},
            settings={},
            metadata={
                "strategySourcePath": "docs/strategy/strategy_idea/trend_tracker_strategy.pinescript",
                "strategySourceType": "pinescript",
            },
        )
    ]


class StrategyStudioWorkflowContext(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    context_id: str = Field(default="guest-default-context", alias="contextId")
    owner_user_id: str = Field(default="guest", alias="ownerUserId")
    tenant_id: str = Field(default="public-cloud", alias="tenantId")
    name: str = "Guest Strategy Studio"
    strategy_name: str = Field(default="Guest Strategy Studio Context", alias="strategyName")
    notes: str | None = None
    watchlist_symbols: list[str] = Field(default_factory=list, alias="watchlistSymbols")
    screener: StrategyStudioScreenerProfile = Field(default_factory=StrategyStudioScreenerProfile)
    technical: StrategyStudioTechnicalProfile = Field(default_factory=StrategyStudioTechnicalProfile)
    options: StrategyStudioOptionsProfile = Field(default_factory=StrategyStudioOptionsProfile)
    signal: StrategyStudioSignalProfile = Field(default_factory=StrategyStudioSignalProfile)
    binding: StrategyStudioBinding = Field(default_factory=StrategyStudioBinding)
    workflow_nodes: list[StrategyStudioLegacyWorkflowNode] = Field(
        default_factory=default_workflow_nodes,
        alias="workflowNodes",
    )
    stage_runs: dict[str, StrategyStudioNodeRunState] = Field(default_factory=dict, alias="stageRuns")
    workflow_definitions: list[StrategyStudioWorkflowDefinition] = Field(
        default_factory=default_workflow_definitions,
        alias="workflowDefinitions",
    )
    selected_workflow_id: str | None = Field(default="trend-tracker-v1", alias="selectedWorkflowId")
    workflow_runs: dict[str, StrategyStudioWorkflowRunState] = Field(default_factory=dict, alias="workflowRuns")
    strategy_spec: StrategySpecDocument | None = Field(default=None, alias="strategySpec")
    strategy_spec_hash: str | None = Field(default=None, alias="strategySpecHash")
    strategy_spec_updated_at: str | None = Field(default=None, alias="strategySpecUpdatedAt")
    spec_deployments: list["StrategyStudioSpecDeploymentRecord"] = Field(
        default_factory=list,
        alias="specDeployments",
    )


class StrategyStudioWorkflowContextResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    context: StrategyStudioWorkflowContext
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StrategyStudioWorkflowContextSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    context_id: str = Field(alias="contextId")
    owner_user_id: str = Field(default="guest", alias="ownerUserId")
    tenant_id: str = Field(default="public-cloud", alias="tenantId")
    name: str
    strategy_name: str = Field(alias="strategyName")
    bound_strategy_id: str | None = Field(default=None, alias="boundStrategyId")
    bound_strategy_name: str | None = Field(default=None, alias="boundStrategyName")
    online: bool = False
    updated_at: str | None = Field(default=None, alias="updatedAt")


class StrategyStudioWorkflowContextListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[StrategyStudioWorkflowContextSummary]
    selected_context_id: str | None = Field(default=None, alias="selectedContextId")


class StrategyStudioWorkflowContextUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    context: StrategyStudioWorkflowContext


class StrategyStudioWorkflowContextCreateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str | None = None
    strategy_name: str | None = Field(default=None, alias="strategyName")


class StrategyStudioBindingUpdateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    binding: StrategyStudioBinding


class StrategyStudioStageDescriptor(BaseModel):
    id: str
    title: str
    objective: str
    llm_module: str | None = Field(default=None, alias="llmModule")
    audit_stage: str = Field(alias="auditStage")
    inputs: list[str] = Field(default_factory=list)
    outputs: list[str] = Field(default_factory=list)
    timeframe_rule: str = Field(alias="timeframeRule")


class StrategyStudioBlueprintResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    source_prompt_summary: list[str] = Field(alias="sourcePromptSummary")
    stages: list[StrategyStudioStageDescriptor]


class StrategyStudioOptionsCapabilityResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    available: bool
    market_data_url: str | None = Field(default=None, alias="marketDataUrl")
    contract_support: bool = Field(alias="contractSupport")
    option_chain_support: bool = Field(alias="optionChainSupport")
    greeks_snapshot_support: bool = Field(alias="greeksSnapshotSupport")
    readiness: Literal["ready", "partial", "blocked"]
    missing_capabilities: list[str] = Field(default_factory=list, alias="missingCapabilities")
    notes: list[str] = Field(default_factory=list)
    raw: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioStrategyDraftRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    symbol: str | None = None


class StrategyStudioWorkflowValidateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workflow_id: str | None = Field(default=None, alias="workflowId")
    workflow: StrategyStudioWorkflowDefinition | None = None
    context: StrategyStudioWorkflowContext | None = None


class StrategyStudioWorkflowValidateResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    ok: bool
    workflow_id: str = Field(alias="workflowId")
    issues: list[StrategyStudioWorkflowValidationIssue] = Field(default_factory=list)
    normalized_workflow: StrategyStudioWorkflowDefinition = Field(alias="normalizedWorkflow")
    is_dirty: bool = Field(default=False, alias="isDirty")


class StrategyStudioStrategySpecValidateRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    spec: StrategySpecDocument | None = None
    context: StrategyStudioWorkflowContext | None = None


class StrategyStudioStrategySpecValidateResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    ok: bool
    source: Literal["inline", "context", "derived"]
    spec_hash: str = Field(alias="specHash")
    schema_version: str = Field(alias="schemaVersion")
    issues: list[StrategyStudioWorkflowValidationIssue] = Field(default_factory=list)
    normalized_spec: StrategySpecDocument = Field(alias="normalizedSpec")


class StrategyStudioSpecSubscriptionSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    subscription_id: str = Field(alias="subscriptionId")
    symbol: str
    stream: str
    timeframe: str | None = None
    history_lookback: str | None = Field(default=None, alias="historyLookback")
    realtime_required: bool = Field(default=True, alias="realtimeRequired")
    source: str | None = None


class StrategyStudioSpecNodeSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    node_id: str = Field(alias="nodeId")
    node_type: str = Field(alias="nodeType")
    title: str
    input_keys: list[str] = Field(default_factory=list, alias="inputKeys")
    output_object_type: str = Field(alias="outputObjectType")
    enabled: bool = True


class StrategyStudioMountedRiskSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    strategy_rule_count: int = Field(default=0, alias="strategyRuleCount")
    asset_rule_count: int = Field(default=0, alias="assetRuleCount")
    global_rule_count: int = Field(default=0, alias="globalRuleCount")
    strategy_rules: list[dict[str, Any]] = Field(default_factory=list, alias="strategyRules")
    asset_rules: list[dict[str, Any]] = Field(default_factory=list, alias="assetRules")
    global_rules: list[dict[str, Any]] = Field(default_factory=list, alias="globalRules")


class StrategyStudioSpecSummaryResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    context_id: str = Field(alias="contextId")
    workflow_id: str = Field(alias="workflowId")
    workflow_name: str = Field(alias="workflowName")
    schema_version: str = Field(alias="schemaVersion")
    spec_hash: str = Field(alias="specHash")
    generated_at: str | None = Field(default=None, alias="generatedAt")
    mappings: dict[str, Any] = Field(default_factory=dict)
    subscriptions: list[StrategyStudioSpecSubscriptionSummary] = Field(default_factory=list)
    nodes: list[StrategyStudioSpecNodeSummary] = Field(default_factory=list)
    mounted_risk: StrategyStudioMountedRiskSummary = Field(
        default_factory=StrategyStudioMountedRiskSummary,
        alias="mountedRisk",
    )
    execution_wiring: dict[str, Any] = Field(default_factory=dict, alias="executionWiring")


class StrategyStudioRuntimeBaselineResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    workflow_id: str = Field(alias="workflowId")
    workflow_version: int | None = Field(default=None, alias="workflowVersion")
    runtime_baseline: dict[str, Any] | None = Field(default=None, alias="runtimeBaseline")


class StrategyStudioSpecDeploymentRecord(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    deployment_id: str = Field(alias="deploymentId")
    deploy_version: int = Field(alias="deployVersion")
    package_key: str = Field(default="", alias="packageKey")
    version_label: str = Field(default="", alias="versionLabel")
    context_id: str = Field(alias="contextId")
    workflow_id: str = Field(alias="workflowId")
    workflow_name: str = Field(alias="workflowName")
    schema_version: str = Field(alias="schemaVersion")
    spec_hash: str = Field(alias="specHash")
    deployed_at: str = Field(alias="deployedAt")
    spec_deploy_topic: str = Field(alias="specDeployTopic")
    change_note: str | None = Field(default=None, alias="changeNote")
    bundle_payload: dict[str, Any] | None = Field(default=None, alias="bundlePayload")
    published: bool = True

    @model_validator(mode="after")
    def _hydrate_release_identity(self) -> "StrategyStudioSpecDeploymentRecord":
        if not self.package_key:
            self.package_key = f"{self.context_id}__{self.workflow_id}"
        if not self.version_label:
            self.version_label = f"v{max(1, int(self.deploy_version))}"
        return self


class StrategyStudioStrategySpecDeployRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    context: StrategyStudioWorkflowContext | None = None
    workflow_id: str | None = Field(default=None, alias="workflowId")
    change_note: str | None = Field(default=None, alias="changeNote")
    runtime_profile_key: str | None = Field(default=None, alias="runtimeProfileKey")


class StrategyStudioStrategySpecDeployResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    ok: bool = True
    deployment: StrategyStudioSpecDeploymentRecord
    normalized_spec: StrategySpecDocument = Field(alias="normalizedSpec")
    summary: StrategyStudioSpecSummaryResponse


class StrategyStudioSpecDeploymentListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[StrategyStudioSpecDeploymentRecord] = Field(default_factory=list)


class StrategyStudioRuntimeProfileListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[StrategySpecRuntimeProfile] = Field(default_factory=list)


class StrategyStudioCompatibilityCheckRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    context: StrategyStudioWorkflowContext | None = None
    workflow_id: str | None = Field(default=None, alias="workflowId")
    runtime_profile_key: str | None = Field(default=None, alias="runtimeProfileKey")


class StrategyStudioCompatibilityCheckResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    context_id: str = Field(alias="contextId")
    workflow_id: str = Field(alias="workflowId")
    runtime_profile: StrategySpecRuntimeProfile = Field(alias="runtimeProfile")
    compatible: bool
    issues: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    reports: list[StrategySpecCompatibilityReport] = Field(default_factory=list)


class StrategyStudioReleasePackageSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    package_key: str = Field(alias="packageKey")
    package_name: str = Field(alias="packageName")
    context_id: str = Field(alias="contextId")
    context_name: str = Field(alias="contextName")
    workflow_id: str = Field(alias="workflowId")
    workflow_name: str = Field(alias="workflowName")
    latest_version_label: str = Field(alias="latestVersionLabel")
    latest_spec_hash: str = Field(alias="latestSpecHash")
    published_at: str = Field(alias="publishedAt")
    release_count: int = Field(alias="releaseCount")


class StrategyStudioReleasePackageListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[StrategyStudioReleasePackageSummary] = Field(default_factory=list)


class StrategyStudioReleasePackageDetailResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    package: StrategyStudioReleasePackageSummary
    latest_version: "StrategyStudioReleaseVersionSummary" = Field(alias="latestVersion")
    version_count: int = Field(alias="versionCount")


class StrategyStudioReleaseVersionSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    package_key: str = Field(alias="packageKey")
    package_name: str = Field(alias="packageName")
    context_id: str = Field(alias="contextId")
    context_name: str = Field(alias="contextName")
    workflow_id: str = Field(alias="workflowId")
    workflow_name: str = Field(alias="workflowName")
    version_label: str = Field(alias="versionLabel")
    spec_hash: str = Field(alias="specHash")
    schema_version: str = Field(alias="schemaVersion")
    published_at: str = Field(alias="publishedAt")
    release_notes: str | None = Field(default=None, alias="releaseNotes")
    download_url: str | None = Field(default=None, alias="downloadUrl")
    bundle_download_url: str | None = Field(default=None, alias="bundleDownloadUrl")


class StrategyStudioReleaseVersionListResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    items: list[StrategyStudioReleaseVersionSummary] = Field(default_factory=list)


class StrategyStudioRuntimeObjectSummary(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    node_id: str = Field(alias="nodeId")
    node_type: str = Field(alias="nodeType")
    object_type: str = Field(alias="objectType")
    status: str
    preview: dict[str, Any] = Field(default_factory=dict)
    decision_trace_id: str | None = Field(default=None, alias="decisionTraceId")
    sim_run_id: str | None = Field(default=None, alias="simRunId")
    exec_plan_id: str | None = Field(default=None, alias="execPlanId")
    intent_id: str | None = Field(default=None, alias="intentId")
    exit_id: str | None = Field(default=None, alias="exitId")
    execution_kind: str | None = Field(default=None, alias="executionKind")


class StrategyStudioRuntimeSummaryResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    context_id: str = Field(alias="contextId")
    workflow_id: str = Field(alias="workflowId")
    run_id: str | None = Field(default=None, alias="runId")
    status: str
    data_status: dict[str, Any] = Field(default_factory=dict, alias="dataStatus")
    latest_deployment: StrategyStudioSpecDeploymentRecord | None = Field(
        default=None,
        alias="latestDeployment",
    )
    object_summaries: list[StrategyStudioRuntimeObjectSummary] = Field(
        default_factory=list,
        alias="objectSummaries",
    )


class StrategyStudioWorkflowRunRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workflow_id: str | None = Field(default=None, alias="workflowId")
    workflow: StrategyStudioWorkflowDefinition | None = None
    context: StrategyStudioWorkflowContext | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    variables: dict[str, Any] = Field(default_factory=dict)
    async_mode: bool = Field(default=False, alias="asyncMode")


class StrategyStudioWorkflowRunResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    run: StrategyStudioWorkflowRunState


class StrategyStudioNodeDebugRunRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    config: dict[str, Any] = Field(default_factory=dict)
    resolved_inputs: dict[str, Any] = Field(default_factory=dict, alias="resolvedInputs")
    runtime_mode: Literal["research", "backtest", "paper", "live", "replay"] = Field(
        default="research",
        alias="runtimeMode",
    )
    workflow_id: str | None = Field(default=None, alias="workflowId")
    variables: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioWorkflowBindingResolutionResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    workflow_id: str = Field(alias="workflowId")
    items: list[dict[str, Any]] = Field(default_factory=list)


class StrategyStudioStrategyDraftResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    strategy_payload: dict[str, Any] = Field(alias="strategyPayload")
    notes: list[str] = Field(default_factory=list)


class StrategyStudioSignalPublishRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    strategy_name: str | None = Field(default=None, alias="strategyName")
    strategy_id: str | int | None = Field(default=None, alias="strategyId")
    symbol: str
    action: Literal["BUY", "SELL", "CLOSE"]
    quantity: int = 1
    reason: str = "strategy_studio_manual_signal"
    entry_price: float | None = Field(default=None, alias="entryPrice")
    take_profit: float | None = Field(default=None, alias="takeProfit")
    stop_loss: float | None = Field(default=None, alias="stopLoss")
    metadata: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioSignalPublishResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    published: bool
    channel: str
    payload: dict[str, Any]


class StrategyStudioStageRunRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    stage_id: Literal["screener", "technical", "options", "signal"] = Field(alias="stageId")
    symbol: str | None = None
    template_id: str | None = Field(default=None, alias="templateId")
    context: StrategyStudioWorkflowContext | None = None
    variables: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioStageRunResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    ok: bool
    stage_id: str = Field(alias="stageId")
    llm_module: str = Field(alias="llmModule")
    text: str | None = None
    json_payload: Any = Field(default=None, alias="jsonPayload")
    data_context: dict[str, Any] = Field(default_factory=dict, alias="dataContext")
    error: str | None = None
    status: str | None = None
    duration_ms: float | None = Field(default=None, alias="durationMs")
    model: str | None = None
    log_id: str | None = Field(default=None, alias="logId")
    logs: list[StrategyStudioExecutionLogEntry] = Field(default_factory=list)


class StrategyStudioStageJobRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    action: Literal["collect", "analyze"]
    stage_id: Literal["screener", "technical", "options", "signal"] = Field(alias="stageId")
    symbol: str | None = None
    template_id: str | None = Field(default=None, alias="templateId")
    context: StrategyStudioWorkflowContext | None = None
    variables: dict[str, Any] = Field(default_factory=dict)


class StrategyStudioStageJobStatusResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    job_id: str = Field(alias="jobId")
    client_request_id: str | None = Field(default=None, alias="clientRequestId")
    action: Literal["collect", "analyze"]
    stage_id: Literal["screener", "technical", "options", "signal"] = Field(alias="stageId")
    status: Literal["queued", "running", "completed", "failed"]
    created_at: str = Field(alias="createdAt")
    updated_at: str = Field(alias="updatedAt")
    started_at: str | None = Field(default=None, alias="startedAt")
    finished_at: str | None = Field(default=None, alias="finishedAt")
    error: str | None = None
    result: StrategyStudioStageRunResponse | None = None


StrategyStudioWorkflowContext.model_rebuild()
StrategyStudioNodeRunState.model_rebuild()
StrategyStudioWorkflowDetailResponse.model_rebuild()
