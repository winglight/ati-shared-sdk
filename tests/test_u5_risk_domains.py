from __future__ import annotations

import pytest

from ati_shared_sdk.common.risk_domains import (
    RISK_DOMAIN_REGISTRY,
    evaluate_risk_domain_data_gate,
    risk_domain_registry_payload,
)
from ati_shared_sdk.common.schemas import InstrumentRefV1, UnifiedRuntimeContractError


def _perpetual() -> InstrumentRefV1:
    return InstrumentRefV1.model_validate(
        {
            "schemaVersion": "instrument.v1",
            "instrumentId": "crypto-perp:BTC-USDT:MOCK",
            "assetClass": "CRYPTO_PERPETUAL",
            "displaySymbol": "BTCUSDT-PERP",
            "venue": "MOCK",
            "baseCurrency": "BTC",
            "quoteCurrency": "USDT",
            "settlementCurrency": "USDT",
            "perpetualContractKind": "LINEAR",
            "contractMultiplier": "1",
            "tickSize": "0.1",
            "quantityStep": "0.001",
            "minimumQuantity": "0.001",
            "minimumNotional": "5",
            "tradingCalendarId": "CRYPTO_24X7",
            "valuationPolicyId": "crypto.perpetual.mark.v1",
            "metadataVersion": 5,
        }
    )


def _option() -> InstrumentRefV1:
    return InstrumentRefV1.model_validate(
        {
            "schemaVersion": "instrument.v1",
            "instrumentId": "option:SPY:20260918:600:C:SMART",
            "assetClass": "OPTION",
            "displaySymbol": "SPY 20260918 600 C",
            "venue": "SMART",
            "quoteCurrency": "USD",
            "settlementCurrency": "USD",
            "underlyingInstrumentId": "equity:SPY:NASDAQ",
            "expiry": "2026-09-18",
            "strike": "600",
            "optionRight": "CALL",
            "optionStyle": "AMERICAN",
            "contractMultiplier": "100",
            "tickSize": "0.01",
            "quantityStep": "1",
            "minimumQuantity": "1",
            "tradingCalendarId": "US_EQUITY_OPTIONS",
            "valuationPolicyId": "option.usd.greeks.v1",
            "metadataVersion": 5,
        }
    )


def test_risk_domain_registry_is_versioned_and_has_four_explicit_domains() -> None:
    payload = risk_domain_registry_payload()

    assert set(RISK_DOMAIN_REGISTRY) == {
        "legacy_us_equity_future",
        "crypto_spot_24x7",
        "crypto_perpetual_24x7",
        "us_option",
    }
    assert all(item["schemaVersion"] == "risk-domain-definition.v1" for item in payload)
    assert RISK_DOMAIN_REGISTRY["crypto_perpetual_24x7"].day_boundary_timezone == "UTC"


def test_perpetual_required_data_gate_blocks_stale_risk_increase() -> None:
    instrument = _perpetual()
    fresh = evaluate_risk_domain_data_gate(
        domain_id="crypto_perpetual_24x7",
        instrument=instrument,
        data_available_at={
            "mark": "2026-08-02T00:00:08Z",
            "index": "2026-08-02T00:00:05Z",
            "funding": "2026-08-01T20:00:00Z",
        },
        evaluated_at="2026-08-02T00:00:10Z",
        risk_increasing=True,
    )
    stale = evaluate_risk_domain_data_gate(
        domain_id="crypto_perpetual_24x7",
        instrument=instrument,
        data_available_at={
            "mark": "2026-08-02T00:00:00Z",
            "index": "2026-08-02T00:00:05Z",
            "funding": "2026-08-01T20:00:00Z",
        },
        evaluated_at="2026-08-02T00:00:10Z",
        risk_increasing=True,
    )
    reduce_only = evaluate_risk_domain_data_gate(
        domain_id="crypto_perpetual_24x7",
        instrument=instrument,
        data_available_at={},
        evaluated_at="2026-08-02T00:00:10Z",
        risk_increasing=False,
    )

    assert fresh.decision == "ALLOW"
    assert stale.decision == "BLOCK"
    assert stale.stale_data_types == ["mark"]
    assert reduce_only.decision == "ALLOW_REDUCE_ONLY"


def test_option_missing_or_stale_greeks_blocks_risk_increase() -> None:
    instrument = _option()
    decision = evaluate_risk_domain_data_gate(
        domain_id="us_option",
        instrument=instrument,
        data_available_at={"quote": "2026-08-02T00:00:05Z"},
        evaluated_at="2026-08-02T00:00:10Z",
        risk_increasing=True,
    )

    assert decision.decision == "BLOCK"
    assert decision.missing_data_types == ["greeks"]


def test_risk_domain_rejects_asset_mismatch_and_future_dated_data() -> None:
    with pytest.raises(UnifiedRuntimeContractError, match="does not support"):
        evaluate_risk_domain_data_gate(
            domain_id="crypto_perpetual_24x7",
            instrument=_option(),
            data_available_at={},
            evaluated_at="2026-08-02T00:00:10Z",
            risk_increasing=True,
        )

    with pytest.raises(UnifiedRuntimeContractError, match="after evaluatedAt"):
        evaluate_risk_domain_data_gate(
            domain_id="crypto_perpetual_24x7",
            instrument=_perpetual(),
            data_available_at={
                "mark": "2026-08-02T00:00:11Z",
                "index": "2026-08-02T00:00:05Z",
                "funding": "2026-08-01T20:00:00Z",
            },
            evaluated_at="2026-08-02T00:00:10Z",
            risk_increasing=True,
        )

