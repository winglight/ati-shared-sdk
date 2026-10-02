from __future__ import annotations

import pytest

from ati_shared_sdk.common.strategy_v3_runtime import (
    compile_strategy_v3_risk,
    normalize_persisted_strategy_v3_risk_overlay,
)


def test_compile_strategy_v3_risk_preserves_pending_order_rules() -> None:
    compiled = compile_strategy_v3_risk(
        {
            "schemaVersion": "strategy-risk-overlay.v3",
            "rules": [
                {
                    "ruleId": "pending.ttl",
                    "ruleType": "pending_order_max_age",
                    "subjectScope": "order_intent",
                    "phase": "pending_order",
                    "action": "block",
                    "hardConstraint": True,
                    "params": {"maxAgeBars": 6},
                },
                {
                    "ruleId": "pending.reference",
                    "ruleType": "pending_order_reference_invalidation",
                    "subjectScope": "order_intent",
                    "phase": "pending_order",
                    "action": "block",
                    "hardConstraint": True,
                    "params": {"reference": "structureExtreme"},
                },
            ],
        }
    )

    assert [rule["ruleId"] for rule in compiled["rules"]["pendingOrder"]] == [
        "pending.ttl",
        "pending.reference",
    ]


def test_compile_empty_strategy_v3_risk_exposes_pending_order_group() -> None:
    assert compile_strategy_v3_risk({})["rules"]["pendingOrder"] == []


def test_compile_strategy_v3_risk_maps_pre_trade_position_limits() -> None:
    compiled = compile_strategy_v3_risk(
        {
            "schemaVersion": "strategy-risk-overlay.v3",
            "rules": [
                {
                    "ruleId": "single-position",
                    "ruleType": "max_symbol_position",
                    "subjectScope": "position_group",
                    "phase": "pre_trade",
                    "action": "block",
                    "hardConstraint": True,
                    "params": {"maxSymbolPosition": 1},
                }
            ],
        }
    )

    assert compiled["rules"]["position"] == [
        {
            "ruleId": "single-position",
            "type": "max_symbol_position",
            "enabled": True,
            "action": "block",
            "hardConstraint": True,
            "params": {"maxSymbolPosition": 1},
        }
    ]


def test_normalize_persisted_strategy_v3_risk_overlay_upgrades_known_binding() -> None:
    normalized = normalize_persisted_strategy_v3_risk_overlay(
        {
            "schemaVersion": "strategy-risk-overlay.v3",
            "rules": [
                {
                    "ruleId": "single-position",
                    "ruleType": "max_symbol_position",
                    "subjectScope": "order_intent",
                    "phase": "continuous",
                    "action": "block",
                    "params": {"maxSymbolPosition": 2},
                },
                {
                    "ruleId": "future-rule",
                    "ruleType": "future_rule",
                    "subjectScope": "strategy_portfolio",
                    "phase": "continuous",
                    "action": "block",
                    "params": {"value": 3},
                },
            ],
        }
    )

    assert normalized["rules"][0]["subjectScope"] == "position_group"
    assert normalized["rules"][0]["phase"] == "pre_trade"
    assert normalized["rules"][0]["params"] == {"maxSymbolPosition": 2}
    assert normalized["rules"][1]["subjectScope"] == "strategy_portfolio"
    assert normalized["rules"][1]["phase"] == "continuous"


def test_compile_strategy_v3_risk_still_rejects_new_noncanonical_binding() -> None:
    with pytest.raises(ValueError, match="requires position_group/pre_trade"):
        compile_strategy_v3_risk(
            {
                "schemaVersion": "strategy-risk-overlay.v3",
                "rules": [
                    {
                        "ruleId": "single-position",
                        "ruleType": "max_symbol_position",
                        "subjectScope": "order_intent",
                        "phase": "continuous",
                        "action": "block",
                        "params": {"maxSymbolPosition": 2},
                    }
                ],
            }
        )


def test_compile_strategy_v3_risk_preserves_portfolio_position_count() -> None:
    compiled = compile_strategy_v3_risk(
        {
            "schemaVersion": "strategy-risk-overlay.v3",
            "rules": [
                {
                    "ruleId": "one-open-position",
                    "ruleType": "max_open_positions",
                    "subjectScope": "position_group",
                    "phase": "pre_trade",
                    "action": "block",
                    "hardConstraint": True,
                    "params": {"maxOpenPositions": 1},
                }
            ],
        }
    )

    assert compiled["rules"]["position"] == [
        {
            "ruleId": "one-open-position",
            "type": "max_open_positions",
            "enabled": True,
            "action": "block",
            "hardConstraint": True,
            "params": {"maxOpenPositions": 1},
        }
    ]


def test_compile_strategy_v3_risk_requires_max_symbol_position_parameter_name() -> None:
    with pytest.raises(ValueError, match="requires positive params.maxSymbolPosition"):
        compile_strategy_v3_risk(
            {
                "schemaVersion": "strategy-risk-overlay.v3",
                "rules": [
                    {
                        "ruleId": "max-symbol-position",
                        "ruleType": "max_symbol_position",
                        "subjectScope": "position_group",
                        "phase": "pre_trade",
                        "action": "block",
                        "hardConstraint": True,
                        "params": {"maxOpenPositions": 1},
                    }
                ],
            }
        )

@pytest.mark.parametrize('params', [
    {'maxHoldingBars': 2}, {'maxHoldingSeconds': 120},
    {'maxHoldingBars': 2, 'maxHoldingSeconds': 120},
])
def test_v3_max_holding_parameters_match_runtime_and_catalog(params):
    from jsonschema import validate
    from ati_shared_sdk.common.risk_ee_spec import build_strategy_exit_lifecycle_v3_json_schema
    from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
    raw = {'schemaVersion': 'strategy-exit-lifecycle.v3', 'rules': [{
        'ruleId': 'holding', 'layer': 'risk', 'semantic': 'time_stop.max_holding',
        'enabled': True, 'triggerParams': params,
    }]}
    validate(raw, build_strategy_exit_lifecycle_v3_json_schema())
    assert compile_strategy_v3_exit(raw, timeframe='1d').strategy_ee_spec.layers.risk[0].params == params


def test_unknown_v3_max_holding_parameter_rejected_at_all_boundaries():
    from jsonschema import validate, ValidationError
    from ati_shared_sdk.common.risk_ee_spec import build_strategy_exit_lifecycle_v3_json_schema
    from ati_shared_sdk.common.spec_layering import StrategyExitLifecycleV3
    from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit
    raw = {'schemaVersion': 'strategy-exit-lifecycle.v3', 'rules': [{
        'ruleId': 'holding', 'layer': 'risk', 'semantic': 'time_stop.max_holding',
        'enabled': True, 'triggerParams': {'maxHoldingBars': 2, 'unknownAcceptanceField': 3},
    }]}
    with pytest.raises(ValueError, match='unsupported trigger parameter'):
        StrategyExitLifecycleV3.model_validate(raw)
    with pytest.raises(ValueError, match='unsupported trigger parameter'):
        compile_strategy_v3_exit(raw, timeframe='1d')
    with pytest.raises(ValidationError):
        validate(raw, build_strategy_exit_lifecycle_v3_json_schema())
