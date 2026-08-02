from __future__ import annotations

from copy import deepcopy

import pytest

from ati_shared_sdk.common.portfolio_projection import (
    ProjectedPortfolioV1,
    project_worst_case_portfolio,
)
from ati_shared_sdk.common.portfolio_state import build_portfolio_state_snapshot

AS_OF = "2026-08-02T01:01:00Z"


def _position() -> dict:
    return {
        "schemaVersion": "position.v2",
        "positionId": "position:mnq",
        "instrumentId": "instrument:MNQ",
        "executionTargetId": "execution-target:paper:1",
        "quantityDecimal": "1",
        "averagePriceDecimal": "20000",
        "realizedPnlDecimal": "0",
        "unrealizedPnlDecimal": "0",
        "settlementCurrency": "USD",
        "eventTime": "2026-08-02T01:00:00Z",
        "availableAt": "2026-08-02T01:00:01Z",
    }


def _allocation() -> dict:
    return {
        "schemaVersion": "allocation.v1",
        "allocationId": "allocation:mnq",
        "deploymentId": "deployment:mnq:1",
        "positionGroupId": "position-group:mnq:1",
        "instrumentId": "instrument:MNQ",
        "quantityDecimal": "1",
        "costBasisDecimal": "20000",
        "realizedPnlDecimal": "0",
        "eventTime": "2026-08-02T01:00:00Z",
        "availableAt": "2026-08-02T01:00:01Z",
    }


def _group() -> dict:
    return {
        "schemaVersion": "position-group.v1",
        "positionGroupId": "position-group:mnq:1",
        "deploymentId": "deployment:mnq:1",
        "groupType": "single_asset",
        "status": "OPEN",
        "instrumentIds": ["instrument:MNQ"],
        "allocationIds": ["allocation:mnq"],
        "eventTime": "2026-08-02T01:00:00Z",
        "availableAt": "2026-08-02T01:00:01Z",
    }


def _working(*, side: str = "SELL", reduce_only: bool = False) -> dict:
    return {
        "schemaVersion": "portfolio-working-order.v1",
        "commandId": "command:working:1",
        "clientOrderId": "client-order:working:1",
        "strategyIntentId": "strategy-intent:working:1",
        "deploymentId": "deployment:mnq:1",
        "positionGroupId": "position-group:mnq:1",
        "instrumentId": "instrument:MNQ",
        "side": side,
        "remainingQuantityDecimal": "0.25",
        "worstCasePriceDecimal": "19900",
        "priceMultiplierDecimal": "2",
        "reduceOnly": reduce_only,
        "status": "WORKING",
        "eventTime": "2026-08-02T01:00:40Z",
        "availableAt": "2026-08-02T01:00:41Z",
    }


def _reservation() -> dict:
    return {
        "schemaVersion": "portfolio-risk-reservation.v1",
        "reservationId": "risk-reservation:1",
        "reservationVersion": 1,
        "deploymentId": "deployment:mnq:1",
        "strategyIntentId": "strategy-intent:new:1",
        "positionGroupId": "position-group:mnq:1",
        "instrumentId": "instrument:MNQ",
        "side": "BUY",
        "quantityDecimal": "0.25",
        "reservedNotionalDecimal": "10000",
        "reservedMarginDecimal": "1000",
        "status": "ACTIVE",
        "expiresAt": "2026-08-02T01:02:00Z",
        "eventTime": "2026-08-02T01:00:40Z",
        "availableAt": "2026-08-02T01:00:41Z",
    }


