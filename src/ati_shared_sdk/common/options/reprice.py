"""A user's price instruction, separate from authority to send a successor."""

from typing import Literal

from pydantic import Field, field_validator

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import decimal_string, decimal_value
from .models import ExecutionTarget


class OptionCloseReprice(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    expected_version: int = Field(ge=1, le=2**53 - 1)
    new_signed_limit: str

    @field_validator("new_signed_limit")
    @classmethod
    def exact_limit(cls, value):
        return decimal_string(decimal_value(value))


class OptionReplaceRequest(OptionCloseReprice):
    quote_snapshot_hash: Hash


class ConfirmedOpenRepriceResult(EvidenceModel):
    command_id: Identifier
    previous_group_id: Identifier
    status: Literal["WAITING", "ACCEPTED", "SUPERSEDED"]
    successor_group_id: Identifier | None = None
    reason: str | None = None


class OptionEntryReplacementTerms(EvidenceModel):
    previous_group_id: Identifier
    reconciliation_hash: Hash
    remaining_groups: int = Field(ge=1, le=2**53 - 1)
    signed_limit: str
    conservative_price: str
    opening_attempts: int = Field(ge=1)
    prior_fee_bound_cash: str | None = "0"

    @field_validator("signed_limit", "conservative_price", "prior_fee_bound_cash")
    @classmethod
    def price(cls, value):
        if value is None:
            return None
        return decimal_string(decimal_value(value))


def opening_remaining(spec, orders):
    from .errors import require
    require(all(item.order_group.action == "OPEN" for item in orders.groups),
            "ENTRY_REPLACEMENT_BLOCKED", "An exiting round cannot reopen.")
    filled = {leg.leg_id: 0 for leg in spec.legs}
    for fill in orders.opening_fills:
        if not fill.is_bust:
            filled[fill.leg_id] += fill.contracts
    completed = {filled[leg.leg_id] // abs(leg.ratio) for leg in spec.legs}
    require(len(completed) == 1 and all(filled[leg.leg_id] % abs(leg.ratio) == 0 for leg in spec.legs),
            "RESIDUAL_EXPOSURE", "Partial legs must exit before another opening.")
    remaining = spec.groups - completed.pop()
    require(0 < remaining <= spec.groups, "ENTRY_ALREADY_FILLED", "No confirmed opening quantity remains.")
    return remaining
