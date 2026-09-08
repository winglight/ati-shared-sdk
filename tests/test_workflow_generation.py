from __future__ import annotations

from copy import deepcopy

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.workflow_generation import (
    WORKFLOW_GENERATION_CONTRACT_VERSION,
    materialize_strategy_v3_runtime_specs,
    strategy_v3_workflow_runtime_defaults,
)
from ati_shared_sdk.common.workflow_runtime.llm_contract import (
    WORKFLOW_SCHEMA_VERSION,
    build_workflow_llm_contract,
)


@pytest.mark.parametrize("operation", ["generate", "research_generate"])
def test_workflow_generation_contract_requires_top_level_schema_version(
    operation: str,
) -> None:
    contract = build_workflow_llm_contract(
        operation=operation,
        target_workflow_id="wf-contract",
        target_workflow_name="Contract workflow",
        workflow_schema={},
        node_registry=[],
        input_attachment_roles={},
    )

    assert contract["output"]["shape"]["workflow"]["schemaVersion"] == (
        WORKFLOW_SCHEMA_VERSION
    )
    identity_rules = contract["rules"]["identityAndVersioning"]
    assert any("Every complete workflow object must include schemaVersion" in rule for rule in identity_rules)


def test_missing_runtime_specs_use_one_canonical_baseline() -> None:
    workflow = materialize_strategy_v3_runtime_specs(
        {"specLayeringMode": "strategy_v3"},
        defaults=strategy_v3_workflow_runtime_defaults(),
    )

    assert workflow["runtimeSpecs"] == strategy_v3_workflow_runtime_defaults()["runtimeSpecs"]
    assert workflow["simulationSpec"] == strategy_v3_workflow_runtime_defaults()["simulationSpec"]
    assert (
        workflow["metadata"]["workflowGenerationContractVersion"]
        == WORKFLOW_GENERATION_CONTRACT_VERSION
    )


def test_model_generated_v3_specs_are_preserved() -> None:
    defaults = strategy_v3_workflow_runtime_defaults()
    generated = deepcopy(defaults)
    generated["specLayeringMode"] = "strategy_v3"
    generated["runtimeSpecs"]["eeSpec"]["rules"][0]["triggerParams"]["value"] = 2.5

    workflow = materialize_strategy_v3_runtime_specs(generated, defaults=defaults)

    assert workflow["runtimeSpecs"]["eeSpec"]["rules"][0]["triggerParams"]["value"] == 2.5


def test_known_legacy_exit_shape_is_migrated_before_validation() -> None:
    defaults = strategy_v3_workflow_runtime_defaults()
    workflow = materialize_strategy_v3_runtime_specs(
        {
            "specLayeringMode": "strategy_v3",
            "runtimeSpecs": {
                "eeSpec": {
                    "enabled": True,
                    "rules": [
                        {
                            "ruleId": "fallback_trailing_stop",
                            "enabled": True,
                            "type": "trailing_stop.atr",
                            "params": {"activateAtRR": 0, "atrMultiple": 1, "riskRatio": 2},
                        }
                    ],
                }
            },
        },
        defaults=defaults,
    )

    assert workflow["runtimeSpecs"]["eeSpec"] == {
        "schemaVersion": "strategy-exit-lifecycle.v3",
        "rules": [
            {
                "ruleId": "fallback_trailing_stop",
                "layer": "profit",
                "semantic": "trailing_stop.atr",
                "enabled": True,
                "triggerParams": {"activateAtRR": 0, "atrMultiple": 1, "riskRatio": 2},
            }
        ],
    }


def test_known_legacy_risk_shape_is_migrated_before_validation() -> None:
    defaults = strategy_v3_workflow_runtime_defaults()
    workflow = materialize_strategy_v3_runtime_specs(
        {
            "specLayeringMode": "strategy_v3",
            "runtimeSpecs": {
                "riskSpec": {
                    "enabled": True,
                    "rules": [
                        {
                            "ruleId": "single_open_amzn",
                            "type": "QuantityLessThan",
                            "appliesTo": "entry",
                            "params": {"quantityLessThan": 1},
                        }
                    ],
                }
            },
        },
        defaults=defaults,
    )

    assert workflow["runtimeSpecs"]["riskSpec"] == {
        "schemaVersion": "strategy-risk-overlay.v3",
        "rules": [
            {
                "ruleId": "single_open_amzn",
                "ruleType": "max_symbol_position",
                "subjectScope": "position_group",
                "phase": "pre_trade",
                "action": "block",
                "hardConstraint": True,
                "params": {"maxSymbolPosition": 1},
            }
        ],
    }


