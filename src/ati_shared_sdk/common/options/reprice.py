"""A user's price instruction, separate from authority to send a successor."""

from typing import Literal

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


class ConfirmedOpenRepriceResult(EvidenceModel):
    command_id: Identifier
    previous_group_id: Identifier
    status: Literal["WAITING", "ACCEPTED", "SUPERSEDED"]
    successor_group_id: Identifier | None = None
    reason: str | None = None


class OptionEntryReplacementRequest(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    protection_session_id: Identifier
    previous_group_id: Identifier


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


def opening_terms(spec, receipt, *, prior_fee_bound_cash="0"):
    from .errors import require
    from decimal import localcontext
    previous = receipt.previous_group
    require(receipt.request.purpose == "OPEN_REPLACE" and receipt.reprice_request is not None
            and previous.action == "OPEN" and all(item.order_group.intent_id == previous.intent_id for item in receipt.orders.groups),
            "ENTRY_REPLACEMENT_BLOCKED", "Opening replacement needs its retained instruction and original intent.")
    remaining = opening_remaining(spec, receipt.orders)
    require(remaining == receipt.remaining_groups, "REPLACEMENT_QUANTITY_CHANGED", "Original and cumulative remaining quantities disagree.")
    attempts = sum(item.dispatch_attempted for item in receipt.orders.groups) + 1
    price = decimal_value(receipt.reprice_request.new_signed_limit)
    with localcontext() as context:
        context.prec = 160
        require(price <= decimal_value(spec.order_policy.entry_signed_limit) + decimal_value(spec.order_policy.max_adverse_slippage)
                and attempts <= spec.order_policy.max_attempts, "ENTRY_REPLACEMENT_BLOCKED", "Repricing exceeds the original price or attempt policy.")
    return OptionEntryReplacementTerms(previous_group_id=previous.order_group_id, reconciliation_hash=receipt.receipt_hash,
        remaining_groups=remaining, signed_limit=decimal_string(price), opening_attempts=attempts, prior_fee_bound_cash=prior_fee_bound_cash,
        conservative_price=decimal_string(max(price, decimal_value(spec.order_policy.entry_signed_limit),
            *(decimal_value(item.order_group.signed_limit) for item in receipt.orders.groups))))
