from __future__ import annotations

from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_risk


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
