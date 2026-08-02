from __future__ import annotations

from copy import deepcopy

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.effective_runtime_plan import (
    EffectiveRuntimePlanCompileRequestV1,
    compile_effective_runtime_plan_shadow,
)
from ati_shared_sdk.common.portfolio_roi import (
    CapitalAllocationRecordV1,
    CapitalAllocationSnapshotV1,
    StrategyPnlAttributionV1,
    build_capital_allocation_snapshot,
    evaluate_portfolio_roi,
)
from ati_shared_sdk.common.portfolio_state import build_portfolio_state_snapshot
from ati_shared_sdk.common.schemas import UnifiedRuntimeContractError
from unified_runtime_fixtures import effective_plan_request_payload


def _plan():
    return compile_effective_runtime_plan_shadow(
        EffectiveRuntimePlanCompileRequestV1.model_validate(
            effective_plan_request_payload()
        )
    )


def _portfolio():
    return build_portfolio_state_snapshot(
        snapshot_id="portfolio-snapshot:u6:001",
        state_version=1,
        account_id="account:simulation:001",
        base_currency="USD",
        cash="100000",
        equity="100000",
        buying_power="200000",
        margin_used="0",
        physical_positions=[],
        strategy_allocations=[],
        position_groups=[
            {
                "schemaVersion": "position-group.v1",
                "positionGroupId": "position-group:u6:001",
                "deploymentId": "deployment:simulation:001",
                "groupType": "single_asset",
                "status": "FLAT",
                "instrumentIds": ["future:MNQ:202609:CME"],
                "allocationIds": [],
                "eventTime": "2026-08-02T08:00:00Z",
                "availableAt": "2026-08-02T08:00:01Z",
            }
        ],
        as_of="2026-08-02T08:01:00Z",
        available_at="2026-08-02T08:01:01Z",
    )


def _allocation_payload(plan_hash: str) -> dict[str, object]:
    return {
        "schemaVersion": "capital-allocation-record.v1",
        "allocationId": "capital-allocation:u6:001",
        "strategyId": "strategy:u6:001",
        "deploymentId": "deployment:simulation:001",
        "positionGroupId": "position-group:u6:001",
        "effectiveRuntimePlanHash": plan_hash,
        "allocatedCapitalDecimal": "60000",
        "allocatedMarginDecimal": "20000",
        "allocatedRiskBudgetDecimal": "5000",
        "averageCapitalUsedDecimal": "50000",
        "peakCapitalUsedDecimal": "55000",
        "averageMarginUsedDecimal": "10000",
        "peakMarginUsedDecimal": "15000",
        "effectiveFrom": "2026-08-02T00:00:00Z",
        "effectiveTo": "2026-08-03T00:00:00Z",
        "allocationMethodId": "allocation.equal-risk.v1",
        "allocationMethodVersion": "1",
    }


def _allocation_snapshot(**overrides):
    plan = overrides.pop("plan", _plan())
    portfolio = overrides.pop("portfolio", _portfolio())
    allocation = overrides.pop(
        "allocation",
        CapitalAllocationRecordV1.model_validate(
            _allocation_payload(plan.plan_hash)
        ),
    )
    return build_capital_allocation_snapshot(
        snapshot_id="capital-allocation-snapshot:u6:001",
        portfolio_snapshot=portfolio,
        effective_plans={plan.deployment_id: plan},
        allocations=[allocation],
        as_of="2026-08-02T08:02:00Z",
        available_at="2026-08-02T08:02:01Z",
        **overrides,
    )


def _attribution_payload() -> dict[str, object]:
    return {
        "schemaVersion": "strategy-pnl-attribution.v1",
        "attributionId": "pnl-attribution:u6:001",
        "capitalAllocationId": "capital-allocation:u6:001",
        "strategyId": "strategy:u6:001",
        "deploymentId": "deployment:simulation:001",
        "positionGroupId": "position-group:u6:001",
        "windowStart": "2026-08-02T00:00:00Z",
        "windowEnd": "2026-08-02T08:00:00Z",
        "grossPnlDecimal": "150",
        "feeCostDecimal": "10",
        "slippageCostDecimal": "5",
        "fundingCostDecimal": "2",
        "borrowCostDecimal": "1",
        "otherCostDecimal": "2",
        "executionShortfallDecimal": "20",
        "grossTradedNotionalDecimal": "200000",
        "netPnlDecimal": "130",
        "eventTime": "2026-08-02T08:00:00Z",
        "availableAt": "2026-08-02T08:00:01Z",
    }


def _twr_periods() -> list[dict[str, object]]:
    return [
        {
            "schemaVersion": "time-weighted-return-period.v1",
            "periodId": "twr-period:u6:001",
            "windowStart": "2026-08-02T00:00:00Z",
            "windowEnd": "2026-08-02T04:00:00Z",
            "beginningEquityDecimal": "100000",
            "endingEquityDecimal": "101000",
            "boundaryExternalFlowDecimal": "0",
            "availableAt": "2026-08-02T04:00:01Z",
        },
        {
            "schemaVersion": "time-weighted-return-period.v1",
            "periodId": "twr-period:u6:002",
            "windowStart": "2026-08-02T04:00:00Z",
            "windowEnd": "2026-08-02T08:00:00Z",
            "beginningEquityDecimal": "101000",
            "endingEquityDecimal": "102010",
            "boundaryExternalFlowDecimal": "0",
            "availableAt": "2026-08-02T08:00:01Z",
        },
    ]


