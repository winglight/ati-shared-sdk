"""A user's price instruction, separate from authority to send a successor."""

from pydantic import Field, field_validator

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import decimal_string, decimal_value
from .models import ExecutionTarget


class OptionReplaceRequest(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    expected_version: int = Field(ge=1, le=2**53 - 1)
    new_signed_limit: str
    quote_snapshot_hash: Hash

    @field_validator("new_signed_limit")
    @classmethod
    def exact_limit(cls, value):
        return decimal_string(decimal_value(value))