def test_mislabeled_v3_legacy_risk_rules_fail_closed() -> None:
    defaults = strategy_v3_workflow_runtime_defaults()
    with pytest.raises(ValidationError):
        materialize_strategy_v3_runtime_specs(
            {
                "specLayeringMode": "strategy_v3",
                "runtimeSpecs": {
                    "riskSpec": {
                        "schemaVersion": "strategy-risk-overlay.v3",
                        "rules": [
                            {
                                "ruleId": "daily_trade_limit",
                                "type": "daily_trade_limit",
                                "enabled": True,
                                "params": {"maxTradesPerDay": 3},
                            }
                        ],
                    }
                },
            },
            defaults=defaults,
        )


@pytest.mark.parametrize(
    "legacy_type",
    ["position.single_symbol_quantity", "single_symbol_position_quantity"],
)
def test_single_symbol_position_quantity_aliases_are_migrated(legacy_type: str) -> None:
    defaults = strategy_v3_workflow_runtime_defaults()
    workflow = materialize_strategy_v3_runtime_specs(
        {
            "specLayeringMode": "strategy_v3",
            "runtimeSpecs": {
                "riskSpec": {
                    "enabled": True,
                    "rules": [
                        {
                            "ruleId": "single_position",
                            "type": legacy_type,
                            "params": {"quantityLessThan": 1},
                        }
                    ],
                }
            },
        },
        defaults=defaults,
    )

    assert workflow["runtimeSpecs"]["riskSpec"]["rules"][0]["ruleType"] == "max_symbol_position"
    assert workflow["runtimeSpecs"]["riskSpec"]["rules"][0]["params"] == {"maxSymbolPosition": 1}


def test_unknown_legacy_risk_shape_is_not_silently_replaced() -> None:
    defaults = strategy_v3_workflow_runtime_defaults()

    with pytest.raises(ValueError, match="executable type is unknown"):
        materialize_strategy_v3_runtime_specs(
            {
                "specLayeringMode": "strategy_v3",
                "runtimeSpecs": {
                    "riskSpec": {
                        "enabled": True,
                        "rules": [{"ruleId": "mystery", "type": "InventedLimit"}],
                    }
                },
            },
            defaults=defaults,
        )


def test_non_equivalent_legacy_risk_rule_uses_safe_defaults_with_warning() -> None:
    defaults = strategy_v3_workflow_runtime_defaults()
    workflow = materialize_strategy_v3_runtime_specs(
        {
            "specLayeringMode": "strategy_v3",
            "runtimeSpecs": {
                "riskSpec": {
                    "enabled": True,
                    "rules": [
                        {
                            "ruleId": "one_percent_account_risk",
                            "type": "order_risk.max_account_risk",
                            "enabled": True,
                            "params": {"maxRiskFraction": 0.01},
                        }
                    ],
                }
            },
        },
        defaults=defaults,
    )

    assert workflow["runtimeSpecs"]["riskSpec"] == defaults["runtimeSpecs"]["riskSpec"]
    assert workflow["metadata"]["workflowGenerationMigrationWarnings"] == [
        "Omitted non-executable legacy risk rule order_risk.max_account_risk: "
        "no semantics-preserving Strategy Risk V3 mapping exists."
    ]


def test_mixed_legacy_risk_output_keeps_executable_rule_and_records_omissions() -> None:
    defaults = strategy_v3_workflow_runtime_defaults()
    workflow = materialize_strategy_v3_runtime_specs(
        {
            "specLayeringMode": "strategy_v3",
            "runtimeSpecs": {
                "riskSpec": {
                    "enabled": True,
                    "rules": [
                        {
                            "ruleId": "single_position",
                            "type": "single_symbol_position_quantity",
                            "params": {"quantityLessThan": 1},
                        },
                        {
                            "ruleId": "minimum_quantity",
                            "type": "order.quantity_minimum",
                            "params": {"minimumQuantity": 1},
                        },
                        {
                            "ruleId": "percent_risk",
                            "type": "order.risk_percent_equity",
                            "params": {"riskFraction": 0.01},
                        },
                    ],
                }
            },
        },
        defaults=defaults,
    )

    assert [item["ruleType"] for item in workflow["runtimeSpecs"]["riskSpec"]["rules"]] == [
        "max_symbol_position"
    ]
    warnings = workflow["metadata"]["workflowGenerationMigrationWarnings"]
    assert len(warnings) == 2
    assert "order.quantity_minimum" in warnings[0]
    assert "order.risk_percent_equity" in warnings[1]


