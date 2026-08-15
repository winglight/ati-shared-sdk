from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.perpetual_risk import (
    evaluate_perpetual_order_risk,
    project_one_way_contracts,
)
from ati_shared_sdk.common.schemas import (
    FundingLedgerEntryV1,
    InstrumentRefV1,
    PerpetualExecutionPolicyV1,
    PerpetualPositionRiskV1,
    UnifiedRuntimeContractError,
    expected_linear_funding_amount,
)


def _instrument() -> InstrumentRefV1:
    return InstrumentRefV1.model_validate(
        {
            "schemaVersion": "instrument.v1",
            "instrumentId": "crypto-perpetual:BTC-USDT:USDT:OKX",
            "assetClass": "CRYPTO_PERPETUAL",
            "displaySymbol": "BTC/USDT:USDT",
            "venue": "OKX",
            "baseCurrency": "BTC",
            "quoteCurrency": "USDT",
            "settlementCurrency": "USDT",
            "perpetualContractKind": "LINEAR",
            "contractMultiplier": "0.001",
            "tickSize": "0.1",
            "quantityStep": "1",
            "minimumQuantity": "1",
            "minimumNotional": "5",
            "tradingCalendarId": "CRYPTO_24X7",
            "valuationPolicyId": "crypto.perpetual.linear.usdt.v1",
            "metadataVersion": 1,
        }
    )


def _policy() -> PerpetualExecutionPolicyV1:
    return PerpetualExecutionPolicyV1.model_validate(
        {
            "schemaVersion": "perpetual-execution-policy.v1",
            "executionPolicyId": "okx-demo-usdt-perpetual-isolated-2x-v1",
            "executionTargetId": "okx-perpetual-demo-paper-1",
            "marketDataTargetId": "okx-perpetual-demo-market-1",
            "riskDomainId": "crypto_perpetual_24x7",
            "positionMode": "ONE_WAY",
            "marginMode": "ISOLATED",
            "leverageDecimal": "2",
            "settlementCurrency": "USDT",
            "allowedInstrumentIds": [
                "crypto-perpetual:BTC-USDT:USDT:OKX",
                "crypto-perpetual:ETH-USDT:USDT:OKX",
            ],
            "orderTypes": ["MARKET", "LIMIT"],
            "timeInForce": ["GTC", "IOC"],
            "markFreshnessSeconds": 5,
            "indexFreshnessSeconds": 10,
            "fundingFreshnessSeconds": 60,
            "liquidationDistanceBlockDecimal": "0.2",
            "live": False,
        }
    )


def _position(*, distance: str = "0.5") -> PerpetualPositionRiskV1:
    return PerpetualPositionRiskV1.model_validate(
        {
            "schemaVersion": "perpetual-position-risk.v1",
            "accountId": "okx-demo-perpetual",
            "executionTargetId": "okx-perpetual-demo-paper-1",
            "instrumentId": "crypto-perpetual:BTC-USDT:USDT:OKX",
            "positionGroupId": "phase5-paper",
            "signedContractsDecimal": "10",
            "contractMultiplierDecimal": "0.001",
            "baseExposureDecimal": "0.01",
            "markNotionalDecimal": "600",
            "averageEntryPriceDecimal": "55000",
            "markPriceDecimal": "60000",
            "indexPriceDecimal": "59990",
            "leverageDecimal": "2",
            "marginMode": "ISOLATED",
            "positionMode": "ONE_WAY",
            "initialMarginDecimal": "300",
            "maintenanceMarginDecimal": "6",
            "marginRatioDecimal": "0.02",
            "liquidationPriceDecimal": "30000" if distance == "0.5" else "49200",
            "liquidationDistanceDecimal": distance,
            "unrealizedPnlDecimal": "50",
            "settlementCurrency": "USDT",
            "maintenanceTierId": "okx:BTC-USDT-SWAP:tier-1",
            "metadataVersion": 1,
            "eventTime": "2026-08-15T00:00:00Z",
            "availableAt": "2026-08-15T00:00:01Z",
            "reconciledAt": "2026-08-15T00:00:02Z",
        }
    )


def _fresh() -> dict[str, str]:
    return {
        "mark": "2026-08-15T00:00:09Z",
        "index": "2026-08-15T00:00:05Z",
        "funding": "2026-08-14T23:59:30Z",
    }


def test_phase5_policy_is_fixed_one_way_isolated_2x_and_paper_only() -> None:
    policy = _policy()
    assert policy.position_mode == "ONE_WAY"
    assert policy.margin_mode == "ISOLATED"
    assert policy.leverage_decimal == "2"
    assert policy.live is False

    invalid = policy.model_dump(by_alias=True, mode="json")
    invalid["leverageDecimal"] = "3"
    with pytest.raises(ValidationError, match="fixed 2x"):
        PerpetualExecutionPolicyV1.model_validate(invalid)


def test_position_snapshot_uses_signed_contracts_and_linear_decimal_math() -> None:
    position = _position()
    assert position.base_exposure_decimal == "0.01"
    assert position.mark_notional_decimal == "600"
    assert position.unrealized_pnl_decimal == "50"
    assert position.liquidation_distance_decimal == "0.5"

    invalid = position.model_dump(by_alias=True, mode="json")
    invalid["baseExposureDecimal"] = "10"
    with pytest.raises(ValidationError, match="signed contracts"):
        PerpetualPositionRiskV1.model_validate(invalid)


