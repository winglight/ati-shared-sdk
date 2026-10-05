"""Private Orders writer-lease envelopes, separate from frozen business objects.

A mutation response is a durable receipt. Replaying a command returns its
original expiry; it never renews a lease. Dispatch must verify the current
writer fence in the Orders transaction and recheck the Runner context.
"""

from typing import Annotated

from pydantic import Field, field_validator

from .account_evidence import EvidenceModel, Identifier
from .canonical import utc_datetime
from .models import ExecutionTarget

Epoch = Annotated[int, Field(ge=1, le=2**53 - 1)]


class WriterLeaseClaim(EvidenceModel):
    context: ExecutionTarget
    guardian_instance_id: Identifier
    command_id: Identifier
    expected_epoch: Annotated[int, Field(ge=0, le=2**53 - 1)] | None = None


class WriterLeaseRenew(EvidenceModel):
    context: ExecutionTarget
    guardian_instance_id: Identifier
    command_id: Identifier
    guardian_epoch: Epoch


class WriterLease(EvidenceModel):
    execution_target: ExecutionTarget
    protection_session_id: Identifier
    guardian_instance_id: Identifier
    guardian_epoch: Epoch
    expires_at: str
    resource_version: Epoch

    @field_validator("expires_at")
    @classmethod
    def utc_expiry(cls, value):
        utc_datetime(value)
        return value