def test_generated_risk_management_spec_v3_shape_is_boundedly_migrated() -> None:
    defaults = strategy_v3_workflow_runtime_defaults()
    workflow = materialize_strategy_v3_runtime_specs(
        {
            "specLayeringMode": "strategy_v3",
            "runtimeSpecs": {
                "riskSpec": {
                    "schemaVersion": "risk_management_spec.v3",
                    "enabled": True,
                    "rules": [
                        {
                            "ruleId": "risk_one_percent",
                            "type": "order_risk_fraction",
                            "enabled": True,
                            "params": {"maxRiskFraction": 0.01},
                        },
                        {
                            "ruleId": "single_open_amzn",
                            "type": "single_symbol_position_quantity",
                            "enabled": True,
                            "params": {"maxPosition": 100},
                        },
                    ],
                }
            },
        },
        defaults=defaults,
    )

    assert workflow["runtimeSpecs"]["riskSpec"] == {
        "schemaVersion": "strategy-risk-overlay.v3",
        "rules": [
            {
                "ruleId": "single_open_amzn",
                "ruleType": "max_symbol_position",
                "subjectScope": "position_group",
                "phase": "pre_trade",
                "action": "block",
                "hardConstraint": True,
                "params": {"maxSymbolPosition": 100},
            }
        ],
    }
    assert workflow["metadata"]["workflowGenerationMigrationWarnings"] == [
        "Omitted non-executable legacy risk rule order_risk_fraction: "
        "no semantics-preserving Strategy Risk V3 mapping exists."
    ]


def test_ambiguous_single_position_rule_is_not_guessed_as_one_unit() -> None:
    defaults = strategy_v3_workflow_runtime_defaults()

    with pytest.raises(
        ValueError,
        match="requires a positive maxSymbolPosition before migration",
    ):
        materialize_strategy_v3_runtime_specs(
            {
                "specLayeringMode": "strategy_v3",
                "runtimeSpecs": {
                    "riskSpec": {
                        "schemaVersion": "risk_management_spec.v3",
                        "rules": [
                            {
                                "ruleId": "single_open_amzn",
                                "type": "single_symbol_position_quantity",
                                "enabled": True,
                                "params": {"allowPyramiding": False},
                            }
                        ],
                    }
                },
            },
            defaults=defaults,
        )


def test_early_generated_runtime_envelopes_are_migrated_together() -> None:
    defaults = strategy_v3_workflow_runtime_defaults()
    workflow = materialize_strategy_v3_runtime_specs(
        {
            "specLayeringMode": "strategy_v3",
            "runtimeSpecs": {
                "riskSpec": defaults["runtimeSpecs"]["riskSpec"],
                "eeSpec": {
                    "schemaVersion": "exit_engine_spec.v3",
                    "enabled": True,
                    "rules": [
                        {
                            "ruleId": "reverse",
                            "type": "reverse_signal.close_position",
                            "enabled": True,
                            "params": {"side": "long"},
                        },
                        {
                            "ruleId": "atr_stop",
                            "type": "hard_stop.reference_price",
                            "enabled": True,
                            "params": {
                                "referencePrice": "entry_price",
                                "offsetFeature": "atr14",
                                "offsetMultiplier": 2,
                                "trigger": "stop_market",
                            },
                        },
                    ],
                },
                "orderSpec": {
                    "schemaVersion": "order_spec.v3",
                    "enabled": True,
                    "entry": {"orderType": "market", "timeInForce": "day"},
                    "exit": {"orderType": "market", "timeInForce": "day"},
                },
            },
            "simulationSpec": {"enabled": True, "mode": "research"},
        },
        defaults=defaults,
    )

    assert [item["semantic"] for item in workflow["runtimeSpecs"]["eeSpec"]["rules"]] == [
        "reverse_signal.reduce_then_close",
        "hard_stop.atr_multiple",
    ]
    assert workflow["runtimeSpecs"]["eeSpec"]["rules"][1]["triggerParams"] == {
        "mode": "atr_multiple",
        "unit": "atr",
        "value": 2,
        "atrPeriod": 14,
        "orderType": "stop_market",
    }
    assert workflow["runtimeSpecs"]["orderSpec"] == {
        "schemaVersion": "strategy-execution-preference.v3",
        "preferences": [
            {
                "preferenceType": "order_style",
                "sourcePath": "orderSpec.entry.mode",
                "value": "market",
            },
            {
                "preferenceType": "time_in_force",
                "sourcePath": "orderSpec.entry.timeInForce",
                "value": "day",
            },
            {
                "preferenceType": "order_style",
                "sourcePath": "orderSpec.exit.mode",
                "value": "market",
            },
            {
                "preferenceType": "time_in_force",
                "sourcePath": "orderSpec.exit.timeInForce",
                "value": "day",
            },
        ],
    }
    assert workflow["simulationSpec"] == {
        "schemaVersion": "strategy-validation-requirements.v3",
        "requirements": [],
    }


