from __future__ import annotations

from copy import deepcopy

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.adapter_certification import (
    AdapterCapabilityManifestV2,
    certify_u5_mock_adapter,
)
from ati_shared_sdk.common.mock_multi_asset_adapter import (
    DeterministicMultiAssetMockAdapter,
    MockAdapterFixtureV1,
)
from ati_shared_sdk.common.schemas import (
    BrokerBalanceV2,
    BrokerFillV2,
    BrokerOrderIdentityV2,
    BrokerOrderRequestV2,
    BrokerOrderUpdateV2,
    BrokerPositionV2,
    BrokerReconciliationV1,
    UnifiedRuntimeContractError,
)


def _manifest_payload() -> dict[str, object]:
    return {
        "schemaVersion": "adapter-capability-manifest.v2",
        "adapterId": "adapter:mock-multi-asset:v1",
        "adapterVersion": "1.0.0",
        "environment": "SIMULATED",
        "mockOnly": True,
        "assetClasses": ["CRYPTO_SPOT", "CRYPTO_PERPETUAL", "OPTION"],
        "dataCapabilities": [
            "market_data.quote.v1",
            "market_data.mark.v1",
            "market_data.index.v1",
            "market_data.funding.v1",
            "market_data.option_chain.v1",
            "market_data.greeks.v1",
        ],
        "orderTypes": ["MARKET", "LIMIT", "STOP", "STOP_LIMIT"],
        "quantityPrecisionByAsset": {
            "CRYPTO_SPOT": 8,
            "CRYPTO_PERPETUAL": 6,
            "OPTION": 0,
        },
        "pricePrecisionByAsset": {
            "CRYPTO_SPOT": 8,
            "CRYPTO_PERPETUAL": 8,
            "OPTION": 4,
        },
        "supportsPartialFills": True,
        "supportsCancel": True,
        "supportsReplace": True,
        "supportsReduceOnly": True,
        "supportsOco": False,
        "supportsCombo": False,
        "reconciliationCapabilities": ["orders", "fills", "positions", "balances"],
    }


def _certification_scenarios() -> list[str]:
    return [
        "partial_fill",
        "reject",
        "cancel_replace",
        "position_reconciliation",
        "balance_reconciliation",
    ]


def test_u5_mock_adapter_certification_is_deterministic_and_non_authoritative() -> None:
    manifest = AdapterCapabilityManifestV2.model_validate(_manifest_payload())
    first = certify_u5_mock_adapter(
        manifest,
        passed_scenarios=_certification_scenarios(),
        certified_at="2026-08-02T00:00:00Z",
    )
    second = certify_u5_mock_adapter(
        manifest,
        passed_scenarios=list(reversed(_certification_scenarios())),
        certified_at="2026-08-03T00:00:00Z",
    )

    assert first.mode == "MOCK_ONLY"
    assert first.environment == "SIMULATED"
    assert first.evidence_hash == second.evidence_hash
    assert "authority" not in first.model_dump(by_alias=True, mode="json")


def test_u5_mock_adapter_fixture_is_deterministic_and_certifiable() -> None:
    manifest = AdapterCapabilityManifestV2.model_validate(_manifest_payload())
    adapter = DeterministicMultiAssetMockAdapter(manifest)

    first = adapter.build_fixture(event_time="2026-08-02T00:00:00Z")
    second = adapter.build_fixture(event_time="2026-08-02T00:00:00Z")
    round_trip = MockAdapterFixtureV1.model_validate(
        first.model_dump(by_alias=True, mode="json")
    )
    evidence = certify_u5_mock_adapter(
        manifest,
        passed_scenarios=first.passed_scenarios,
        certified_at="2026-08-02T00:00:00Z",
    )

    assert first.fixture_hash == second.fixture_hash
    assert round_trip == first
    assert evidence.mode == "MOCK_ONLY"
    assert not hasattr(adapter, "submit_order")


def test_u5_certification_rejects_missing_scenarios_and_non_simulated_manifest() -> None:
    manifest = AdapterCapabilityManifestV2.model_validate(_manifest_payload())
    with pytest.raises(UnifiedRuntimeContractError, match="missing scenarios"):
        certify_u5_mock_adapter(
            manifest,
            passed_scenarios=["partial_fill"],
            certified_at="2026-08-02T00:00:00Z",
        )

    paper = _manifest_payload()
    paper["environment"] = "PAPER"
    with pytest.raises(ValidationError, match="SIMULATED"):
        AdapterCapabilityManifestV2.model_validate(paper)


def test_u5_manifest_rejects_unregistered_or_incompatible_data_capabilities() -> None:
    unregistered = _manifest_payload()
    unregistered["dataCapabilities"] = ["market_data.guessed.v1"]
    with pytest.raises(ValidationError, match="unregistered"):
        AdapterCapabilityManifestV2.model_validate(unregistered)

    incompatible = _manifest_payload()
    incompatible["assetClasses"] = ["CRYPTO_SPOT"]
    incompatible["dataCapabilities"] = ["market_data.greeks.v1"]
    incompatible["quantityPrecisionByAsset"] = {"CRYPTO_SPOT": 8}
    incompatible["pricePrecisionByAsset"] = {"CRYPTO_SPOT": 8}
    with pytest.raises(ValidationError, match="no compatible assetClass"):
        AdapterCapabilityManifestV2.model_validate(incompatible)


def test_u5_certification_requires_manifest_support_for_scenarios() -> None:
    payload = _manifest_payload()
    payload["supportsReplace"] = False
    manifest = AdapterCapabilityManifestV2.model_validate(payload)

    with pytest.raises(UnifiedRuntimeContractError, match="supportsReplace"):
        certify_u5_mock_adapter(
            manifest,
            passed_scenarios=_certification_scenarios(),
            certified_at="2026-08-02T00:00:00Z",
        )


