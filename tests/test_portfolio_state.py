from __future__ import annotations

from copy import deepcopy

import pytest

from ati_shared_sdk.common.portfolio_state import (
    PortfolioStateSnapshotV1,
    build_portfolio_state_snapshot,
)

AS_OF = "2026-08-02T01:01:00Z"


def _position(position_id: str, instrument: str, quantity: str) -> dict:
    return {
        "schemaVersion": "position.v2",
        "positionId": position_id,
        "instrumentId": instrument,
        "executionTargetId": "execution-target:paper:1",
        "quantityDecimal": quantity,
        "averagePriceDecimal": "100",
        "realizedPnlDecimal": "0",
        "unrealizedPnlDecimal": "0",
        "settlementCurrency": "USD",
        "eventTime": "2026-08-02T01:00:00Z",
        "availableAt": "2026-08-02T01:00:01Z",
    }


def _allocation(allocation_id: str, instrument: str, quantity: str) -> dict:
    return {
        "schemaVersion": "allocation.v1",
        "allocationId": allocation_id,
        "deploymentId": "deployment:pairs:1",
        "positionGroupId": "position-group:pairs:1",
        "instrumentId": instrument,
        "quantityDecimal": quantity,
        "costBasisDecimal": "100",
        "realizedPnlDecimal": "0",
        "eventTime": "2026-08-02T01:00:00Z",
        "availableAt": "2026-08-02T01:00:01Z",
    }


def _group(*, allocation_ids: list[str] | None = None) -> dict:
    return {
        "schemaVersion": "position-group.v1",
        "positionGroupId": "position-group:pairs:1",
        "deploymentId": "deployment:pairs:1",
        "groupType": "basket",
        "status": "OPEN",
        "instrumentIds": ["instrument:MNQ", "instrument:MES"],
        "allocationIds": allocation_ids or ["allocation:mnq", "allocation:mes"],
        "eventTime": "2026-08-02T01:00:00Z",
        "availableAt": "2026-08-02T01:00:01Z",
    }


def _price(instrument: str, price: str, multiplier: str, *, currency: str = "USD") -> dict:
    return {
        "schemaVersion": "portfolio-price.v1",
        "instrumentId": instrument,
        "priceDecimal": price,
        "priceMultiplierDecimal": multiplier,
        "settlementCurrency": currency,
        "sourceId": f"mark:{instrument}",
        "eventTime": "2026-08-02T01:00:30Z",
        "availableAt": "2026-08-02T01:00:31Z",
    }


def _build(**overrides):
    payload = {
        "snapshot_id": "portfolio-snapshot:1",
        "state_version": 1,
        "account_id": "account:paper:1",
        "base_currency": "USD",
        "cash": "100000",
        "equity": "100000",
        "buying_power": "200000",
        "margin_used": "10000",
        "physical_positions": [
            _position("position:mnq", "instrument:MNQ", "1"),
            _position("position:mes", "instrument:MES", "-2"),
        ],
        "strategy_allocations": [
            _allocation("allocation:mnq", "instrument:MNQ", "1"),
            _allocation("allocation:mes", "instrument:MES", "-2"),
        ],
        "position_groups": [_group()],
        "prices": [
            _price("instrument:MNQ", "20000", "2"),
            _price("instrument:MES", "6000", "5"),
        ],
        "price_freshness_seconds": {
            "instrument:MNQ": 120,
            "instrument:MES": 120,
        },
        "policy_versions": {"portfolio-risk": "1"},
        "as_of": AS_OF,
        "available_at": "2026-08-02T01:01:01Z",
    }
    payload.update(overrides)
    return build_portfolio_state_snapshot(**payload)


def test_reconciled_snapshot_has_decimal_exposure_and_order_independent_hash() -> None:
    expected = _build()
    reordered = _build(
        physical_positions=list(reversed(expected.physical_positions)),
        strategy_allocations=list(reversed(expected.strategy_allocations)),
        prices=list(reversed(expected.prices)),
        position_groups=expected.position_groups,
    )

    assert expected.reconciliation_status == "RECONCILED"
    assert expected.stale_components == []
    assert expected.exposure.long_exposure_decimal == "40000"
    assert expected.exposure.short_exposure_decimal == "-60000"
    assert expected.exposure.gross_exposure_decimal == "100000"
    assert expected.exposure.net_exposure_decimal == "-20000"
    assert expected.verify_snapshot_hash() is True
    assert reordered.snapshot_hash == expected.snapshot_hash


def test_allocation_quantity_drift_is_explicit_not_silently_netted() -> None:
    snapshot = _build(
        strategy_allocations=[
            _allocation("allocation:mnq", "instrument:MNQ", "0.5"),
            _allocation("allocation:mes", "instrument:MES", "-2"),
        ]
    )

    assert snapshot.reconciliation_status == "DRIFT"
    issue = next(
        item
        for item in snapshot.reconciliation_issues
        if item.code == "ALLOCATION_QUANTITY_MISMATCH"
    )
    assert issue.instrument_id == "instrument:MNQ"
    assert issue.expected_decimal == "1"
    assert issue.actual_decimal == "0.5"