def test_u6_capital_allocation_snapshot_binds_u3_and_u4_hashes() -> None:
    snapshot = _allocation_snapshot()
    round_trip = CapitalAllocationSnapshotV1.model_validate(
        snapshot.model_dump(by_alias=True, mode="json")
    )

    assert snapshot.verify_snapshot_hash() is True
    assert round_trip == snapshot
    assert snapshot.allocations[0].effective_runtime_plan_hash == _plan().plan_hash


def test_u6_roi_calculates_cost_after_pnl_twr_and_capital_metrics() -> None:
    evaluation = evaluate_portfolio_roi(
        evaluation_id="portfolio-roi-evaluation:u6:001",
        allocation_snapshot=_allocation_snapshot(),
        attributions=[_attribution_payload()],
        twr_periods=_twr_periods(),
        evaluated_at="2026-08-02T08:03:00Z",
    )
    metrics = {
        item.metric_type: item
        for item in evaluation.metrics
        if item.scope == "account"
    }

    assert evaluation.status == "COMPLETE"
    assert evaluation.shadow is True
    assert evaluation.allocation_authorized is False
    assert metrics["net_pnl"].value_decimal == "130"
    assert metrics["time_weighted_return"].value_decimal == "0.0201"
    assert metrics["return_on_average_capital"].value_decimal == "0.0026"
    assert metrics["return_on_average_margin"].value_decimal == "0.013"
    assert metrics["rorac"].value_decimal == "0.026"
    assert metrics["turnover"].value_decimal == "4"
    assert metrics["execution_shortfall_ratio"].value_decimal == "0.0001"
    assert any(
        item.scope == "strategy"
        and item.subject_id == "strategy:u6:001"
        and item.metric_type == "return_on_average_capital"
        and item.value_decimal == "0.0026"
        for item in evaluation.metrics
    )
    assert any(
        item.scope == "position_group"
        and item.metric_type == "net_pnl"
        and item.value_decimal == "130"
        for item in evaluation.metrics
    )
    assert evaluation.evaluation_hash is not None


def test_u6_roi_marks_missing_denominators_not_evaluated() -> None:
    plan = _plan()
    allocation_payload = _allocation_payload(plan.plan_hash)
    allocation_payload.update(
        {
            "allocatedMarginDecimal": "0",
            "averageMarginUsedDecimal": "0",
            "peakMarginUsedDecimal": "0",
        }
    )
    snapshot = _allocation_snapshot(
        plan=plan,
        allocation=CapitalAllocationRecordV1.model_validate(allocation_payload),
    )

    evaluation = evaluate_portfolio_roi(
        evaluation_id="portfolio-roi-evaluation:u6:partial",
        allocation_snapshot=snapshot,
        attributions=[_attribution_payload()],
        twr_periods=[],
        evaluated_at="2026-08-02T08:03:00Z",
    )

    assert evaluation.status == "PARTIAL"
    by_type = {
        item.metric_type: item
        for item in evaluation.metrics
        if item.scope == "account"
    }
    assert by_type["return_on_average_margin"].status == "NOT_EVALUATED"
    assert by_type["return_on_average_margin"].reason_code == "average_margin_unavailable"
    assert by_type["time_weighted_return"].status == "NOT_EVALUATED"


def test_u6_allocation_rejects_invalid_plan_hash_group_and_overlapping_windows() -> None:
    plan = _plan()
    invalid_plan = plan.model_copy(update={"plan_hash": "f" * 64})
    with pytest.raises(UnifiedRuntimeContractError, match="hash-valid"):
        _allocation_snapshot(plan=invalid_plan)

    missing_group = _allocation_payload(plan.plan_hash)
    missing_group["positionGroupId"] = "position-group:missing"
    with pytest.raises(UnifiedRuntimeContractError, match="position group"):
        _allocation_snapshot(
            plan=plan,
            allocation=CapitalAllocationRecordV1.model_validate(missing_group),
        )

    first = _allocation_payload(plan.plan_hash)
    second = deepcopy(first)
    second["allocationId"] = "capital-allocation:u6:002"
    with pytest.raises(ValidationError, match="must not overlap"):
        build_capital_allocation_snapshot(
            snapshot_id="capital-allocation-snapshot:u6:overlap",
            portfolio_snapshot=_portfolio(),
            effective_plans={plan.deployment_id: plan},
            allocations=[first, second],
            as_of="2026-08-02T08:02:00Z",
            available_at="2026-08-02T08:02:01Z",
        )


def test_u6_pnl_attribution_rejects_binary_float_and_incomplete_cost_equation() -> None:
    binary_float = _attribution_payload()
    binary_float["grossPnlDecimal"] = 150.0
    with pytest.raises(ValidationError, match="float"):
        StrategyPnlAttributionV1.model_validate(binary_float)

    wrong_net = _attribution_payload()
    wrong_net["netPnlDecimal"] = "131"
    with pytest.raises(ValidationError, match="minus explicit costs"):
        StrategyPnlAttributionV1.model_validate(wrong_net)


def test_u6_roi_requires_exact_allocation_coverage_and_rejects_unknown_fields() -> None:
    with pytest.raises(UnifiedRuntimeContractError, match="exactly cover"):
        evaluate_portfolio_roi(
            evaluation_id="portfolio-roi-evaluation:u6:missing",
            allocation_snapshot=_allocation_snapshot(),
            attributions=[],
            twr_periods=[],
            evaluated_at="2026-08-02T08:03:00Z",
        )

    payload = _allocation_payload(_plan().plan_hash)
    payload["allocationAuthorized"] = True
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        CapitalAllocationRecordV1.model_validate(payload)