def _reconciliation_payload() -> dict[str, object]:
    identity = {
        "schemaVersion": "broker-order-identity.v2",
        "executionTargetId": "execution-target:mock:001",
        "brokerOrderId": "broker-order:001",
    }
    return {
        "schemaVersion": "broker-reconciliation.v1",
        "executionTargetId": "execution-target:mock:001",
        "orderUpdates": [
            {
                "schemaVersion": "broker-order-update.v2",
                "identity": identity,
                "commandId": "command:001",
                "clientOrderId": "client-order:001",
                "instrumentId": "crypto-perp:BTC-USDT:MOCK",
                "status": "PARTIALLY_FILLED",
                "cumulativeFilledDecimal": "0.5",
                "remainingDecimal": "0.5",
                "averageFillPriceDecimal": "65000",
                "eventTime": "2026-08-02T00:00:00Z",
                "availableAt": "2026-08-02T00:00:01Z",
            }
        ],
        "fills": [
            {
                "schemaVersion": "broker-fill.v2",
                "fillId": "fill:001",
                "brokerExecutionId": "broker-execution:001",
                "orderIdentity": identity,
                "instrumentId": "crypto-perp:BTC-USDT:MOCK",
                "positionGroupId": "position-group:001",
                "legId": "leg:btc",
                "side": "BUY",
                "quantityDecimal": "0.5",
                "priceDecimal": "65000",
                "feeDecimal": "1.25",
                "feeCurrency": "USDT",
                "liquidityRole": "TAKER",
                "eventTime": "2026-08-02T00:00:00Z",
                "availableAt": "2026-08-02T00:00:01Z",
            }
        ],
        "positions": [
            {
                "schemaVersion": "broker-position.v2",
                "accountId": "account:mock:001",
                "executionTargetId": "execution-target:mock:001",
                "instrumentId": "crypto-perp:BTC-USDT:MOCK",
                "positionGroupId": "position-group:001",
                "legId": "leg:btc",
                "quantityDecimal": "0.5",
                "averagePriceDecimal": "65000",
                "markPriceDecimal": "65010",
                "settlementCurrency": "USDT",
                "eventTime": "2026-08-02T00:00:00Z",
                "availableAt": "2026-08-02T00:00:01Z",
            }
        ],
        "balances": [
            {
                "schemaVersion": "broker-balance.v2",
                "accountId": "account:mock:001",
                "executionTargetId": "execution-target:mock:001",
                "currency": "USDT",
                "balanceType": "AVAILABLE",
                "amountDecimal": "10000",
                "eventTime": "2026-08-02T00:00:00Z",
                "availableAt": "2026-08-02T00:00:01Z",
            }
        ],
    }


def test_broker_neutral_oms_dtos_round_trip_decimal_reconciliation() -> None:
    reconciliation = BrokerReconciliationV1.model_validate(_reconciliation_payload())
    round_trip = BrokerReconciliationV1.model_validate(
        reconciliation.model_dump(by_alias=True, mode="json")
    )

    assert round_trip == reconciliation
    assert isinstance(round_trip.order_updates[0], BrokerOrderUpdateV2)
    assert isinstance(round_trip.fills[0], BrokerFillV2)
    assert isinstance(round_trip.positions[0], BrokerPositionV2)
    assert isinstance(round_trip.balances[0], BrokerBalanceV2)
    assert round_trip.order_updates[0].identity == BrokerOrderIdentityV2.model_validate(
        _reconciliation_payload()["orderUpdates"][0]["identity"]  # type: ignore[index]
    )


def test_broker_neutral_order_request_is_explicit_and_decimal_safe() -> None:
    payload = {
        "schemaVersion": "broker-order-request.v2",
        "commandId": "command:option:001",
        "clientOrderId": "client-order:option:001",
        "executionTargetId": "execution-target:mock:001",
        "instrumentId": "option:SPY:20260918:600:C:SMART",
        "side": "SELL",
        "orderType": "LIMIT",
        "quantityDecimal": "1",
        "limitPriceDecimal": "5.25",
        "timeInForce": "DAY",
        "reduceOnly": True,
        "positionEffect": "CLOSE",
        "positionGroupId": "position-group:option:001",
        "legId": "leg:option:001",
    }

    request = BrokerOrderRequestV2.model_validate(payload)

    assert BrokerOrderRequestV2.model_validate(
        request.model_dump(by_alias=True, mode="json")
    ) == request
    with pytest.raises(ValidationError, match="float"):
        BrokerOrderRequestV2.model_validate({**payload, "limitPriceDecimal": 5.25})
    with pytest.raises(ValidationError, match="positionEffect=CLOSE"):
        BrokerOrderRequestV2.model_validate(
            {**payload, "positionEffect": "OPEN"}
        )


def test_reconciliation_rejects_duplicate_composite_identity_and_binary_float() -> None:
    duplicate = _reconciliation_payload()
    duplicate["orderUpdates"] = [
        *duplicate["orderUpdates"],  # type: ignore[misc]
        deepcopy(duplicate["orderUpdates"][0]),  # type: ignore[index]
    ]
    with pytest.raises(ValidationError, match="unique composite broker identity"):
        BrokerReconciliationV1.model_validate(duplicate)

    binary_float = _reconciliation_payload()
    binary_float["fills"][0]["priceDecimal"] = 65000.1  # type: ignore[index]
    with pytest.raises(ValidationError, match="float"):
        BrokerReconciliationV1.model_validate(binary_float)