def test_allocation_must_reference_and_belong_to_position_group() -> None:
    missing = _build(position_groups=[])
    assert {item.code for item in missing.reconciliation_issues} == {
        "ALLOCATION_GROUP_MISSING"
    }

    membership = _build(position_groups=[_group(allocation_ids=["allocation:mnq"])])
    assert "ALLOCATION_GROUP_MEMBERSHIP_MISSING" in {
        item.code for item in membership.reconciliation_issues
    }


def test_missing_and_stale_prices_are_snapshot_components() -> None:
    missing = _build(
        prices=[_price("instrument:MNQ", "20000", "2")],
        price_freshness_seconds={"instrument:MNQ": 120},
    )
    assert missing.reconciliation_status == "RECONCILED"
    assert "price:instrument:MES" in missing.stale_components
    assert "MISSING_PRICE" in {item.code for item in missing.reconciliation_issues}

    stale = _build(price_freshness_seconds={"instrument:MNQ": 10, "instrument:MES": 10})
    assert stale.reconciliation_status == "RECONCILED"
    assert stale.stale_components == ["price:instrument:MES", "price:instrument:MNQ"]
    assert [item.code for item in stale.reconciliation_issues].count("STALE_PRICE") == 2


def test_non_base_currency_does_not_get_implicit_fx_conversion() -> None:
    snapshot = _build(
        prices=[
            _price("instrument:MNQ", "20000", "2"),
            _price("instrument:MES", "6000", "5", currency="EUR"),
        ]
    )
    assert "UNSUPPORTED_SETTLEMENT_CURRENCY" in {
        item.code for item in snapshot.reconciliation_issues
    }
    assert "instrument:MES" not in snapshot.exposure.by_instrument_decimal


def test_working_orders_and_only_active_unexpired_reservations_are_exposed() -> None:
    working = {
        "schemaVersion": "portfolio-working-order.v1",
        "commandId": "command:mnq:add",
        "clientOrderId": "client-order:mnq:add",
        "strategyIntentId": "strategy-intent:mnq:add",
        "deploymentId": "deployment:pairs:1",
        "positionGroupId": "position-group:pairs:1",
        "instrumentId": "instrument:MNQ",
        "side": "BUY",
        "remainingQuantityDecimal": "1",
        "worstCasePriceDecimal": "20010",
        "priceMultiplierDecimal": "2",
        "reduceOnly": False,
        "status": "WORKING",
        "eventTime": "2026-08-02T01:00:40Z",
        "availableAt": "2026-08-02T01:00:41Z",
    }
    reservation = {
        "schemaVersion": "portfolio-risk-reservation.v1",
        "reservationId": "risk-reservation:active",
        "reservationVersion": 1,
        "deploymentId": "deployment:pairs:1",
        "strategyIntentId": "strategy-intent:mnq:add",
        "positionGroupId": "position-group:pairs:1",
        "instrumentId": "instrument:MNQ",
        "side": "BUY",
        "quantityDecimal": "1",
        "reservedNotionalDecimal": "40020",
        "reservedMarginDecimal": "4002",
        "status": "ACTIVE",
        "expiresAt": "2026-08-02T01:02:00Z",
        "eventTime": "2026-08-02T01:00:40Z",
        "availableAt": "2026-08-02T01:00:41Z",
    }
    expired = deepcopy(reservation)
    expired.update(
        reservationId="risk-reservation:expired",
        status="EXPIRED",
        expiresAt="2026-08-02T01:00:50Z",
    )

    snapshot = _build(working_orders=[working], risk_reservations=[reservation, expired])
    assert snapshot.exposure.working_order_gross_decimal == "40020"
    assert snapshot.exposure.active_reservation_gross_decimal == "40020"


def test_snapshot_hash_and_binary_float_inputs_fail_closed() -> None:
    snapshot = _build()
    payload = snapshot.model_dump(mode="json", by_alias=True)
    payload["cashDecimal"] = "99999"
    with pytest.raises(ValueError, match="snapshotHash"):
        PortfolioStateSnapshotV1.model_validate(payload)

    with pytest.raises(ValueError, match="float"):
        _build(cash=100000.0)

    inconsistent = snapshot.model_dump(mode="json", by_alias=True)
    inconsistent.pop("snapshotHash")
    inconsistent["exposure"].update(
        longExposureDecimal="1",
        grossExposureDecimal="60001",
        netExposureDecimal="-59999",
    )
    with pytest.raises(ValueError, match="does not reconcile byInstrumentDecimal"):
        PortfolioStateSnapshotV1.model_validate(inconsistent)
