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
    assert result["reason"] == "risk-budget sizing risk distance is missing"
    assert result["metrics"]["riskDistance"] is None


def test_risk_budget_position_sizing_reports_non_positive_distance_precisely() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "risk.budget",
            "type": "risk_budget_position_sizing",
            "params": {"riskBudget": 200, "pointValue": 2},
        },
        scope="order",
        signal={"symbol": "MNQ", "side": "BUY", "riskDistance": -13.25},
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["reason"] == "risk-budget sizing risk distance must be positive"
    assert result["metrics"]["riskDistance"] == -13.25


def test_reference_stop_distance_reports_wrong_buy_side_precisely() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "risk.stop",
            "type": "reference_stop_distance_band",
            "params": {"reference": "structureExtreme", "minPoints": 1, "maxPoints": 80},
        },
        scope="preEntry",
        signal={
            "symbol": "MNQ",
            "side": "BUY",
            "entryPrice": 29_487.5,
            "referenceLevels": {"structureExtreme": 29_500.75},
        },
    )

    assert result is not None
    assert result["decision"] == "block"
    assert result["reason"] == "BUY reference stop must be below entry price"
    assert result["metrics"]["riskDistance"] == -13.25


def test_risk_budget_position_sizing_uses_buy_reference_level() -> None:
    result = evaluate_runtime_risk_rule(
        {
            "ruleId": "smc.risk.budget",
            "type": "risk_budget_position_sizing",
            "params": {
                "reference": "structureExtreme",
                "riskBudget": 200,
                "pointValue": 2,
                "maxQuantity": 1,
            },
        },
        scope="order",
        signal={
            "symbol": "MNQ",
            "side": "BUY",
            "entryPrice": 29382.75,
            "referenceLevels": {"structureExtreme": 29367.0},
        },
    )

    assert result is not None
    assert result["decision"] == "allow"
    assert result["metrics"]["riskPerUnit"] == 31.5
    assert result["metrics"]["effectiveQuantity"] == 1
