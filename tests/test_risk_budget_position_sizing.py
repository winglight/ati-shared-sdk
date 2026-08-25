from __future__ import annotations

from ati_shared_sdk.common.risk_runtime import evaluate_runtime_risk_rule


def test_risk_budget_position_sizing_uses_point_value_resolver() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "risk.budget",
            "type": "risk_budget_position_sizing",
            "params": {"riskBudget": 200, "maxQuantity": 1},
        },
        scope="order",
        signal={"symbol": "MNQ", "side": "BUY", "riskDistance": 40},
        point_value_resolver=lambda symbol: 2.0 if symbol == "MNQ" else None,
    )

    assert result is not None
    assert result["decision"] == "allow"
    assert result["metrics"]["riskPerUnit"] == 80.0
    assert result["metrics"]["effectiveQuantity"] == 1


def test_risk_budget_position_sizing_still_blocks_without_stop_distance() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "risk.budget",
            "type": "risk_budget_position_sizing",
            "params": {"riskBudget": 200},
        },
        scope="order",
        signal={"symbol": "MNQ", "side": "BUY"},
        point_value_resolver=lambda _symbol: 2.0,
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["reason"] == "risk-budget sizing inputs are incomplete"
    assert result["metrics"]["riskDistance"] is None
