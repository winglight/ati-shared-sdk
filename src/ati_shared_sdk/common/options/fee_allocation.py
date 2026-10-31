"""Reviewed attribution of an immutable account fee, without caller amounts."""

from pydantic import Field, model_validator

from .account_evidence import AccountFeeEvidence, EvidenceModel, Hash, Identifier
from .canonical import digest, utc_datetime
from .errors import require
from .models import ExecutionTarget, FeeRevision


class PendingFeeQuery(EvidenceModel):
    # Compatibility input only: legacy connection metadata never selects a ledger.
    @model_validator(mode="before")
    @classmethod
    def ignore_legacy_context(cls, value):
        if isinstance(value, dict):
            value = dict(value)
            value.pop("context", None)
        return value

    fill_id: Identifier | None = None
    basket_id: Identifier
    after_cursor: int = Field(ge=0, le=2**53 - 1)
    limit: int = Field(ge=1, le=100)


class PendingFee(EvidenceModel):
    cursor: int = Field(ge=1, le=2**53 - 1)
    fee_key: Hash
    fee_hash: Hash
    fee: AccountFeeEvidence
    reason: Identifier | None

    @model_validator(mode="after")
    def source_identity(self):
        require(self.fee_key == self.fee.fee_key and self.fee_hash == digest(self.fee.model_dump(mode="json")),
                "FEE_ALLOCATION_INVALID", "Pending fee differs from its retained source.")
        return self


class PendingFeePage(EvidenceModel):
    query: PendingFeeQuery
    fees: list[PendingFee] = Field(max_length=100)
    next_cursor: int = Field(ge=0, le=2**53 - 1)
    has_more: bool

    @model_validator(mode="after")
    def exact_page(self):
        cursors = [item.cursor for item in self.fees]
        require(len(cursors) <= self.query.limit and cursors == sorted(set(cursors))
            and all(value > self.query.after_cursor for value in cursors)
            and self.next_cursor == (cursors[-1] if cursors else self.query.after_cursor)
            and (bool(cursors) or not self.has_more), "FEE_ALLOCATION_INVALID", "Pending fee page has a cursor gap.")
        return self


class _FeeAllocationFields(EvidenceModel):
    basket_id: Identifier
    command_id: Identifier
    fee_key: Hash
    fee_hash: Hash
    fill_id: Identifier
    expected_fee_revision: int = Field(ge=0, le=2**53 - 2)
    reviewed_by: Identifier
    reason: str = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def explicit_review(self):
        require(bool(self.reason.strip()), "FEE_ALLOCATION_INVALID", "An attribution reason is required.")
        return self


class FeeAllocationRequest(_FeeAllocationFields):
    """Economic review command; retained execution evidence determines attribution."""
    @model_validator(mode="before")
    @classmethod
    def ignore_legacy_context(cls, value):
        if isinstance(value, dict):
            value = dict(value)
            value.pop("context", None)
        return value


class LegacyFeeAllocationRequest(_FeeAllocationFields):
    """Read-only retained receipt format. Never use its context to route a request."""
    context: ExecutionTarget


class FeeAllocationReceipt(EvidenceModel):
    request: LegacyFeeAllocationRequest | FeeAllocationRequest
    fee: AccountFeeEvidence
    revision: FeeRevision
    allocation_hash: Hash
    allocated_at: str

    @model_validator(mode="after")
    def exact_allocation(self):
        utc_datetime(self.allocated_at)
        require(self.fee.fee_key == self.request.fee_key and self.fee.broker_execution_id is None
            and digest(self.fee.model_dump(mode="json")) == self.request.fee_hash
            and self.revision.fill_id == self.request.fill_id
            and self.revision.revision == self.request.expected_fee_revision + 1
            and self.revision.status == "PROVISIONAL",
            "FEE_ALLOCATION_INVALID", "Reviewed attribution cannot change the source fee or claim finality.")
        return self
