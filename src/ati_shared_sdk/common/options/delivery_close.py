"""Manual stock exits retain their physical-delivery ownership and quantity proof."""

from datetime import timedelta
from .symbols import UnderlyingSymbol
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import decimal_string, decimal_value, digest, utc_datetime
from .cash_reduction import CashReductionQuery
from .delivery_lots import OwnedDeliveryLot
from .errors import require
from .models import ExecutionTarget


class DeliveryCloseRequest(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    basket_id: Identifier
    round_id: Identifier
    lot_id: Hash
    event_ref: Hash
    quantity: int = Field(ge=1, le=2**53 - 1)
    limit_price: str

    @field_validator('limit_price')
    @classmethod
    def positive_price(cls, value):
        require(decimal_value(value) > 0, 'DELIVERY_CLOSE_INVALID', 'A positive stock limit price is required.')
        return decimal_string(decimal_value(value))

    @property
    def request_ref(self):
        return digest(self.model_dump(mode='json'))


class DeliveryCloseAllocation(EvidenceModel):
    request: DeliveryCloseRequest
    lot: OwnedDeliveryLot
    order_id: int = Field(ge=1)
    order_payload_hash: Hash
    instrument_id: Identifier
    symbol: UnderlyingSymbol
    owner_domain: Literal['MANUAL'] = 'MANUAL'
    owner_id: Identifier

    @model_validator(mode='after')
    def exact_delivery(self):
        request, lot = self.request, self.lot
        require((request.lot_id, request.event_ref, request.basket_id, request.round_id, self.symbol, self.owner_id) ==
                (lot.lot_id, lot.event_ref, lot.basket_id, lot.round_id, lot.underlying, 'delivery:' + lot.round_id)
                and request.quantity <= abs(lot.signed_delivered_shares),
                'DELIVERY_CLOSE_INVALID', 'Stock exit must retain one exact attributed delivery lot.')
        return self

    @property
    def context(self):
        return self.request.context

    @property
    def reduction_ref(self):
        return digest(self.model_dump(mode='json'))

    @property
    def quantity(self):
        return self.request.quantity

    @property
    def signed_quantity(self):
        return -self.quantity if self.lot.signed_delivered_shares > 0 else self.quantity

    @property
    def side(self):
        return 'SELL' if self.signed_quantity < 0 else 'BUY'


class DeliveryReductionEvidence(EvidenceModel):
    query: CashReductionQuery
    allocation: DeliveryCloseAllocation
    checked_at: str

    @model_validator(mode='after')
    def exact_query(self):
        require(self.query.context == self.allocation.context and self.query.reduction_ref == self.allocation.reduction_ref,
                'DELIVERY_CLOSE_INVALID', 'Delivery proof differs from the reserved stock exit.')
        utc_datetime(self.checked_at)
        return self


class DeliveryCloseReceipt(EvidenceModel):
    request: DeliveryCloseRequest
    order_id: int | None = Field(default=None, ge=1)
    phase: Literal['PENDING', 'RESERVED', 'SENDING', 'ACKNOWLEDGED', 'UNKNOWN', 'SETTLED']
    closed_shares: int = Field(ge=0)
    reserved_shares: int = Field(ge=0)
    settlement_ref: Hash | None

    @model_validator(mode='after')
    def bounded_quantity(self):
        require(self.closed_shares + self.reserved_shares <= self.request.quantity
                and ((self.phase == 'SETTLED') == (self.settlement_ref is not None)),
                'DELIVERY_CLOSE_INVALID', 'Only actual terminal executions consume the reserved delivery quantity.')
        return self


def require_delivery_account(evidence, proof=None, *, now, inventory=True):
    """Keep the original Account checkpoint; waive only its attributed-stock review.

    Other ownership, option-position, permission and lifecycle discrepancies are
    still blocking. A naked reducing flag cannot invoke this exception.
    """
    allowed = {'DELIVERED_ASSET_REVIEW_REQUIRED', 'OWNERSHIP_INCOMPLETE'}
    require(evidence.complete or (
        set(evidence.blocking_reasons) <= allowed
        and set(evidence.ownership.quality_reasons) == {'DELIVERED_ASSET_REVIEW_REQUIRED'}
        and not evidence.ownership.unresolved_order_refs),
        'ACCOUNT_RECONCILIATION_REQUIRED', 'Only attributed delivery-stock review may accompany a delivery exit.')
    if proof is None:
        require(not inventory, 'DELIVERY_CLOSE_INVALID', 'Delivery admission requires its reserved ownership proof.')
        return
    require(isinstance(proof, DeliveryReductionEvidence) and proof.query.context == evidence.observation.execution_target,
            'EXECUTION_TARGET_CHANGED', 'Delivery ownership and Account evidence differ.')
    require(utc_datetime(proof.checked_at) <= now < utc_datetime(proof.checked_at) + timedelta(seconds=2),
            'DELIVERY_CLOSE_STALE', 'Delivery quantity proof needs refresh.')
    if not inventory:
        return
    allocation = proof.allocation
    native = require_stock_position(evidence, allocation.instrument_id, now=now, symbol=allocation.symbol)
    require(native * allocation.signed_quantity < 0 and abs(native) >= allocation.quantity,
            'DELIVERY_REDUCE_ONLY_REQUIRED', 'The requested stock exit must reduce current native inventory without crossing zero.')


def require_stock_position(evidence, instrument_id, *, now, symbol=None):
    stocks = evidence.observation.stock_inventory
    callback = (stocks is not None and stocks.provider_id == 'ALPACA'
                and stocks.source == 'ALPACA_STOCK_CALLBACK'
                and stocks.reason_codes == ['ALPACA_STOCK_CALLBACKS_PARTIAL'])
    require(stocks is not None and ((stocks.complete and not stocks.reason_codes) or callback),
            'STOCK_INVENTORY_UNAVAILABLE', 'Delivery exit requires current native stock position evidence.')
    require(0 <= (now - utc_datetime(stocks.as_of)).total_seconds() <= 5,
            'STOCK_INVENTORY_STALE', 'Native stock inventory needs refresh.')
    matches = [item for item in stocks.positions if item.instrument_id == instrument_id]
    require(len(matches) == 1 and (symbol is None or matches[0].symbol == symbol) and matches[0].currency == 'USD',
            'STOCK_INVENTORY_UNAVAILABLE', 'Qualified stock must match an explicitly observed native position.')
    position = matches[0]
    require(0 <= (now - utc_datetime(position.broker_as_of)).total_seconds() <= 5,
            'STOCK_INVENTORY_STALE', 'Native stock position needs refresh.')
    return decimal_value(position.signed_quantity)
