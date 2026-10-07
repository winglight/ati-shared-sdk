"""Orders-owned recovery notices for financial changes after terminal closure."""

from typing import Literal
from pydantic import Field
from .account_evidence import EvidenceModel, Hash, Identifier
from .models import ExecutionTarget


class OptionRecovery(EvidenceModel):
    context: ExecutionTarget
    recovery_id: Hash
    protection_session_id: Identifier
    basket_id: Identifier
    round_id: Identifier
    plan_hash: Hash
    terminal_receipt_hash: Hash
    financial_sequence: int = Field(ge=1)
    phase: Literal["PENDING", "ACTIVE", "CLOSED"]
    close_intent_id: Identifier | None = None


class OptionRecoveryPage(EvidenceModel):
    context: ExecutionTarget
    items: list[OptionRecovery] = Field(max_length=100)


class OptionRecoveryActivate(EvidenceModel):
    context: ExecutionTarget
    recovery_id: Hash
    guardian_instance_id: Identifier
    guardian_epoch: int = Field(ge=1)
    close_intent_id: Identifier


class OptionRecoveryQuery(EvidenceModel):
    context: ExecutionTarget
