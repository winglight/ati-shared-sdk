"""Attributed delivery effects with independently proven stock-exit balances."""
from .symbols import UnderlyingSymbol
from typing import Literal
from pydantic import Field, field_validator, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier, Quantity, account_key
from .canonical import decimal_string, decimal_value, digest, utc_datetime
from .errors import require
from .lifecycle_allocation import LifecycleAllocationReceipt
from .models import ExecutionTarget


class DeliveryLotQuery(EvidenceModel):
    context: ExecutionTarget
    basket_id: Identifier
    round_id: Identifier
    after_lot_id: Hash | None = None
    expected_checkpoint: Hash | None = None
    limit: int = Field(default=50,ge=1,le=200)

    @model_validator(mode='after')
    def cursor_version(self):
        require((self.after_lot_id is None)==(self.expected_checkpoint is None),
            'DELIVERY_QUERY_INVALID','A delivery cursor requires its exact projection checkpoint.')
        return self


class OwnedDeliveryLot(EvidenceModel):
    lot_id: Hash
    delivery_event_id: Hash
    event_ref: Hash
    revision: int = Field(ge=1,le=2**53-1)
    source_option_lot_id: Identifier
    basket_id: Identifier
    round_id: Identifier
    leg_id: Identifier
    contract_id: Identifier
    underlying: UnderlyingSymbol
    currency: Literal['USD']
    source: Identifier
    signed_delivered_shares: Quantity
    cash_delta: str
    effective_at: str | None
    effective_date: str | None
    allocated_at: str
    financial_sequence: int = Field(ge=1,le=2**53-1)
    disposition: Literal['REVIEW_ONLY']='REVIEW_ONLY'
    closed_shares: int = Field(default=0, ge=0, le=2**53-1)
    reserved_close_shares: int = Field(default=0, ge=0, le=2**53-1)

    @field_validator('cash_delta')
    @classmethod
    def exact_cash(cls,value):
        return decimal_string(decimal_value(value))

    @model_validator(mode='after')
    def source_precision(self):
        require(self.signed_delivered_shares!=0 and (self.effective_at is None)!=(self.effective_date is None),
            'DELIVERY_LOT_INVALID','A delivery lot retains nonzero attributed shares and original native time precision.')
        if self.effective_at: utc_datetime(self.effective_at)
        if self.effective_date:
            from datetime import date
            require(date.fromisoformat(self.effective_date).isoformat()==self.effective_date,
                'DELIVERY_LOT_INVALID','Delivery date must retain its native ISO date.')
        utc_datetime(self.allocated_at)
        require(self.closed_shares + self.reserved_close_shares <= abs(self.signed_delivered_shares),
            'DELIVERY_QUANTITY_CONFLICT','Stock exits exceed the latest attributed delivery quantity.')
        return self

    @property
    def signed_remaining_shares(self):
        remaining=abs(self.signed_delivered_shares)-self.closed_shares
        return remaining if self.signed_delivered_shares>0 else -remaining

    @property
    def available_shares(self):
        return abs(self.signed_remaining_shares)-self.reserved_close_shares


def project_delivery_lots(receipts):
    """Replace each native activity revision, never sum historical corrections."""
    latest={}
    for value in receipts:
        receipt=LifecycleAllocationReceipt.model_validate(value.model_dump(mode='json'))
        key=(account_key(receipt.request.context),receipt.event.source,receipt.event.activity_id)
        previous=latest.get(key)
        if previous is not None and previous.event.revision==receipt.event.revision:
            require(previous==receipt,'LIFECYCLE_AUTHORITY_CONFLICT','One native revision cannot have two allocations.')
        if previous is None or previous.event.revision<receipt.event.revision:
            latest[key]=receipt
    result=[]
    for key,receipt in latest.items():
        event=receipt.event
        event_id=digest(list(key))
        for item in receipt.attributions:
            if not item.delivered_shares:
                continue
            require(len(result)<10000,'OWNERSHIP_EVIDENCE_LIMIT','Delivery projection exceeds its lot bound.')
            result.append(OwnedDeliveryLot(lot_id=digest([event_id,item.lot_id]),delivery_event_id=event_id,
                event_ref=event.revision_ref,revision=event.revision,source_option_lot_id=item.lot_id,
                basket_id=item.basket_id,round_id=item.round_id,leg_id=item.leg_id,contract_id=item.contract_id,
                underlying=event.underlying,currency=event.currency,source=event.source,
                signed_delivered_shares=item.delivered_shares,cash_delta=item.cash_delta,
                effective_at=event.effective_at,effective_date=event.effective_date,
                allocated_at=receipt.allocated_at,financial_sequence=receipt.financial_sequence))
    return sorted(result,key=lambda item:item.lot_id)


class DeliveryLotPage(EvidenceModel):
    query: DeliveryLotQuery
    items: list[OwnedDeliveryLot] = Field(max_length=200)
    checkpoint: Hash
    next_lot_id: Hash | None
    has_more: bool
    observed_at: str

    @model_validator(mode='after')
    def exact_page(self):
        ids=[item.lot_id for item in self.items]
        require(len(ids)<=self.query.limit and ids==sorted(set(ids))
            and (self.query.expected_checkpoint is None or self.query.expected_checkpoint==self.checkpoint)
            and all((item.basket_id,item.round_id)==(self.query.basket_id,self.query.round_id) for item in self.items)
            and all(self.query.after_lot_id is None or identity>self.query.after_lot_id for identity in ids)
            and self.next_lot_id==(ids[-1] if ids else self.query.after_lot_id)
            and (not self.has_more or len(ids)==self.query.limit),
            'DELIVERY_PAGE_INVALID','Delivery page must preserve frozen round scope and ordered bounds.')
        utc_datetime(self.observed_at)
        return self