def test_funding_amount_direction_and_ledger_identity_are_deterministic() -> None:
    assert expected_linear_funding_amount(
        signed_contracts_decimal="10",
        mark_notional_decimal="600",
        funding_rate_decimal="0.0001",
    ) == "-0.06"
    assert expected_linear_funding_amount(
        signed_contracts_decimal="-10",
        mark_notional_decimal="600",
        funding_rate_decimal="0.0001",
    ) == "0.06"

    entry = FundingLedgerEntryV1.model_validate(
        {
            "schemaVersion": "funding-ledger-entry.v1",
            "fundingEntryId": "funding:okx-perpetual-demo-paper-1:bill-1",
            "brokerLedgerId": "bill-1",
            "accountId": "okx-demo-perpetual",
            "executionTargetId": "okx-perpetual-demo-paper-1",
            "instrumentId": "crypto-perpetual:BTC-USDT:USDT:OKX",
            "positionGroupId": "phase5-paper",
            "signedContractsDecimal": "10",
            "markNotionalDecimal": "600",
            "fundingRateDecimal": "0.0001",
            "amountDecimal": "-0.06",
            "currency": "USDT",
            "source": "BROKER_ACTUAL",
            "eventTime": "2026-08-15T00:00:00Z",
            "availableAt": "2026-08-15T00:00:01Z",
            "reconciledAt": "2026-08-15T00:00:02Z",
        }
    )
    assert entry.broker_ledger_id == "bill-1"


def test_one_way_projection_blocks_reduce_only_crossing_or_reversal() -> None:
    projected, increasing, reducing = project_one_way_contracts(
        current_contracts_decimal="10",
        side="SELL",
        quantity_decimal="10",
    )
    assert (projected, increasing, reducing) == ("0", False, True)

    projected, increasing, reducing = project_one_way_contracts(
        current_contracts_decimal="10",
        side="SELL",
        quantity_decimal="11",
    )
    assert (projected, increasing, reducing) == ("-1", True, False)

    projected, increasing, reducing = project_one_way_contracts(
        current_contracts_decimal="-10",
        side="BUY",
        quantity_decimal="4",
    )
    assert (projected, increasing, reducing) == ("-6", False, True)

    projected, increasing, reducing = project_one_way_contracts(
        current_contracts_decimal="-10",
        side="BUY",
        quantity_decimal="11",
    )
    assert (projected, increasing, reducing) == ("1", True, False)


def test_order_risk_allows_fresh_entry_and_strict_reduce_only() -> None:
    entry = evaluate_perpetual_order_risk(
        policy=_policy(),
        instrument=_instrument(),
        side="BUY",
        quantity_decimal="1",
        reduce_only=False,
        position_effect="OPEN",
        current_contracts_decimal="0",
        data_available_at=_fresh(),
        evaluated_at="2026-08-15T00:00:10Z",
        mode_matches=True,
        reconciliation_ready=True,
    )
    assert entry.decision == "ALLOW"
    assert entry.risk_increasing is True

    close = evaluate_perpetual_order_risk(
        policy=_policy(),
        instrument=_instrument(),
        side="SELL",
        quantity_decimal="10",
        reduce_only=True,
        position_effect="CLOSE",
        current_contracts_decimal="10",
        data_available_at={},
        evaluated_at="2026-08-15T00:00:10Z",
        mode_matches=True,
        reconciliation_ready=True,
        position_risk=_position(),
    )
    assert close.decision == "ALLOW_REDUCE_ONLY"
    assert set(close.reasons) == {"missing_funding", "missing_index", "missing_mark"}


def test_order_risk_blocks_stale_entry_mode_drift_and_liquidation_buffer() -> None:
    stale = evaluate_perpetual_order_risk(
        policy=_policy(),
        instrument=_instrument(),
        side="BUY",
        quantity_decimal="1",
        reduce_only=False,
        position_effect="OPEN",
        current_contracts_decimal="0",
        data_available_at={**_fresh(), "funding": "2026-08-14T23:58:00Z"},
        evaluated_at="2026-08-15T00:00:10Z",
        mode_matches=True,
        reconciliation_ready=True,
    )
    assert stale.decision == "BLOCK"
    assert "stale_funding" in stale.reasons

    unsafe = evaluate_perpetual_order_risk(
        policy=_policy(),
        instrument=_instrument(),
        side="BUY",
        quantity_decimal="1",
        reduce_only=False,
        position_effect="OPEN",
        current_contracts_decimal="10",
        data_available_at=_fresh(),
        evaluated_at="2026-08-15T00:00:10Z",
        mode_matches=False,
        reconciliation_ready=True,
        position_risk=_position(distance="0.18"),
    )
    assert unsafe.decision == "BLOCK"
    assert set(unsafe.reasons) >= {
        "mode_or_leverage_mismatch",
        "liquidation_distance_block",
    }


def test_quantity_must_be_integer_contract_step() -> None:
    with pytest.raises(UnifiedRuntimeContractError, match="quantityStep"):
        evaluate_perpetual_order_risk(
            policy=_policy(),
            instrument=_instrument(),
            side="BUY",
            quantity_decimal=Decimal("1.5"),
            reduce_only=False,
            position_effect="OPEN",
            current_contracts_decimal="0",
            data_available_at=_fresh(),
            evaluated_at="2026-08-15T00:00:10Z",
            mode_matches=True,
            reconciliation_ready=True,
        )
