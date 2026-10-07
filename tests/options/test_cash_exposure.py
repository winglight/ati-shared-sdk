from datetime import timedelta
from decimal import localcontext

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.cash_exposure import (
    CashAdmissionPolicy, CashFeeBound, CashInstrumentEvidence, CashOrderInput, estimate_cash_opening,
)
from ati_shared_sdk.common.options.canonical import digest, utc_datetime, utc_string
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget


def copy(model, **changes):
    return type(model).model_validate({**model.model_dump(mode="json"), **changes})


def inputs():
    now = utc_datetime("2026-10-07T14:00:00Z")
    target = ExecutionTarget(account_id="account", broker="ALPACA", environment="PAPER", profile_id="paper", expected_generation=1)
    order = CashOrderInput(context=target, order_payload_hash=digest("normalized-order"), instrument_id="alpaca-asset-SPY",
        symbol="SPY", asset_class="US_EQUITY", side="BUY", quantity="3", order_type="LMT", limit_price="20.01",
        currency="USD", reduce_only=False, position_effect="OPEN")
    instrument = CashInstrumentEvidence(context=target, instrument_id=order.instrument_id, symbol="SPY", asset_class="US_EQUITY",
        currency="USD", multiplier="1", quantity_step="1", price_step="0.01", source_ref="qualification-1",
        as_of=utc_string(now), expires_at=utc_string(now + timedelta(seconds=60)))
    fees = CashFeeBound(policy_id="fees-v7", source_ref="verified-fee-schedule-7", instrument_id=order.instrument_id,
        currency="USD", max_quantity="100", max_notional_cash="10000", opening_fee_cash="0.13", closing_fee_cash="0.17",
        as_of=utc_string(now - timedelta(days=1)), expires_at=utc_string(now + timedelta(days=1)))
    return now, order, instrument, fees


def test_full_cash_bound_and_immutable_evidence_are_deterministic_under_low_decimal_precision():
    now, order, instrument, fees = inputs()
    with localcontext() as context:
        context.prec = 2
        result = estimate_cash_opening(order, instrument, fees, now=now)
    assert result.notional_cash == "60.03"
    assert result.required_cash == result.required_buying_power == result.incremental_max_loss_cash == "60.33"
    assert result.expires_at == utc_string(now + timedelta(seconds=30))
    assert estimate_cash_opening(order, instrument, fees, now=now + timedelta(seconds=1)) == result
    assert result.evidence_hash != estimate_cash_opening(order, instrument, copy(fees, policy_id="fees-v8"), now=now).evidence_hash


def test_fractional_cash_asset_and_explicit_zero_fees_preserve_twelve_places():
    now, order, instrument, fees = inputs()
    order = copy(order, asset_class="CRYPTO_SPOT", quantity="0.000000000001", limit_price="1")
    instrument = copy(instrument, asset_class="CRYPTO_SPOT", quantity_step="0.000000000001")
    result = estimate_cash_opening(order, instrument, copy(fees, opening_fee_cash="0", closing_fee_cash="0"), now=now)
    assert result.required_cash == "0.000000000001"


@pytest.mark.parametrize("changes", [
    {"side": "SELL"}, {"order_type": "MKT"}, {"order_type": "STP"}, {"limit_price": None},
    {"reduce_only": True}, {"position_effect": "CLOSE"}, {"position_effect": "REVERSE"},
    {"quantity": "0"}, {"quantity": "-1"}, {"quantity": "0.5"}, {"limit_price": "20.011"},
    {"limit_price": "0"}, {"symbol": "QQQ"}, {"instrument_id": "another"},
])
def test_unbounded_or_mismatched_orders_do_not_produce_cash_estimates(changes):
    now, order, instrument, fees = inputs()
    with pytest.raises(OptionDomainError):
        estimate_cash_opening(copy(order, **changes), instrument, fees, now=now)


@pytest.mark.parametrize("asset", ["FUTURE", "CRYPTO_PERPETUAL", "US_OPTION"])
def test_matching_qualified_margin_assets_still_require_their_own_estimator(asset):
    now, order, instrument, fees = inputs()
    with pytest.raises(OptionDomainError, match="EXPOSURE_ESTIMATE_UNAVAILABLE"):
        estimate_cash_opening(copy(order, asset_class=asset), copy(instrument, asset_class=asset), fees, now=now)


@pytest.mark.parametrize("changes", [{"currency": "USDT"}, {"currency": "EUR"}, {"multiplier": "100"}])
def test_no_implicit_fx_or_contract_multiplier(changes):
    now, order, instrument, fees = inputs()
    if "currency" in changes:
        order, fees = copy(order, **changes), copy(fees, **changes)
    with pytest.raises(OptionDomainError, match="EXPOSURE_ESTIMATE_UNAVAILABLE"):
        estimate_cash_opening(order, copy(instrument, **changes), fees, now=now)


@pytest.mark.parametrize("changes", [
    {"opening_fee_cash": None}, {"closing_fee_cash": None}, {"max_quantity": "2"},
    {"max_notional_cash": "60.02"}, {"instrument_id": "other"},
])
def test_unknown_or_out_of_scope_fees_cannot_default_to_zero(changes):
    now, order, instrument, fees = inputs()
    with pytest.raises(OptionDomainError):
        estimate_cash_opening(order, instrument, copy(fees, **changes), now=now)


@pytest.mark.parametrize("case", ["context", "expired-instrument", "expired-fee", "future-instrument", "future-fee", "naive", "maximum-age"])
def test_scoped_evidence_and_independent_validity(case):
    now, order, instrument, fees = inputs()
    if case == "context": instrument = copy(instrument, context=copy(order.context, expected_generation=2))
    if case == "expired-instrument": instrument = copy(instrument, as_of=utc_string(now - timedelta(seconds=2)), expires_at=utc_string(now))
    if case == "expired-fee": fees = copy(fees, expires_at=utc_string(now))
    if case == "future-instrument": instrument = copy(instrument, as_of=utc_string(now + timedelta(seconds=1)))
    if case == "future-fee": fees = copy(fees, as_of=utc_string(now + timedelta(seconds=1)))
    if case == "naive": now = now.replace(tzinfo=None)
    if case == "maximum-age": now += timedelta(seconds=30)
    with pytest.raises(OptionDomainError):
        estimate_cash_opening(order, instrument, fees, now=now)


def test_no_rounding_of_excess_precision_or_float_coercion_and_unknown_policy_is_not_disabled():
    now, order, instrument, fees = inputs()
    with pytest.raises(ValidationError): copy(order, quantity=1.5)
    with pytest.raises(ValidationError): copy(fees, opening_fee_cash="-0.01")
    tiny = copy(order, quantity="0.000000000001", limit_price="0.01")
    with pytest.raises(OptionDomainError, match="DECIMAL_INVALID"):
        estimate_cash_opening(tiny, copy(instrument, quantity_step=tiny.quantity), fees, now=now)
    with pytest.raises(ValidationError):
        CashAdmissionPolicy(context=order.context, policy_id="policy", revision=1, enabled=True,
            as_of=utc_string(now), expires_at=utc_string(now + timedelta(seconds=5)), fees=None)
