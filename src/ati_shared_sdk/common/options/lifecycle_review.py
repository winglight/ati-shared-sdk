"""Current native lifecycle revision and exact lots for explicit user review."""
from pydantic import Field, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier, LifecycleEvidence, account_key
from .canonical import utc_datetime
from .errors import require
from .lifecycle_allocation import LifecycleAllocationReceipt
from .models import ExecutionTarget


class LifecycleReviewQuery(EvidenceModel):
    context: ExecutionTarget
    event_ref: Hash


class LifecycleReviewLot(EvidenceModel):
    lot_id: Identifier
    basket_id: Identifier
    round_id: Identifier
    leg_id: Identifier
    contract_id: Identifier
    signed_remaining_contracts: int = Field(ge=-(2**53-1), le=2**53-1)
    reserved_close_contracts: int = Field(ge=0, le=2**53-1)
    available_contracts: int = Field(ge=0, le=2**53-1)


class LifecycleReviewEvidence(EvidenceModel):
    query: LifecycleReviewQuery
    event: LifecycleEvidence
    previous: LifecycleAllocationReceipt | None
    lots: list[LifecycleReviewLot] = Field(max_length=1000)
    account_checkpoint: Hash
    account_as_of: str
    observed_at: str

    @model_validator(mode='after')
    def exact_scope(self):
        require(self.event.revision_ref == self.query.event_ref
            and len({lot.lot_id for lot in self.lots}) == len(self.lots)
            and all(lot.contract_id == self.event.contract_id
                and lot.available_contracts <= abs(lot.signed_remaining_contracts)
                and (not lot.reserved_close_contracts or lot.available_contracts == 0)
                and (not lot.available_contracts or lot.signed_remaining_contracts*self.event.signed_option_contracts_delta<0) for lot in self.lots),
            'LIFECYCLE_REVIEW_INVALID','Review must identify the exact native event and unique unreserved contract lots.')
        if self.previous:
            previous=self.previous
            require(account_key(previous.request.context) == account_key(self.query.context)
                and (previous.event.source,previous.event.activity_id,previous.event.contract_id,previous.event.kind) ==
                    (self.event.source,self.event.activity_id,self.event.contract_id,self.event.kind)
                and previous.event.revision <= self.event.revision,
                'LIFECYCLE_REVIEW_INVALID','Previous attribution must belong to this native activity and account.')
        utc_datetime(self.account_as_of)
        utc_datetime(self.observed_at)
        return self