def _snapshot(**overrides):
    payload = {
        "snapshot_id": "portfolio-snapshot:projection:1",
        "state_version": 1,
        "account_id": "account:paper:1",
        "base_currency": "USD",
        "cash": "100000",
        "equity": "100000",
        "buying_power": "200000",
        "margin_used": "1000",
        "physical_positions": [_position()],
        "strategy_allocations": [_allocation()],
        "position_groups": [_group()],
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


def _request(
    request_id: str = "request:new:1",
    *,
    side: str = "BUY",
    quantity: str = "1",
    reduce_only: bool = False,
) -> dict:
    return {
        "schemaVersion": "portfolio-requested-exposure.v1",
        "requestId": request_id,
        "strategyIntentId": "strategy-intent:new:1",
        "deploymentId": "deployment:mnq:1",
        "positionGroupId": "position-group:mnq:1",
        "instrumentId": "instrument:MNQ",
        "side": side,
        "quantityDecimal": quantity,
        "worstCasePriceDecimal": "20100",
        "priceMultiplierDecimal": "2",
        "marginRequirementDecimal": "4000",
        "reduceOnly": reduce_only,
    }


def test_projection_includes_physical_working_requested_reservation_and_margin() -> None:
    snapshot = _snapshot(working_orders=[_working()], risk_reservations=[_reservation()])
    projected = project_worst_case_portfolio(
        projection_id="projection:1",
        snapshot=snapshot,
        requested_exposures=[_request()],
    )

    assert projected.current_by_instrument_decimal == {"instrument:MNQ": "40000"}
    assert projected.working_order_impact_by_instrument_decimal == {
        "instrument:MNQ": "-9950"
    }
    assert projected.requested_impact_by_instrument_decimal == {
        "instrument:MNQ": "40200"
    }
    assert projected.projected_gross_decimal == "80200"
    assert projected.projected_net_decimal == "80200"
    assert projected.active_reservation_gross_decimal == "10000"
    assert projected.committed_by_instrument_decimal == {"instrument:MNQ": "90200"}
    assert projected.committed_gross_decimal == "90200"
    assert projected.projected_margin_used_decimal == "6000"
    assert projected.projection_hash == projected.compute_projection_hash()


def test_reduce_only_is_validated_but_does_not_release_worst_case_exposure() -> None:
    projected = project_worst_case_portfolio(
        projection_id="projection:reduce",
        snapshot=_snapshot(),
        requested_exposures=[_request(side="SELL", reduce_only=True)],
    )
    assert projected.projected_gross_decimal == "40000"
    assert projected.requested_impact_by_instrument_decimal == {}
    assert projected.projected_margin_used_decimal == "1000"

    with pytest.raises(ValueError, match="without reversing physical exposure"):
        project_worst_case_portfolio(
            projection_id="projection:over-reduce",
            snapshot=_snapshot(),
            requested_exposures=[
                _request("request:reduce:1", side="SELL", quantity="0.6", reduce_only=True),
                _request("request:reduce:2", side="SELL", quantity="0.5", reduce_only=True),
            ],
        )


def test_pending_new_risk_cannot_make_reduce_only_request_valid() -> None:
    with pytest.raises(ValueError, match="without reversing physical exposure"):
        project_worst_case_portfolio(
            projection_id="projection:pending-not-position",
            snapshot=_snapshot(working_orders=[_working(side="SELL")]),
            requested_exposures=[_request(side="BUY", reduce_only=True)],
        )


@pytest.mark.parametrize("operating_state", ["REDUCING", "HALTED"])
def test_operating_state_rejects_new_risk(operating_state: str) -> None:
    with pytest.raises(ValueError, match="rejects new risk|only permits reduce-only"):
        project_worst_case_portfolio(
            projection_id=f"projection:{operating_state.lower()}",
            snapshot=_snapshot(operating_state=operating_state),
            requested_exposures=[_request()],
        )


def test_projection_rejects_stale_drift_and_invalid_market_data() -> None:
    stale = _snapshot(price_freshness_seconds={"instrument:MNQ": 10})
    assert stale.reconciliation_status == "RECONCILED"
    with pytest.raises(ValueError, match="stale snapshot"):
        project_worst_case_portfolio(
            projection_id="projection:stale",
            snapshot=stale,
            requested_exposures=[],
        )

    drift = _snapshot(strategy_allocations=[])
    with pytest.raises(ValueError, match="allocation-ledger DRIFT"):
        project_worst_case_portfolio(
            projection_id="projection:drift",
            snapshot=drift,
            requested_exposures=[],
        )

    foreign_price = deepcopy(_snapshot().prices[0].model_dump(mode="json", by_alias=True))
    foreign_price["settlementCurrency"] = "EUR"
    invalid = _snapshot(prices=[foreign_price])
    with pytest.raises(ValueError, match="invalid market-data"):
        project_worst_case_portfolio(
            projection_id="projection:invalid-market-data",
            snapshot=invalid,
            requested_exposures=[],
        )


def test_projection_is_order_independent_and_hash_fails_closed() -> None:
    first = _request("request:a", quantity="0.25")
    second = _request("request:b", side="SELL", quantity="0.1")
    expected = project_worst_case_portfolio(
        projection_id="projection:stable",
        snapshot=_snapshot(),
        requested_exposures=[first, second],
    )
    reordered = project_worst_case_portfolio(
        projection_id="projection:stable",
        snapshot=_snapshot(),
        requested_exposures=[second, first],
    )
    assert reordered.projection_hash == expected.projection_hash

    payload = expected.model_dump(mode="json", by_alias=True)
    payload["projectedGrossDecimal"] = "1"
    with pytest.raises(ValueError, match="projectedGrossDecimal|projectionHash"):
        ProjectedPortfolioV1.model_validate(payload)

    bad_request = _request()
    bad_request["quantityDecimal"] = 1.0
    with pytest.raises(ValueError, match="float"):
        project_worst_case_portfolio(
            projection_id="projection:float",
            snapshot=_snapshot(),
            requested_exposures=[bad_request],
        )

    inconsistent = expected.model_dump(mode="json", by_alias=True)
    inconsistent.pop("projectionHash")
    inconsistent["projectedByInstrumentDecimal"]["instrument:MNQ"] = "1"
    with pytest.raises(ValueError, match="does not reconcile by instrument"):
        ProjectedPortfolioV1.model_validate(inconsistent)
