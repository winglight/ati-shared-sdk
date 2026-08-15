from __future__ import annotations

from copy import deepcopy

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.schemas import (
    InstrumentRefV1,
    MarketDataObjectEnvelopeV1,
    MarketDataSubscriptionV2,
    UnifiedRuntimeContractError,
    market_data_object_registry_payload,
    validate_market_data_object_contract,
    validate_market_data_subscription_contract,
    validate_u5_instrument_identity,
)


def _instrument_payload(asset_class: str) -> dict[str, object]:
    common: dict[str, object] = {
        "schemaVersion": "instrument.v1",
        "instrumentId": "future:ES:202609:CME",
        "assetClass": asset_class,
        "displaySymbol": "ESU6",
        "venue": "CME",
        "quoteCurrency": "USD",
        "settlementCurrency": "USD",
        "contractMultiplier": "50",
        "tickSize": "0.25",
        "quantityStep": "1",
        "minimumQuantity": "1",
        "tradingCalendarId": "CME_EQUITY_INDEX",
        "valuationPolicyId": "future.usd.v1",
        "metadataVersion": 5,
    }
    if asset_class == "FUTURE":
        common.update(
            {
                "rootSymbol": "ES",
                "contractSymbol": "ESU6",
                "rollPolicyId": "future.roll.volume.v1",
                "expiry": "2026-09-18",
            }
        )
    elif asset_class == "CRYPTO_SPOT":
        common.update(
            {
                "instrumentId": "crypto-spot:BTC-USDT:MOCK",
                "displaySymbol": "BTC/USDT",
                "venue": "MOCK",
                "baseCurrency": "BTC",
                "quoteCurrency": "USDT",
                "settlementCurrency": "USDT",
                "contractMultiplier": "1",
                "tickSize": "0.1",
                "quantityStep": "0.0001",
                "minimumQuantity": "0.0001",
                "minimumNotional": "5",
                "tradingCalendarId": "CRYPTO_24X7",
                "valuationPolicyId": "crypto.spot.usdt.v1",
            }
        )
    elif asset_class == "CRYPTO_PERPETUAL":
        common.update(
            {
                "instrumentId": "crypto-perp:BTC-USDT:MOCK",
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
            }
        )
    elif asset_class == "OPTION":
        common.update(
            {
                "instrumentId": "option:SPY:20260918:600:C:SMART",
                "displaySymbol": "SPY 20260918 600 C",
                "venue": "SMART",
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
            }
        )
    return common


def _subscription(
    instrument: InstrumentRefV1,
    data_type: str,
) -> MarketDataSubscriptionV2:
    return MarketDataSubscriptionV2.model_validate(
        {
            "schemaVersion": "market-data-subscription.v2",
            "subscriptionId": f"subscription:{instrument.instrument_id}:{data_type}",
            "instrumentId": instrument.instrument_id,
            "role": "primary",
            "dataType": data_type,
            "objectSchemaVersion": f"market-data.{data_type}.v1",
            "requiredCapabilityId": f"market_data.{data_type}.v1",
            "priceField": data_type,
            "calendarId": instrument.trading_calendar_id,
            "realtimeRequired": True,
            "freshnessLimit": "PT5S",
            "alignmentPolicy": "event_time_backward",
        }
    )


def _envelope(
    instrument: InstrumentRefV1,
    data_type: str,
    payload: dict[str, object],
    *,
    related_instrument_id: str | None = None,
) -> MarketDataObjectEnvelopeV1:
    return MarketDataObjectEnvelopeV1.model_validate(
        {
            "schemaVersion": "market-data-object-envelope.v1",
            "objectType": data_type,
            "objectSchemaVersion": f"market-data.{data_type}.v1",
            "instrumentId": instrument.instrument_id,
            "relatedInstrumentId": related_instrument_id,
            "marketDataTargetId": "market-data:mock:paper",
            "sequence": 1,
            "eventTime": "2026-08-02T00:00:00Z",
            "availableAt": "2026-08-02T00:00:01Z",
            "observedAt": "2026-08-02T00:00:02Z",
            **(
                {"source": "OKX", "metadataHash": "a" * 64}
                if data_type in {"mark", "index", "funding"}
                else {}
            ),
            "payload": payload,
        }
    )


def test_u5_instrument_identity_covers_future_spot_perpetual_and_option() -> None:
    for asset_class in ("FUTURE", "CRYPTO_SPOT", "CRYPTO_PERPETUAL", "OPTION"):
        instrument = InstrumentRefV1.model_validate(_instrument_payload(asset_class))
        assert validate_u5_instrument_identity(instrument) is instrument

        round_trip = InstrumentRefV1.model_validate(
            instrument.model_dump(by_alias=True, exclude_none=True, mode="json")
        )
        assert round_trip == instrument


def test_u5_instrument_identity_requires_explicit_future_roll_and_perpetual_kind() -> None:
    future = _instrument_payload("FUTURE")
    future.pop("rollPolicyId")
    with pytest.raises(UnifiedRuntimeContractError, match="contractSymbol and rollPolicyId"):
        validate_u5_instrument_identity(InstrumentRefV1.model_validate(future))

    perpetual = _instrument_payload("CRYPTO_PERPETUAL")
    perpetual.pop("perpetualContractKind")
    with pytest.raises(UnifiedRuntimeContractError, match="perpetualContractKind"):
        validate_u5_instrument_identity(InstrumentRefV1.model_validate(perpetual))

    spot = _instrument_payload("CRYPTO_SPOT")
    spot["perpetualContractKind"] = "LINEAR"
    with pytest.raises(UnifiedRuntimeContractError, match="must not declare"):
        validate_u5_instrument_identity(InstrumentRefV1.model_validate(spot))


