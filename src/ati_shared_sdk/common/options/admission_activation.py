"""Runner evidence for account-wide enforcement of admitted order entry."""

from typing import Literal

from pydantic import Field, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import utc_datetime
from .errors import require
from .models import ExecutionTarget


class RunnerAdmissionFence(EvidenceModel):
    context: ExecutionTarget
    enforcement_version: Literal[1]
    generation_guard: Literal[True]
    required: bool
    checked_at: str
    valid_until: str

    @model_validator(mode="after")
    def bounded(self):
        duration = (utc_datetime(self.valid_until) - utc_datetime(self.checked_at)).total_seconds()
        require(0 < duration <= 5, "ADMISSION_EVIDENCE_INVALID", "Writer enforcement evidence must be fresh and bounded.")
        return self


class OrdersAdmissionEvidence(EvidenceModel):
    context: ExecutionTarget
    all_order_writers_admission_version: Literal[1]
    generation_guard: Literal[True]
    # An options-only account has no enabled cash instrument policies. Empty
    # coverage does not authorize cash orders; their own planner still rejects
    # instruments without an explicit policy.
    cash_policy_hashes: list[Hash] = Field(max_length=1000)
    checked_at: str
    valid_until: str

    @model_validator(mode="after")
    def bounded(self):
        require(0 < (utc_datetime(self.valid_until) - utc_datetime(self.checked_at)).total_seconds() <= 5,
                "ADMISSION_EVIDENCE_INVALID", "Orders readiness must be fresh and bounded.")
        return self


class AccountAdmissionActivate(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier


class AccountAdmissionReceipt(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    request_hash: Hash
    policy_id: Identifier
    policy_revision: int = Field(ge=1)
    evidence_hash: Hash
    account_checkpoint: Hash
    budget_revision: int = Field(ge=1)
    options_enabled: Literal[True]
    all_order_writers_admission_version: Literal[1]
    activated_at: str