def test_prompt_order_policy_v1_is_migrated_without_owning_risk_or_sizing() -> None:
    defaults = strategy_v3_workflow_runtime_defaults()
    workflow = materialize_strategy_v3_runtime_specs(
        {
            "specLayeringMode": "strategy_v3",
            "runtimeSpecs": {
                **defaults["runtimeSpecs"],
                "orderSpec": {
                    "schemaVersion": "strategy-order-policy.v1",
                    "entry": {
                        "orderType": "market",
                        "timeInForce": "day",
                        "positionSizing": {"mode": "fixed", "quantity": 1},
                    },
                    "exit": {"orderType": "market", "timeInForce": "day"},
                    "protectiveStop": {
                        "orderType": "stop",
                        "distancePercent": 2,
                    },
                    "liveTradingEnabled": False,
                },
            },
            "simulationSpec": defaults["simulationSpec"],
        },
        defaults=defaults,
    )

    assert workflow["runtimeSpecs"]["orderSpec"] == {
        "schemaVersion": "strategy-execution-preference.v3",
        "preferences": [
            {
                "preferenceType": "order_style",
                "sourcePath": "orderSpec.entry.mode",
                "value": "market",
            },
            {
                "preferenceType": "time_in_force",
                "sourcePath": "orderSpec.entry.timeInForce",
                "value": "day",
            },
            {
                "preferenceType": "order_style",
                "sourcePath": "orderSpec.exit.mode",
                "value": "market",
            },
            {
                "preferenceType": "time_in_force",
                "sourcePath": "orderSpec.exit.timeInForce",
                "value": "day",
            },
        ],
    }
    warnings = workflow["metadata"]["workflowGenerationMigrationWarnings"]
    assert any("strategy-order-policy.v1" in item for item in warnings)


def test_reverse_signal_close_alias_is_canonicalized_before_validation() -> None:
    defaults = strategy_v3_workflow_runtime_defaults()
    generated = deepcopy(defaults)
    generated["specLayeringMode"] = "strategy_v3"
    generated["runtimeSpecs"]["eeSpec"] = {
        "schemaVersion": "strategy-exit-lifecycle.v3",
        "rules": [
            {
                "ruleId": "source-exit",
                "layer": "state",
                "semantic": "reverse_signal.close",
                "enabled": True,
                "triggerParams": {"policy": "close_only"},
            }
        ],
    }

    workflow = materialize_strategy_v3_runtime_specs(generated, defaults=defaults)

    assert workflow["runtimeSpecs"]["eeSpec"]["rules"][0]["semantic"] == (
        "reverse_signal.reduce_then_close"
    )


def test_invalid_generated_spec_is_not_silently_replaced() -> None:
    defaults = strategy_v3_workflow_runtime_defaults()

    with pytest.raises(ValidationError):
        materialize_strategy_v3_runtime_specs(
            {
                "specLayeringMode": "strategy_v3",
                "runtimeSpecs": {"riskSpec": {"schemaVersion": "unsupported", "rules": []}},
            },
            defaults=defaults,
        )
