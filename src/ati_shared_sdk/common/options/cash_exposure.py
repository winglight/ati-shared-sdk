"""Full-cash bounds for qualified cash assets; never a broker margin approval."""

from datetime import datetime, timedelta
from decimal import localcontext
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import decimal_string, decimal_value, digest, utc_datetime, utc_string
from .errors import require
from .models import ExecutionTarget

SOURCE = "cash-limit-v1"


class CashQualificationRequest(EvidenceModel):
    context: ExecutionTarget
    symbol: Identifier
    exchange: Identifier
    currency: Literal["USD"]
    limit_price: str

    @field_validator("limit_price")
    @classmethod
    def positive_price(cls, value):
        require(decimal_value(value) > 0, "EXPOSURE_ESTIMATE_INVALID", "Qualification requires a positive limit price.")
        return decimal_string(decimal_value(value))


class CashOrderInput(EvidenceModel):
    context: ExecutionTarget
    order_payload_hash: Hash
    instrument_id: Identifier
    symbol: Identifier
    asset_class: Literal["US_EQUITY", "US_OPTION", "FUTURE", "CRYPTO_SPOT", "CRYPTO_PERPETUAL"]
    side: Literal["BUY", "SELL"]
    quantity: str
    order_type: str
    limit_price: str | None
    currency: str
    reduce_only: bool
    position_effect: str | None

    @field_validator("quantity", "limit_price")
    @classmethod
    def exact(cls, value):
        return None if value is None else decimal_string(decimal_value(value))


class CashInstrumentEvidence(EvidenceModel):
    """Server-qualified instrument facts, including native source provenance."""
    context: ExecutionTarget
    instrument_id: Identifier
    symbol: Identifier
    asset_class: str
    currency: str
    multiplier: str
    quantity_step: str
    price_step: str
    source_ref: Identifier
    as_of: str
    expires_at: str

    @field_validator("multiplier", "quantity_step", "price_step")
    @classmethod
    def positive(cls, value):
        require(decimal_value(value) > 0, "EXPOSURE_ESTIMATE_INVALID", "Instrument increments must be positive.")
        return decimal_string(decimal_value(value))

    @model_validator(mode="after")
    def validity(self):
        require(utc_datetime(self.as_of) < utc_datetime(self.expires_at), "EXPOSURE_ESTIMATE_EXPIRED", "Qualification needs bounded validity.")
        return self


class CashFeeBound(EvidenceModel):
    """Versioned server policy covering all fees within explicit order caps.

    Null means unknown. Zero is an explicit bound, not a missing-data default.
    This input must come from an authenticated policy source, never order metadata.
    """
    policy_id: Identifier
    source_ref: Identifier
    instrument_id: Identifier
    currency: str
    max_quantity: str
    max_notional_cash: str
    opening_fee_cash: str | None
    closing_fee_cash: str | None
    as_of: str
    expires_at: str

    @field_validator("max_quantity", "max_notional_cash", "opening_fee_cash", "closing_fee_cash")
    @classmethod
    def exact(cls, value):
        if value is None: return None
        require(decimal_value(value) >= 0, "EXPOSURE_ESTIMATE_INVALID", "A cash bound cannot be negative.")
        return decimal_string(decimal_value(value))

    @model_validator(mode="after")
    def validity(self):
        require(decimal_value(self.max_quantity) > 0 and decimal_value(self.max_notional_cash) > 0,
                "EXPOSURE_ESTIMATE_INVALID", "Fee policy must specify positive coverage caps.")
        require(utc_datetime(self.as_of) < utc_datetime(self.expires_at), "EXPOSURE_ESTIMATE_EXPIRED", "Fee policy needs bounded validity.")
        return self


class CashExposureEstimate(EvidenceModel):
    order: CashOrderInput
    instrument: CashInstrumentEvidence
    fees: CashFeeBound
    notional_cash: str
    required_cash: str
    required_buying_power: str
    incremental_max_loss_cash: str
    estimation_source: Literal["cash-limit-v1", "cash-owned-close-v1", "delivery-owned-close-v1"]
    estimation_as_of: str
    expires_at: str

    @property
    def evidence_hash(self):
        return digest(self.model_dump(mode="json"))


class CashAdmissionPolicy(EvidenceModel):
    context: ExecutionTarget
    policy_id: Identifier
    revision: int = Field(ge=1, le=2**53 - 1)
    enabled: bool
    as_of: str
    expires_at: str
    fees: CashFeeBound | None

    @model_validator(mode="after")
    def validate_policy(self):
        require(utc_datetime(self.as_of) < utc_datetime(self.expires_at), "EXPOSURE_POLICY_UNAVAILABLE", "Policy needs bounded validity.")
        require(not self.enabled or self.fees is not None, "EXPOSURE_ESTIMATE_UNAVAILABLE", "Enabled cash policy requires explicit fee coverage.")
        return self


