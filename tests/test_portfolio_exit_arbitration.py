from __future__ import annotations

from copy import deepcopy

import pytest

from ati_shared_sdk.common.portfolio_exit_arbitration import (
    PortfolioMitigationPlanV1,
    arbitrate_portfolio_exit_intents,
    build_portfolio_exit_intent,
    derive_continuous_operating_state,
)
from ati_shared_sdk.common.portfolio_projection import project_worst_case_portfolio
from ati_shared_sdk.common.portfolio_risk import RiskSubjectRefV1, build_portfolio_risk_policy
from ati_shared_sdk.common.portfolio_risk_evaluator import evaluate_portfolio_risk_shadow
from ati_shared_sdk.common.portfolio_state import build_portfolio_state_snapshot

AS_OF = "2026-08-02T01:01:00Z"


def _position(quantity: str = "3") -> dict:
    return {
        "schemaVersion": "position.v2",
        "positionId": "position:mnq",
        "instrumentId": "instrument:MNQ",
        "executionTargetId": "execution-target:paper:1",
        "quantityDecimal": quantity,
        "averagePriceDecimal": "20000",
        "realizedPnlDecimal": "0",
        "unrealizedPnlDecimal": "0",
        "settlementCurrency": "USD",
        "eventTime": "2026-08-02T01:00:00Z",
        "availableAt": "2026-08-02T01:00:01Z",
    }


def _allocation(name: str, deployment: str, group: str, quantity: str) -> dict:
    return {
        "schemaVersion": "allocation.v1",
        "allocationId": f"allocation:{name}",
        "deploymentId": deployment,
        "positionGroupId": group,
        "instrumentId": "instrument:MNQ",
        "quantityDecimal": quantity,
        "costBasisDecimal": "20000",
        "realizedPnlDecimal": "0",
        "eventTime": "2026-08-02T01:00:00Z",
        "availableAt": "2026-08-02T01:00:01Z",
    }


def _group(name: str, deployment: str) -> dict:
    return {
        "schemaVersion": "position-group.v1",
        "positionGroupId": f"position-group:{name}",
        "deploymentId": deployment,
        "groupType": "single_asset",
        "status": "OPEN",
        "instrumentIds": ["instrument:MNQ"],
        "allocationIds": [f"allocation:{name}"],
        "eventTime": "2026-08-02T01:00:00Z",
        "availableAt": "2026-08-02T01:00:01Z",
    }


def _working() -> dict:
    return {
        "schemaVersion": "portfolio-working-order.v1",
        "commandId": "command:a:working",
        "clientOrderId": "client-order:a:working",
        "strategyIntentId": "strategy-intent:a:working",
        "deploymentId": "deployment:a",
        "positionGroupId": "position-group:a",
        "instrumentId": "instrument:MNQ",
        "side": "BUY",
        "remainingQuantityDecimal": "1",
        "worstCasePriceDecimal": "20100",
        "priceMultiplierDecimal": "2",
        "reduceOnly": False,
        "status": "WORKING",
        "eventTime": "2026-08-02T01:00:40Z",
        "availableAt": "2026-08-02T01:00:41Z",
    }


def _snapshot(**overrides):
    payload = {
        "snapshot_id": "portfolio-snapshot:exit:1",
        "state_version": 1,
        "account_id": "account:paper:1",
        "base_currency": "USD",
        "cash": "100000",
        "equity": "100000",
        "buying_power": "200000",
        "margin_used": "1000",
        "physical_positions": [_position()],
        "strategy_allocations": [
            _allocation("a", "deployment:a", "position-group:a", "1"),
            _allocation("b", "deployment:b", "position-group:b", "2"),
        ],
        "position_groups": [
            _group("a", "deployment:a"),
            _group("b", "deployment:b"),
        ],
        "working_orders": [_working()],
        "prices": [
            {
                "schemaVersion": "portfolio-price.v1",
                "instrumentId": "instrument:MNQ",
                "priceDecimal": "20000",
                "priceMultiplierDecimal": "2",
                "settlementCurrency": "USD",
                "sourceId": "mark:MNQ",
                "eventTime": "2026-08-02T01:00:30Z",
                "availableAt": "2026-08-02T01:00:31Z",
            }
        ],
        "price_freshness_seconds": {"instrument:MNQ": 120},
        "as_of": AS_OF,
        "available_at": "2026-08-02T01:01:01Z",
    }
    payload.update(overrides)
    return build_portfolio_state_snapshot(**payload)


def _intent(intent_id: str, source_scope: str, targets: dict[str, str], **overrides):
    payload = {
        "intentId": intent_id,
        "sourceScope": source_scope,
        "triggerClass": "risk",
        "accountId": "account:paper:1",
        "targetAllocationQuantityDecimal": targets,
        "reasonCode": "RISK_REDUCTION",
        "eventTime": "2026-08-02T01:01:10Z",
        "availableAt": "2026-08-02T01:01:11Z",
    }
    payload.update(overrides)
    return build_portfolio_exit_intent(**payload)


