"""Explicit ownership of broker lifecycle facts; delivered assets stay review-only."""

from decimal import Decimal, localcontext
from typing import Literal

from pydantic import Field, model_validator, model_serializer

from .account_evidence import EvidenceModel, Hash, Identifier, LifecycleEvidence, Quantity, account_key
from .canonical import decimal_value, digest, utc_datetime
from .errors import require
from .models import ExecutionTarget


class LifecycleLotChoice(EvidenceModel):
    lot_id: Identifier
    contracts: int = Field(ge=1, le=2**53 - 1)


class LifecycleAllocationRequest(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    event_ref: Hash
    previous_event_ref: Hash | None
    allocations: list[LifecycleLotChoice] = Field(max_length=1000)

    @model_validator(mode="after")
    def unique_lots(self):
        require(len({item.lot_id for item in self.allocations}) == len(self.allocations),
                "LIFECYCLE_ALLOCATION_INVALID", "Each owned lot can appear only once.")
        return self


class LifecycleLotAttribution(EvidenceModel):
    lot_id: Identifier
    basket_id: Identifier
    round_id: Identifier
    leg_id: Identifier
    contract_id: Identifier
    signed_option_contracts_delta: Quantity
    delivered_shares: Quantity
    cash_delta: str


class LifecycleAllocationReceipt(EvidenceModel):
    request: LifecycleAllocationRequest
    request_hash: Hash
    event: LifecycleEvidence
    account_checkpoint: Hash
    attributions: list[LifecycleLotAttribution] = Field(max_length=1000)
    financial_sequence: int = Field(ge=1, le=2**53 - 1)
    disposition: Literal["REVIEW_ONLY"]
    review_required: bool
    allocated_at: str

    @model_validator(mode="after")
    def conserved(self):
        event = self.event
        require(self.request_hash == digest(self.request.model_dump(mode="json"))
                and self.request.event_ref == event.revision_ref,
                "LIFECYCLE_ALLOCATION_INVALID", "Receipt must retain its exact request and broker revision.")
        choices = {item.lot_id: item.contracts for item in self.request.allocations}
        require(len(self.attributions) == len(choices) and {item.lot_id for item in self.attributions} == set(choices),
                "LIFECYCLE_ALLOCATION_INVALID", "Attribution must cover the requested lots exactly.")
        require(event.kind in {"EXERCISE", "ASSIGNMENT", "EXPIRATION"},
                "LIFECYCLE_ALLOCATION_UNSUPPORTED", "Only explicit option retirement revisions can change owned option lots.")
        if event.signed_option_contracts_delta == 0:
            require(event.correction_of_revision is not None and self.request.previous_event_ref is not None
                    and not choices and event.delivered_shares == 0 and decimal_value(event.cash_delta) == 0,
                    "LIFECYCLE_ALLOCATION_INVALID", "Zero retirement must explicitly replace a previous allocation with zero option, stock and cash effects.")
        else:
            require(bool(choices), "LIFECYCLE_ALLOCATION_INVALID", "Nonzero retirement requires owned lots.")
        sign = 1 if event.signed_option_contracts_delta > 0 else -1
        require(all(item.contract_id == event.contract_id and
                    item.signed_option_contracts_delta == sign * choices[item.lot_id] for item in self.attributions),
                "LIFECYCLE_ALLOCATION_INVALID", "Attributions must preserve the native contract and direction.")
        with localcontext() as ctx:
            ctx.prec = 160
            cash = sum((decimal_value(item.cash_delta) for item in self.attributions), Decimal(0))
        require(sum(item.signed_option_contracts_delta for item in self.attributions) == event.signed_option_contracts_delta
                and sum(item.delivered_shares for item in self.attributions) == event.delivered_shares
                and cash == decimal_value(event.cash_delta),
                "LIFECYCLE_ALLOCATION_INVALID", "Option quantity, delivered shares and cash must be conserved.")
        require(self.review_required == (event.delivered_shares != 0 or decimal_value(event.cash_delta) != 0),
                "LIFECYCLE_ALLOCATION_INVALID", "Delivered assets and cash require review.")
        utc_datetime(self.allocated_at)
        return self


class LifecycleAllocationQuery(EvidenceModel):
    context: ExecutionTarget
    after_sequence: int = Field(ge=0, le=2**53 - 1)
    limit: int = Field(ge=1, le=200)


class LifecycleLotIdentity(EvidenceModel):
    lot_id: Identifier
    basket_id: Identifier
    round_id: Identifier
    leg_id: Identifier
    contract_id: Identifier


class LifecycleAllocationPage(EvidenceModel):
    query: LifecycleAllocationQuery
    receipts: list[LifecycleAllocationReceipt] = Field(max_length=200)
    next_sequence: int = Field(ge=0, le=2**53 - 1)
    has_more: bool
    affected_lots: dict[Hash, list[LifecycleLotIdentity]] = Field(default_factory=dict, max_length=200)

    @model_serializer(mode='wrap')
    def preserve_existing_wire(self, handler):
        value=handler(self)
        if not self.affected_lots:
            value.pop('affected_lots',None)
        return value

    @model_validator(mode="after")
    def page_bounds(self):
        sequences = [item.financial_sequence for item in self.receipts]
        reversals={item.event.revision_ref for item in self.receipts if not item.attributions
            and item.event.signed_option_contracts_delta==0 and item.request.previous_event_ref is not None}
        contracts={item.event.revision_ref:item.event.contract_id for item in self.receipts}
        require(set(self.affected_lots)<=reversals and all(len(lots)<=1000 and
            len({lot.lot_id for lot in lots})==len(lots) and all(lot.contract_id==contracts[ref] for lot in lots)
            for ref,lots in self.affected_lots.items()),
            'LIFECYCLE_ALLOCATION_RESPONSE_INVALID','Affected identities must describe returned zero revisions only.')
        require(len(sequences) <= self.query.limit and sequences == sorted(set(sequences))
                and all(value > self.query.after_sequence for value in sequences)
                and self.next_sequence == (sequences[-1] if sequences else self.query.after_sequence)
                and (not self.has_more or len(sequences) == self.query.limit)
                and all(account_key(item.request.context) == account_key(self.query.context) for item in self.receipts),
                "LIFECYCLE_ALLOCATION_RESPONSE_INVALID", "Lifecycle page must retain account scope and ordered cursor bounds.")
        return self
