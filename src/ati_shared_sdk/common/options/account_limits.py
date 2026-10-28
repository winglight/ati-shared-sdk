"""Account-owned user settings, independent of runtime admission evidence."""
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
    """Saved settings and optional, same-connection budget diagnostics.

    Null amounts with configured=False mean first setup, not zero or defaults.
    Deprecated server_* values are not editing ceilings. budget_available is
    diagnostic only: neither missing nor stale admission blocks a settings save.
    The default supports reading immutable receipts written before this field.
    """
    context: ExecutionTarget
    resource_version: int = Field(ge=0)
    configured: bool
    budget_available: bool = False
    max_open_risk_cash: str | None = None
    bp_limit_cash: str | None = None
    server_max_open_risk_cash: str | None = None
    server_bp_limit_cash: str | None = None
    open_risk_cash: str | None = None
    claimed_risk_cash: str | None = None
    claimed_bp_cash: str | None = None
    updated_by: Identifier | None
    updated_at: str | None
    as_of: str

