"""Declarative Strategy Studio node capability descriptors.

These descriptors are intentionally data-only.  Capability selection belongs to
the generic resolver in the caller; node names must never be selected by prose
or timeframe-count heuristics.
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from typing import Any


SEMANTIC_CAPABILITY_SCHEMA_VERSION = "strategy_semantic_capabilities.v1"


_CAPABILITIES: dict[str, list[dict[str, Any]]] = {
    "source.execution_feedback": [{
        "capabilityId": "execution.applied_entry_feedback.v1",
        "requirementKinds": ["execution_feedback"],
        "behaviorModes": ["applied_entry_incremental_refs"],
        "ownershipScopes": ["native_execution_ledger"],
        "output": {"valueType": "feature_set", "clock": "decision_clock", "cardinality": "one_row"},
        "statefulness": "scoped_execution_ledger",
        "guarantees": ["actual_positive_applied_entry", "next_bar_only", "order_idempotent", "immutable_snapshot"],
        "exclusions": ["position_snapshot_inference", "submitted_order", "same_bar_visibility", "durable_economic_resume", "live", "paper"],
        "environmentCoverage": ["research", "backtest", "simulation", "replay"],
        "priority": 100,
    }],
    "source.market_bars": [
        {
            "capabilityId": "market_input.ohlcv_bars.v1",
            "requirementKinds": ["market_input"],
            "behaviorModes": ["ohlcv_bars"],
            "ownershipScopes": ["strategy_graph"],
            "output": {
                "valueType": "market_bars",
                "clockRoles": ["decision_clock", "context", "intrabar_detail"],
                "cardinality": "time_series",
            },
            "guarantees": ["closed_bar_rows", "symbol_and_timeframe_identity"],
            "exclusions": ["execution_resolution_policy", "trade_ticks", "order_book"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 100,
        }
    ],
    "feature.indicator_pack": [
        {
            "capabilityId": "feature.reusable_computation.v1",
            "requirementKinds": ["feature_computation"],
            "behaviorModes": [
                "registered_indicator",
                "formula",
                "reusable_numeric",
                "reusable_boolean",
            ],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "bars": {
                    "valueTypes": ["market_bars"],
                    "clockRoles": ["decision_clock", "context"],
                    "cardinality": "one",
                }
            },
            "output": {
                "valueType": "feature_set",
                "clock": "input_clock",
                "cardinality": "input_rows",
            },
            "statefulness": "rolling_history_only",
            "guarantees": ["causal", "catalog_versioned", "row_aligned"],
            "exclusions": ["labeled_state_classifier", "entry_decision", "intrabar_many_to_one"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 100,
        }
    ],
    "feature.row_merge": [
        {
            "capabilityId": "feature.row_aligned_merge.v1",
            "requirementKinds": ["feature_composition"],
            "behaviorModes": ["same_clock_row_merge"],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "features": {
                    "valueTypes": ["feature_set"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "two_or_more_row_aligned",
                }
            },
            "output": {
                "valueType": "feature_set",
                "clock": "input_clock",
                "cardinality": "input_rows",
            },
            "statefulness": "stateless_alignment",
            "guarantees": [
                "same_symbol",
                "same_timestamp",
                "same_row_count",
                "causal",
                "no_fill",
                "no_drop",
            ],
            "exclusions": [
                "asof",
                "higher_timeframe_broadcast",
                "intrabar_aggregation",
                "execution_resolution",
            ],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 130,
        }
    ],
    "feature.computation_transform": [
        {
            "capabilityId": "feature.row_aligned_computation.v1",
            "requirementKinds": ["feature_computation"],
            "behaviorModes": [
                "registered_indicator",
                "formula",
                "reusable_numeric",
                "reusable_boolean",
                "rolling_statistics",
            ],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "features": {
                    "valueTypes": ["feature_set"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "one",
                }
            },
            "output": {
                "valueType": "feature_set",
                "clock": "input_clock",
                "cardinality": "input_rows",
            },
            "statefulness": "rolling_history_only",
            "guarantees": ["causal", "catalog_versioned", "row_aligned", "preserves_input_rows"],
            "behaviorConstraints": {
                "appliesToModes": ["rolling_statistics", "rolling_zscore"],
                "allowedValues": {
                    "statistic": [
                        "mean",
                        "standard_deviation",
                        "stddev",
                        "zscore",
                    ]
                }
            },
            "exclusions": ["entry_decision", "same_clock_multi_input_merge"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 125,
        }
    ],
    "feature.volume_profile": [
        {
            "capabilityId": "feature.price_distribution.volume_profile.v1",
            "requirementKinds": ["feature_computation"],
            "behaviorModes": ["volume_profile", "price_distribution"],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "anchorBars": {
                    "valueTypes": ["market_bars"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "one",
                },
                "distributionBars": {
                    "valueTypes": ["market_bars"],
                    "clockRoles": ["intrabar_detail"],
                    "cardinality": "zero_or_one_series",
                    "relationship": "strictly_smaller_divisible_complete_coverage",
                },
            },
            "output": {
                "valueType": "feature_set",
                "clock": "anchorBars",
                "cardinality": "anchor_rows",
            },
            "statefulness": "rolling_history_only",
            "guarantees": ["causal", "tick_aligned", "many_detail_rows_to_one_anchor_row"],
            "exclusions": ["asof_pre_alignment", "execution_resolution", "tick_size_inference"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 120,
        }
    ],
    "feature.asof_join": [
        {
            "capabilityId": "temporal.closed_context_broadcast.v1",
            "requirementKinds": ["temporal_alignment"],
            "behaviorModes": ["backward_asof", "closed_context_broadcast"],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "primary": {
                    "valueTypes": ["feature_set"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "one",
                },
                "contextFeatures": {
                    "valueTypes": ["feature_set"],
                    "clockRoles": ["context"],
                    "cardinality": "one_or_more",
                    "relationship": "strictly_slower_and_available_at_or_before_primary",
                },
            },
            "output": {
                "valueType": "feature_set",
                "clock": "decision_clock",
                "cardinality": "primary_rows",
            },
            "statefulness": "stateless_alignment",
            "guarantees": ["backward_only", "closed_only", "no_future_visibility"],
            "exclusions": ["intrabar_detail", "execution_resolution", "aggregation", "same_clock_merge"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 100,
        }
    ],
    "feature.multi_asset_align": [
        {
            "capabilityId": "temporal.multi_asset_anchor_alignment.v1",
            "requirementKinds": ["temporal_alignment"],
            "behaviorModes": ["multi_asset_anchor_alignment", "single_leg_proxy_alignment"],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "anchorInput": {
                    "valueTypes": ["market_bars", "feature_set"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "one",
                },
                "peerInputs": {
                    "valueTypes": ["market_bars", "feature_set"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "one_or_more",
                    "relationship": "distinct_symbol_series_aligned_to_anchor_clock",
                },
            },
            "output": {
                "valueType": "feature_set",
                "clock": "anchorInput",
                "cardinality": "anchor_rows",
            },
            "statefulness": "stateless_alignment",
            "guarantees": ["anchor_clock_preserved", "distinct_asset_identity_preserved"],
            "exclusions": ["higher_timeframe_broadcast", "intrabar_aggregation", "paired_execution"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 100,
        }
    ],
    "feature.rolling_statistics": [
        {
            "capabilityId": "feature.rolling_statistics.v1",
            "requirementKinds": ["feature_computation"],
            "behaviorModes": ["rolling_statistics", "rolling_zscore"],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "features": {
                    "valueTypes": ["feature_set"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "one",
                }
            },
            "output": {
                "valueType": "feature_set",
                "clock": "input_clock",
                "cardinality": "input_rows",
            },
            "statefulness": "rolling_history_only",
            "guarantees": ["causal", "row_aligned", "explicit_warmup"],
            "behaviorConstraints": {
                "appliesToModes": ["rolling_statistics", "rolling_zscore"],
                "allowedValues": {
                    "statistic": [
                        "mean",
                        "standard_deviation",
                        "stddev",
                        "zscore",
                    ]
                },
                "forbiddenKeys": [
                    "lookbackSessions",
                    "percentile",
                    "quantile",
                    "timeSegmentation",
                ],
            },
            "exclusions": [
                "cross_asset_alignment",
                "entry_decision",
                "labeled_state_classifier",
                "rolling_median",
                "rolling_percentile",
                "same_session_time_quantile",
            ],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 110,
        }
    ],
    "feature.market_regime_classifier": [
        {
            "capabilityId": "classification.market_regime_two_axis.v1",
            "requirementKinds": ["classification"],
            "behaviorModes": ["market_regime_two_axis"],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "primary": {
                    "valueTypes": ["market_bars", "feature_set"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "one",
                },
                "contextFeatures": {
                    "valueTypes": ["market_bars", "feature_set"],
                    "clockRoles": ["context"],
                    "cardinality": "zero_or_more",
                },
            },
            "output": {
                "valueType": "feature_set",
                "clock": "decision_clock",
                "cardinality": "primary_rows",
                "labels": [
                    "RANGE_LOW_VOL",
                    "TREND_LOW_VOL",
                    "RANGE_HIGH_VOL",
                    "TREND_HIGH_VOL",
                    "UNKNOWN",
                ],
            },
            "statefulness": "registered_transition_state",
            "guarantees": ["directionality_by_volatility_axes", "unknown_state"],
            "exclusions": ["custom_k_of_n_vote", "arbitrary_labels", "general_lifecycle"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 100,
        }
    ],
    "feature.state_machine": [
        {
            "capabilityId": "stateful.ordered_lifecycle.v1",
            "requirementKinds": ["stateful_lifecycle"],
            "behaviorModes": ["ordered_lifecycle", "multi_bar_state", "invalidation", "bounded_store"],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "features": {
                    "valueTypes": ["feature_set"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "one",
                }
            },
            "output": {
                "valueType": "feature_set",
                "clock": "input_clock",
                "cardinality": "input_rows",
            },
            "statefulness": "partitioned_ordered_state",
            "guarantees": ["bar_close", "first_match", "preserves_input_feature_rows"],
            "exclusions": ["market_regime_two_axis", "same_clock_multi_input_merge"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 100,
        }
    ],
    "decision.signal_rule_engine": [
        {
            "capabilityId": "decision.entry_exit_gate.v1",
            "requirementKinds": ["decision_gate"],
            "behaviorModes": [
                "entry_gate",
                "all",
                "any",
                "k_of_n",
                "must_rules",
                "multi_feature_set_gate",
            ],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "features": {
                    "valueTypes": ["feature_set"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "one_or_more_row_aligned",
                }
            },
            "output": {
                "valueType": "decision_result",
                "clock": "anchor_input",
                "cardinality": "anchor_rows",
            },
            "statefulness": "decision_cooldown_only",
            "guarantees": [
                "closed_dsl",
                "typed_operands",
                "n_of_all_counting",
            ],
            "exclusions": ["reusable_feature_output", "labeled_classifier", "general_lifecycle"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 100,
        },
        {
            "capabilityId": "execution.native_position_pending_snapshot.v1",
            "requirementKinds": ["execution_position_admission"],
            "behaviorModes": ["flat_no_pending_entries"],
            "ownershipScopes": ["native_execution_ledger"],
            "configSelector": {"entryExecutionGate": "flat_no_pending.v1"},
            "inputs": {"executionOwner": {"valueTypes": ["typed_execution_position_snapshot"],
                "clockRoles": ["decision_clock"], "cardinality": "one"}},
            "output": {"valueType": "decision_result", "clock": "anchor_input", "cardinality": "anchor_rows"},
            "statefulness": "snapshot_only_no_second_ledger",
            "guarantees": ["actual_applied_position", "pending_entry_exit_gate", "workflow_and_clock_scope", "serialized_provider_rejected"],
            "exclusions": ["position_inference", "paper", "live", "broker_event_reconstruction"],
            "environmentCoverage": ["research", "backtest", "simulation", "replay"],
            "priority": 100,
        }
    ],
    "decision.ml_signal_score": [
        {
            "capabilityId": "decision.ml_signal_score.v1",
            "requirementKinds": ["decision_gate", "model_inference"],
            "behaviorModes": ["direct_signal_score"],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "bars": {
                    "valueTypes": ["market_bars"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "one_closed_bar_window",
                }
            },
            "output": {
                "valueType": "decision_result",
                "clock": "anchor_input",
                "cardinality": "one_decision",
            },
            "statefulness": "external_verified_inference",
            "guarantees": [
                "signed_package_identity",
                "container_only_inference",
                "standard_signal_action",
                "external_risk_ee_order_authority",
            ],
            "exclusions": [
                "broker_access",
                "order_creation",
                "risk_override",
                "exit_engine_override",
            ],
            "environmentCoverage": ["paper", "live"],
            "priority": 100,
        }
    ],
    "decision.agent_signal": [
        {
            "capabilityId": "decision.agent_signal.v1",
            "requirementKinds": ["decision_gate", "llm_inference"],
            "behaviorModes": ["standalone_agent_signal"],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "bars": {
                    "valueTypes": ["market_bars"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "one_closed_bar_window",
                },
                "position": {
                    "valueTypes": ["position_context"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "zero_or_one",
                },
            },
            "output": {
                "valueType": "decision_result",
                "clock": "anchor_input",
                "cardinality": "one_decision",
            },
            "statefulness": "external_llm_inference",
            "guarantees": [
                "typed_decision_contract",
                "point_in_time_evidence",
                "fail_closed",
                "external_risk_ee_order_authority",
            ],
            "exclusions": ["broker_access", "order_creation", "risk_override", "exit_engine_override"],
            "environmentCoverage": ["research", "paper", "live", "replay"],
            "priority": 100,
        }
    ],
    "decision.ml_target_position": [
        {
            "capabilityId": "decision.ml_target_position.v1",
            "requirementKinds": ["decision_gate", "model_inference"],
            "behaviorModes": ["target_position_proposal"],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "bars": {
                    "valueTypes": ["market_bars"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "one_closed_bar_window",
                }
            },
            "output": {
                "valueType": "decision_result",
                "clock": "anchor_input",
                "cardinality": "one_decision",
            },
            "statefulness": "external_verified_inference",
            "guarantees": [
                "signed_package_identity",
                "container_only_inference",
                "bounded_target_position",
                "external_risk_ee_order_authority",
            ],
            "exclusions": [
                "broker_access",
                "order_creation",
                "risk_override",
                "exit_engine_override",
            ],
            "environmentCoverage": ["paper", "live"],
            "priority": 100,
        }
    ],
    "control.conditional_router": [
        {
            "capabilityId": "routing.exclusive_branch.v1",
            "requirementKinds": ["routing"],
            "behaviorModes": ["exclusive_branch"],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "decision": {"valueTypes": ["decision_result"], "clockRoles": ["decision_clock"], "cardinality": "one"}
            },
            "output": {"valueType": "route_context", "clock": "decision_clock", "cardinality": "decision_rows"},
            "statefulness": "stateless",
            "guarantees": ["exactly_one_selected_branch"],
            "exclusions": ["simultaneous_branch_evaluation"],
            "requiredCompanionNodeTypes": ["decision.route_merge"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 100,
        }
    ],
    "decision.route_merge": [
        {
            "capabilityId": "routing.decision_merge.v1",
            "requirementKinds": ["routing_merge"],
            "behaviorModes": ["exclusive_branch_merge"],
            "ownershipScopes": ["strategy_graph"],
            "output": {"valueType": "decision_result", "clock": "decision_clock", "cardinality": "decision_rows"},
            "statefulness": "stateless",
            "guarantees": ["selected_branch_only"],
            "exclusions": ["branch_selection"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 100,
        }
    ],
    "risk.trend_guardrails": [
        {
            "capabilityId": "risk.feature_trend_guardrail.v1",
            "requirementKinds": ["risk_control"],
            "behaviorModes": ["trend_guardrail", "entry_location_guardrail"],
            "ownershipScopes": ["strategy_graph"],
            "output": {"valueType": "decision_result", "clock": "decision_clock", "cardinality": "decision_rows"},
            "statefulness": "stateless",
            "guarantees": ["feature_derived_entry_qualification"],
            "exclusions": ["account_risk", "global_risk"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 100,
        }
    ],
    "risk.volatility_range_gate": [
        {
            "capabilityId": "risk.feature_volatility_gate.v1",
            "requirementKinds": ["risk_control"],
            "behaviorModes": ["volatility_gate", "range_expansion_gate"],
            "ownershipScopes": ["strategy_graph"],
            "output": {"valueType": "decision_result", "clock": "decision_clock", "cardinality": "decision_rows"},
            "statefulness": "stateless",
            "guarantees": ["feature_derived_entry_qualification"],
            "exclusions": ["account_risk", "global_risk"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 100,
        }
    ],
    "execution.trade_signal_batch": [
        {
            "capabilityId": "execution.publishable_trade_signal_batch.v1",
            "requirementKinds": ["decision_sink"],
            "behaviorModes": ["publishable_trade_signal_batch"],
            "ownershipScopes": ["strategy_graph"],
            "inputs": {
                "decision": {
                    "valueTypes": ["decision_result", "trade_signal"],
                    "clockRoles": ["decision_clock"],
                    "cardinality": "one",
                }
            },
            "output": {
                "valueType": "trade_signal_batch",
                "clock": "decision_clock",
                "cardinality": "decision_rows",
            },
            "statefulness": "stateless",
            "guarantees": ["publishable", "historical_signal_rows_preserved"],
            "exclusions": ["entry_feature_computation", "risk_policy", "exit_policy"],
            "environmentCoverage": ["research", "backtest", "simulation", "paper", "live", "replay"],
            "priority": 100,
        }
    ],
}


_CAPABILITIES['feature.state_machine'].append({
    'capabilityId': 'execution.native_state_machine_position_context.v1',
    'requirementKinds': ['execution_position_state_transition'],
    'behaviorModes': ['flat_first_trigger_consumption'], 'ownershipScopes': ['native_execution_ledger'],
    'configSelector': {'executionPositionContext': 'native_flat_pending.v1'},
    'inputs': {'executionOwner': {'valueTypes': ['typed_execution_position_snapshot'],
        'clockRoles': ['decision_clock'], 'cardinality': 'one'}},
    'output': {'valueType': 'feature_set', 'clock': 'input_clock', 'cardinality': 'one_current_row'},
    'statefulness': 'partitioned_ordered_state',
    'guarantees': ['actual_applied_position', 'pending_entry_exit_context', 'current_row_only',
        'workflow_and_clock_scope', 'serialized_provider_rejected', 'reserved_fields_overridden'],
    'exclusions': ['position_inference', 'historical_position_backfill', 'paper', 'live'],
    'environmentCoverage': ['research', 'backtest', 'simulation', 'replay'], 'priority': 100,
})


_CAPABILITIES['feature.state_machine'].append({
    'capabilityId': 'market.state_machine_bar_clock.v1',
    'requirementKinds': ['market_clock_state_transition'],
    'behaviorModes': ['causal_market_warmup'], 'ownershipScopes': ['canonical_closed_bar'],
    'configSelector': {'marketClockContext': {'version': 'bar_clock.v1', 'timezone': 'America/New_York'}},
    'inputs': {'features': {'valueTypes': ['feature_set'], 'clockRoles': ['bar_start'], 'cardinality': 'many'}},
    'output': {'valueType': 'feature_set', 'clock': 'input_clock', 'cardinality': 'same_as_input'},
    'statefulness': 'partitioned_ordered_state',
    'guarantees': ['aware_utc_duration', 'ny_date_time_iso_weekday', 'reserved_fields_validated',
        'no_ledger_dependency', 'checkpoint_asset_timeframe_scope', 'unchanged_availability'],
    'exclusions': ['account_state', 'pending_orders', 'historical_position_backfill', 'calendar_bar_synthesis'],
    'environmentCoverage': ['research', 'backtest', 'simulation', 'replay'], 'priority': 100,
})


def semantic_capabilities_for(node_type: str) -> list[dict[str, Any]]:
    """Return an isolated descriptor copy for a registered node type."""

    return copy.deepcopy(_CAPABILITIES.get(str(node_type or "").strip(), []))


def semantic_capability_catalog() -> dict[str, Any]:
    """Return the complete data-only capability catalog."""

    return {
        "schemaVersion": SEMANTIC_CAPABILITY_SCHEMA_VERSION,
        "contractVersion": SEMANTIC_CAPABILITY_SCHEMA_VERSION,
        "generatedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "authority": "ati-shared-sdk.workflow_runtime.node_definitions",
        "role": "capability_facts",
        "compatibleVersions": ["semantic_binding_plan.v1", "semantic_binding_plan.v2"],
        "nodes": {
            node_type: copy.deepcopy(capabilities)
            for node_type, capabilities in sorted(_CAPABILITIES.items())
        },
    }


__all__ = [
    "SEMANTIC_CAPABILITY_SCHEMA_VERSION",
    "semantic_capabilities_for",
    "semantic_capability_catalog",
]


_CAPABILITIES['decision.signal_rule_engine'].append({
    'capabilityId': 'execution.native_entry_capacity_snapshot.v1',
    'requirementKinds': ['execution_position_admission'],
    'behaviorModes': ['one_contract_multi_entry'], 'ownershipScopes': ['native_execution_ledger'],
    'configSelector': {'entryExecutionGate': 'entry_capacity.v1'},
    'inputs': {'executionOwner': {'valueTypes': ['typed_entry_capacity_snapshot'],
        'clockRoles': ['decision_clock'], 'cardinality': 'one'}},
    'output': {'valueType': 'decision_result', 'clock': 'anchor_input', 'cardinality': 'anchor_rows'},
    'statefulness': 'snapshot_only_no_second_ledger',
    'guarantees': ['one_contract_per_lot', 'open_and_pending_share_capacity', 'single_direction',
        'opposite_signals_preserved_for_ee', 'workflow_and_clock_scope', 'serialized_provider_rejected'],
    'exclusions': ['independent_backtests', 'account_risk_budget', 'paper', 'live', 'broker_event_reconstruction'],
    'environmentCoverage': ['research', 'backtest', 'simulation', 'replay'], 'priority': 100,
})


_CAPABILITIES['feature.state_machine'].append({
    'capabilityId': 'execution.native_state_machine_entry_capacity.v1',
    'requirementKinds': ['execution_position_state_transition'],
    'behaviorModes': ['one_contract_multi_entry'], 'ownershipScopes': ['native_execution_ledger'],
    'configSelector': {'executionPositionContext': 'native_entry_capacity.v1'},
    'inputs': {'executionOwner': {'valueTypes': ['typed_entry_capacity_snapshot'],
        'clockRoles': ['decision_clock'], 'cardinality': 'one'}},
    'output': {'valueType': 'feature_set', 'clock': 'input_clock', 'cardinality': 'one_current_row'},
    'statefulness': 'partitioned_ordered_state',
    'guarantees': ['actual_applied_lots', 'pending_entry_exit_counts', 'one_contract_capacity',
        'workflow_and_clock_scope', 'serialized_provider_rejected', 'reserved_fields_overridden'],
    'exclusions': ['flat_position_spoof', 'position_inference', 'paper', 'live'],
    'environmentCoverage': ['research', 'backtest', 'simulation', 'replay'], 'priority': 100,
})

# Program identity is executable configuration, not a prose selection hint.
from ..strategy_semantics.registered_state_programs import registered_program_contract, VERSION as REGISTERED_STATE_VERSION
_registered_liquidity_contract = registered_program_contract()
_CAPABILITIES['feature.state_machine'].append({
    'capabilityId':'stateful.registered_liquidity_lifecycle.v1',
    'requirementKinds':['stateful_lifecycle'],'behaviorModes':['registered_liquidity_lifecycle'],
    'ownershipScopes':['strategy_graph'],
    'inputs':{'features':{'valueTypes':['feature_set'],'clockRoles':['decision_clock'],'cardinality':'one'}},
    'output':{'valueType':'feature_set','clock':'input_clock','cardinality':'input_rows'},
    'statefulness':'partitioned_ordered_state',
    'programRef':copy.deepcopy(_registered_liquidity_contract['programRef']),
    'configDefaults':{'version':REGISTERED_STATE_VERSION,
        'programRef':copy.deepcopy(_registered_liquidity_contract['programRef']),
        'parameters':copy.deepcopy(_registered_liquidity_contract['parameters'])},
    'declaredOutputs':list(_registered_liquidity_contract['outputs']),
    'guarantees':['versioned_pure_program','state_machine_owned_checkpoint','ordered_events','cross_before_expiry'],
    'exclusions':['order_execution','calendar_inference','implicit_rolling_reset'],
    'environmentCoverage':['research','backtest','simulation','paper','live','replay'],'priority':100,
})