def _continuous_evaluation(snapshot, *, action: str, limit: str):
    policy = build_portfolio_risk_policy(
        policy_id="portfolio-risk:continuous:1",
        version="1",
        rules=[
            {
                "schemaVersion": "portfolio-risk-rule.v1",
                "ruleId": "rule:continuous:gross",
                "ruleType": "max_gross_exposure",
                "subjectScope": "account_portfolio",
                "phase": "continuous",
                "action": action,
                "hardConstraint": True,
                "params": {"limitDecimal": limit},
                "sourcePolicyId": "portfolio-risk:continuous:1",
                "sourcePolicyVersion": "1",
            }
        ],
    )
    projection = project_worst_case_portfolio(
        projection_id="projection:continuous:1",
        snapshot=snapshot,
        requested_exposures=[],
    )
    return evaluate_portfolio_risk_shadow(
        evaluation_id="risk-evaluation:continuous:1",
        snapshot=snapshot,
        projection=projection,
        policy=policy,
        subject=RiskSubjectRefV1(
            schemaVersion="risk-subject-ref.v1",
            subjectScope="account_portfolio",
            subjectId="account-portfolio:paper:1",
            accountId="account:paper:1",
        ),
        phase="continuous",
    )


def test_strategy_asset_and_portfolio_intents_merge_to_one_physical_target() -> None:
    snapshot = _snapshot()
    strategy = _intent(
        "exit-intent:strategy:a",
        "strategy_ee",
        {"allocation:a": "0.5"},
        deploymentId="deployment:a",
        positionGroupId="position-group:a",
    )
    asset = _intent(
        "exit-intent:asset:mnq",
        "asset_ee",
        {"allocation:a": "0", "allocation:b": "1"},
        instrumentId="instrument:MNQ",
        cancelWorkingOrderIds=["command:a:working"],
    )
    portfolio = _intent(
        "exit-intent:portfolio:1",
        "portfolio_mitigation",
        {"allocation:b": "0"},
    )
    expected = arbitrate_portfolio_exit_intents(
        plan_id="mitigation-plan:1",
        snapshot=snapshot,
        intents=[strategy, asset, portfolio],
        as_of="2026-08-02T01:01:20Z",
    )
    reordered = arbitrate_portfolio_exit_intents(
        plan_id="mitigation-plan:1",
        snapshot=snapshot,
        intents=[portfolio, strategy, asset],
        as_of="2026-08-02T01:01:20Z",
    )

    assert expected.target_allocation_quantity_decimal == {
        "allocation:a": "0",
        "allocation:b": "0",
    }
    assert expected.target_physical_quantity_decimal == {"instrument:MNQ": "0"}
    assert expected.cancel_working_order_ids == ["command:a:working"]
    assert expected.allocation_target_sources["allocation:a"] == [
        "exit-intent:asset:mnq",
        "exit-intent:strategy:a",
    ]
    assert expected.shadow is True
    assert expected.execution_authorized is False
    assert reordered.plan_hash == expected.plan_hash


def test_strategy_and_asset_ownership_are_enforced() -> None:
    snapshot = _snapshot()
    foreign = _intent(
        "exit-intent:strategy:foreign",
        "strategy_ee",
        {"allocation:b": "0"},
        deploymentId="deployment:a",
    )
    with pytest.raises(ValueError, match="another deployment"):
        arbitrate_portfolio_exit_intents(
            plan_id="mitigation-plan:foreign",
            snapshot=snapshot,
            intents=[foreign],
            as_of="2026-08-02T01:01:20Z",
        )

    wrong_asset = _intent(
        "exit-intent:asset:foreign",
        "asset_ee",
        {"allocation:a": "0"},
        instrumentId="instrument:MES",
    )
    with pytest.raises(ValueError, match="another instrument"):
        arbitrate_portfolio_exit_intents(
            plan_id="mitigation-plan:wrong-asset",
            snapshot=snapshot,
            intents=[wrong_asset],
            as_of="2026-08-02T01:01:20Z",
        )


@pytest.mark.parametrize("target", ["2", "-1"])
def test_exit_target_cannot_increase_or_reverse_allocation(target: str) -> None:
    intent = _intent(
        "exit-intent:invalid-target",
        "strategy_ee",
        {"allocation:a": target},
        deploymentId="deployment:a",
    )
    with pytest.raises(ValueError, match="reduce without increasing or reversing"):
        arbitrate_portfolio_exit_intents(
            plan_id="mitigation-plan:invalid-target",
            snapshot=_snapshot(),
            intents=[intent],
            as_of="2026-08-02T01:01:20Z",
        )


def test_continuous_risk_transitions_only_tighten_operating_state() -> None:
    active = _snapshot()
    halt = _continuous_evaluation(active, action="halt", limit="1")
    block = _continuous_evaluation(active, action="block", limit="1")
    allow = _continuous_evaluation(active, action="halt", limit="999999")

    assert derive_continuous_operating_state("ACTIVE", halt) == "HALTED"
    assert derive_continuous_operating_state("ACTIVE", block) == "REDUCING"
    assert derive_continuous_operating_state("REDUCING", allow) == "REDUCING"
    assert derive_continuous_operating_state("HALTED", allow) == "HALTED"


def test_intent_and_plan_hashes_fail_closed() -> None:
    intent = _intent(
        "exit-intent:hash",
        "strategy_ee",
        {"allocation:a": "0"},
        deploymentId="deployment:a",
    )
    payload = intent.model_dump(mode="json", by_alias=True)
    payload["targetAllocationQuantityDecimal"]["allocation:a"] = "0.5"
    with pytest.raises(ValueError, match="intentHash"):
        type(intent).model_validate(payload)

    plan = arbitrate_portfolio_exit_intents(
        plan_id="mitigation-plan:hash",
        snapshot=_snapshot(),
        intents=[intent],
        as_of="2026-08-02T01:01:20Z",
    )
    plan_payload = deepcopy(plan.model_dump(mode="json", by_alias=True))
    plan_payload["executionAuthorized"] = True
    with pytest.raises(ValueError):
        PortfolioMitigationPlanV1.model_validate(plan_payload)
