"""Explicit user-authorized Orders takeover; separate from normal Risk permits."""

from typing import Literal

from pydantic import Field, field_validator, model_validator

from .account_evidence import EvidenceModel, Identifier
from .canonical import utc_datetime
from .errors import require
from .models import ExecutionTarget
from .orders_control import Epoch, WriterLease
from .protection import ProtectionDetails


class EmergencyUserAuthorization(EvidenceModel):
    subject_id: Identifier
    confirmation_id: Identifier
    confirmed_at: str

    @field_validator("confirmed_at")
    @classmethod
    def timestamp(cls, value):
        utc_datetime(value)
        return value


class OptionEmergencyRequest(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    expected_version: Epoch  # Current Orders writer-lease resource version.
    user_authorization: EmergencyUserAuthorization
    audited_reason: str = Field(min_length=1, max_length=1000)

    @field_validator("audited_reason")
    @classmethod
    def reason(cls, value):
        require(value == value.strip() and bool(value), "EMERGENCY_REASON_REQUIRED", "An explicit audit reason is required.")
        return value


class OptionEmergencyState(EvidenceModel):
    issuer: Literal["EMERGENCY"] = "EMERGENCY"
    request: OptionEmergencyRequest
    phase: Literal["ACTIVE", "CLOSED"]
    lease: WriterLease
    details: ProtectionDetails
    blocking_reason: str | None = None
    resource_version: Epoch

    @model_validator(mode="after")
    def scope(self):
        state = self.details.session
        require(self.request.context == self.lease.execution_target == state.execution_target
                and (state.protection_session_id, state.guardian_owner, state.guardian_epoch) ==
                (self.lease.protection_session_id, self.lease.guardian_instance_id, self.lease.guardian_epoch),
                "EMERGENCY_SCOPE_CONFLICT", "Emergency state must retain its exact writer and frozen scope.")
        require(self.phase != "CLOSED" or self.details.terminal_receipt is not None,
                "EMERGENCY_TERMINAL_REQUIRED", "Emergency completion requires independent flat proof.")
        return self
