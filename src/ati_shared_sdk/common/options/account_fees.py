"""Account fee reporting; unallocated fees are never apportioned to legs."""

from typing import Literal

from pydantic import Field, model_validator

from .account_evidence import AccountFeeEvidence, EvidenceModel, Hash, Identifier
from .errors import require
from .models import ExecutionTarget


class AccountFeeEntry(EvidenceModel):
    cursor: int = Field(ge=1, le=2**53 - 1)
    fee_key: Hash
    fee: AccountFeeEvidence
    allocation_status: Literal["UNALLOCATED", "ALLOCATED"]

    @model_validator(mode="after")
    def verify_identity(self):
        require(self.fee_key == self.fee.fee_key, "FEE_EVIDENCE_INVALID", "Fee identity differs from its source activity.")
        return self


class AccountFeePage(EvidenceModel):
    execution_target: ExecutionTarget
    checkpoint: Hash
    fees: list[AccountFeeEntry] = Field(max_length=200)
    next_cursor: int = Field(ge=0, le=2**53 - 1)
    has_more: bool
    source_complete: bool
    quality_reasons: list[Identifier] = Field(max_length=1000)

    @model_validator(mode="after")
    def verify_page(self):
        cursors = [row.cursor for row in self.fees]
        require(cursors == sorted(set(cursors)) and (not cursors or self.next_cursor == cursors[-1]),
                "FEE_EVIDENCE_INVALID", "Fee page cursor does not follow its records.")
        require(not self.has_more or bool(cursors), "FEE_EVIDENCE_INVALID", "An empty page cannot have more records.")
        require(not self.source_complete or not self.quality_reasons,
                "FEE_EVIDENCE_INVALID", "Unresolved fees cannot claim source completeness.")
        return self
