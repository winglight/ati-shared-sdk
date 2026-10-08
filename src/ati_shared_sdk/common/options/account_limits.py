"""User limits on shared account admission, bounded by Risk's server policy."""
from pydantic import Field, field_validator

from .account_evidence import EvidenceModel, Identifier
from .canonical import decimal_string, decimal_value
from .errors import require
from .models import ExecutionTarget


class AccountLimitsUpdate(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    actor: Identifier
    expected_version: int = Field(ge=0, le=2**53-2)
    max_open_risk_cash: str
    bp_limit_cash: str

    @field_validator('max_open_risk_cash', 'bp_limit_cash')
    @classmethod
    def amounts(cls, value):
        number = decimal_value(value)
        require(0 <= number < 10**53 and number.as_tuple().exponent >= -12,
            'ACCOUNT_LIMIT_INVALID', 'Limits must be nonnegative amounts with at most twelve decimal places.')
        return decimal_string(number)


class AccountLimitsView(EvidenceModel):
    context: ExecutionTarget
    resource_version: int = Field(ge=0)
    configured: bool
    max_open_risk_cash: str
    bp_limit_cash: str
    server_max_open_risk_cash: str
    server_bp_limit_cash: str
    open_risk_cash: str
    claimed_risk_cash: str
    claimed_bp_cash: str
    updated_by: Identifier | None
    updated_at: str | None
    as_of: str