def test_market_data_object_registry_is_versioned_and_complete() -> None:
    registry = market_data_object_registry_payload()

    assert {item["objectType"] for item in registry} == {
        "bars",
        "quote",
        "trade",
        "mark",
        "index",
        "funding",
        "option_chain",
        "greeks",
    }
    assert all(item["schemaVersion"] == "market-data-object-definition.v1" for item in registry)
    assert all(item["requiredCapabilityId"].startswith("market_data.") for item in registry)
    assert all(item["clockPolicy"] == "event_time_available_at_observed_at" for item in registry)
    assert all(item["defaultFreshnessSeconds"] > 0 for item in registry)


def test_u5_subscription_rejects_unregistered_alignment_and_excess_freshness() -> None:
    instrument = InstrumentRefV1.model_validate(_instrument_payload("CRYPTO_PERPETUAL"))
    subscription = _subscription(instrument, "mark")

    with pytest.raises(UnifiedRuntimeContractError, match="exceeds"):
        validate_market_data_subscription_contract(
            instrument=instrument,
            subscription=subscription.model_copy(update={"freshness_limit": "10s"}),
        )
    with pytest.raises(UnifiedRuntimeContractError, match="alignmentPolicy"):
        validate_market_data_subscription_contract(
            instrument=instrument,
            subscription=subscription.model_copy(update={"alignment_policy": "nearest"}),
        )


def test_perpetual_funding_object_round_trip_and_hash_are_deterministic() -> None:
    instrument = InstrumentRefV1.model_validate(_instrument_payload("CRYPTO_PERPETUAL"))
    subscription = _subscription(instrument, "funding")
    envelope = _envelope(
        instrument,
        "funding",
        {
            "fundingRateDecimal": "0.0001",
            "nextFundingTime": "2026-08-02T08:00:00Z",
        },
    )

    definition = validate_market_data_object_contract(
        instrument=instrument,
        subscription=subscription,
        envelope=envelope,
    )
    hashed = envelope.with_computed_hash()
    round_trip = MarketDataObjectEnvelopeV1.model_validate(
        hashed.model_dump(by_alias=True, exclude_none=True, mode="json")
    )

    assert definition.required_capability_id == "market_data.funding.v1"
    assert round_trip.object_hash == hashed.object_hash


def test_option_greeks_require_explicit_underlying_and_canonical_decimals() -> None:
    instrument = InstrumentRefV1.model_validate(_instrument_payload("OPTION"))
    subscription = _subscription(instrument, "greeks")
    payload = {
        "deltaDecimal": "0.5",
        "gammaDecimal": "0.02",
        "thetaDecimal": "-0.1",
        "vegaDecimal": "0.2",
        "impliedVolatilityDecimal": "0.25",
    }
    envelope = _envelope(
        instrument,
        "greeks",
        payload,
        related_instrument_id=instrument.underlying_instrument_id,
    )

    validate_market_data_object_contract(
        instrument=instrument,
        subscription=subscription,
        envelope=envelope,
    )

    missing_underlying = envelope.model_copy(update={"related_instrument_id": None})
    with pytest.raises(UnifiedRuntimeContractError, match="underlying"):
        validate_market_data_object_contract(
            instrument=instrument,
            subscription=subscription,
            envelope=missing_underlying,
        )

    noncanonical_payload = deepcopy(payload)
    noncanonical_payload["deltaDecimal"] = "0.500"
    with pytest.raises(UnifiedRuntimeContractError, match="canonical Decimal"):
        validate_market_data_object_contract(
            instrument=instrument,
            subscription=subscription,
            envelope=_envelope(
                instrument,
                "greeks",
                noncanonical_payload,
                related_instrument_id=instrument.underlying_instrument_id,
            ),
        )


def test_u5_market_data_contract_rejects_wrong_asset_schema_and_binary_float() -> None:
    spot = InstrumentRefV1.model_validate(_instrument_payload("CRYPTO_SPOT"))
    mark_subscription = _subscription(spot, "mark")
    mark = _envelope(spot, "mark", {"markPriceDecimal": "65000"})
    with pytest.raises(UnifiedRuntimeContractError, match="not supported"):
        validate_market_data_object_contract(
            instrument=spot,
            subscription=mark_subscription,
            envelope=mark,
        )

    wrong_schema = mark_subscription.model_copy(
        update={"object_schema_version": "market-data.mark.v2"}
    )
    with pytest.raises(UnifiedRuntimeContractError, match="objectSchemaVersion"):
        validate_market_data_object_contract(
            instrument=spot,
            subscription=wrong_schema,
            envelope=mark,
        )

    with pytest.raises(ValidationError, match="float"):
        _envelope(spot, "trade", {"priceDecimal": 1.5, "quantityDecimal": "1"})


def test_market_data_object_envelope_rejects_unknown_fields() -> None:
    instrument = InstrumentRefV1.model_validate(_instrument_payload("CRYPTO_PERPETUAL"))
    payload = _envelope(
        instrument,
        "mark",
        {"markPriceDecimal": "65000"},
    ).model_dump(by_alias=True, mode="json")
    payload["executionAllowed"] = True

    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        MarketDataObjectEnvelopeV1.model_validate(payload)


@pytest.mark.parametrize("missing", ["source", "metadataHash"])
def test_perpetual_price_objects_require_provenance(missing: str) -> None:
    instrument = InstrumentRefV1.model_validate(_instrument_payload("CRYPTO_PERPETUAL"))
    payload = _envelope(
        instrument,
        "mark",
        {"markPriceDecimal": "65000"},
    ).model_dump(by_alias=True, mode="json")
    payload.pop(missing)

    with pytest.raises(ValidationError, match="source and metadataHash"):
        MarketDataObjectEnvelopeV1.model_validate(payload)