def estimate_cash_opening(order: CashOrderInput, instrument: CashInstrumentEvidence,
                          fees: CashFeeBound, *, now: datetime) -> CashExposureEstimate:
    """Reserve full limit notional plus opening and emergency-close fee bounds.

    No leverage discount, presumed sale proceeds, market-price proxy, automatic
    currency conversion, or caller-declared reduction is an estimate here.
    """
    order = CashOrderInput.model_validate(order.model_dump(mode="json"))
    instrument = CashInstrumentEvidence.model_validate(instrument.model_dump(mode="json"))
    fees = CashFeeBound.model_validate(fees.model_dump(mode="json"))
    require(order.context == instrument.context, "EXECUTION_TARGET_CHANGED", "Qualification belongs to another context.")
    require((order.instrument_id, order.symbol, order.asset_class, order.currency) ==
            (instrument.instrument_id, instrument.symbol, instrument.asset_class, instrument.currency) and
            (fees.instrument_id, fees.currency) == (order.instrument_id, order.currency),
            "EXPOSURE_ESTIMATE_INVALID", "Instrument and fee policy must match the actual order.")
    require(order.asset_class in {"US_EQUITY", "CRYPTO_SPOT"} and order.side == "BUY" and order.order_type == "LMT" and
            order.currency == "USD" and decimal_value(instrument.multiplier) == 1,
            "EXPOSURE_ESTIMATE_UNAVAILABLE", "Full-cash estimation requires a USD cash-asset buy limit order.")
    require(not order.reduce_only and order.position_effect not in {"CLOSE", "REDUCE", "REVERSE"},
            "EXPOSURE_REDUCTION_REQUIRES_OWNERSHIP", "Closing flags do not prove owned reductions.")
    require(order.limit_price is not None and fees.opening_fee_cash is not None and fees.closing_fee_cash is not None,
            "EXPOSURE_ESTIMATE_UNAVAILABLE", "Limit price and both fee bounds must be known.")
    start = utc_datetime(instrument.as_of)
    end = min(utc_datetime(instrument.expires_at), utc_datetime(fees.expires_at), start + timedelta(seconds=30))
    require(now.tzinfo is not None and max(utc_datetime(instrument.as_of), utc_datetime(fees.as_of)) <= now < end,
            "EXPOSURE_ESTIMATE_EXPIRED", "Qualification and fee evidence must both be current.")
    with localcontext() as ctx:
        ctx.prec = 160
        quantity, price = decimal_value(order.quantity), decimal_value(order.limit_price)
        require(quantity > 0 and price > 0 and quantity % decimal_value(instrument.quantity_step) == 0 and
                price % decimal_value(instrument.price_step) == 0,
                "EXPOSURE_ESTIMATE_INVALID", "Quantity and price must be positive and align with qualified increments.")
        notional = quantity * price
        require(quantity <= decimal_value(fees.max_quantity) and notional <= decimal_value(fees.max_notional_cash),
                "EXPOSURE_ESTIMATE_UNAVAILABLE", "Order exceeds certified fee-policy coverage.")
        total = notional + decimal_value(fees.opening_fee_cash) + decimal_value(fees.closing_fee_cash)
    cash = decimal_string(total)
    return CashExposureEstimate(order=order, instrument=instrument, fees=fees, notional_cash=decimal_string(notional),
        required_cash=cash, required_buying_power=cash, incremental_max_loss_cash=cash,
        estimation_source=SOURCE, estimation_as_of=utc_string(start), expires_at=utc_string(end))


def estimate_cash_order(order, instrument, fees, *, now, delivery_close=False):
    if not delivery_close and (order.side != "SELL" or order.position_effect != "CLOSE"):
        return estimate_cash_opening(order, instrument, fees, now=now)
    require(not delivery_close or (order.reduce_only and order.position_effect == 'CLOSE'),
            'DELIVERY_CLOSE_INVALID', 'Delivery exits require an explicit reducing stock close.')
    require(order.asset_class == "US_EQUITY", "EXPOSURE_ESTIMATE_UNAVAILABLE", "Owned cash closes currently require stocks.")
    # Reuse identical qualification, increments, currency and policy coverage;
    # ownership is independently reserved by Orders and verified by Risk.
    opening = CashOrderInput.model_validate({**order.model_dump(mode="json"),
        "side": "BUY", "position_effect": "OPEN", "reduce_only": False})
    checked = estimate_cash_opening(opening, instrument, fees, now=now)
    with localcontext() as context:
        context.prec = 160
        cash = decimal_value(fees.closing_fee_cash)
        if delivery_close and order.side == 'BUY':
            cash += decimal_value(checked.notional_cash)
    return CashExposureEstimate.model_validate({**checked.model_dump(mode="json"), "order": order.model_dump(mode="json"),
        "required_cash": decimal_string(cash), "required_buying_power": decimal_string(cash),
        "incremental_max_loss_cash": "0", "estimation_source": "delivery-owned-close-v1" if delivery_close else "cash-owned-close-v1"})
