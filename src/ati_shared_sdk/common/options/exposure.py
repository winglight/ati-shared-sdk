"""Shared account admission envelopes independent of strategy and option SPEC."""

from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator, model_serializer

from .account_evidence import EvidenceModel, Hash, Identifier
from .canonical import decimal_string, decimal_value, utc_datetime
from .errors import require
from .models import ExecutionTarget


class ExposureDelta(EvidenceModel):
    instrument_id: Identifier
    asset_class: Literal["US_EQUITY", "US_OPTION", "FUTURE", "CRYPTO_SPOT", "CRYPTO_PERPETUAL"]
    signed_quantity: str

    @field_validator("signed_quantity")
    @classmethod
    def nonzero_quantity(cls, value):
        require(decimal_value(value) != 0, "EXPOSURE_ESTIMATE_INVALID", "A contract delta cannot be zero.")
        return decimal_string(decimal_value(value))


class AccountExposureClaim(EvidenceModel):
    execution_target: ExecutionTarget
    owner_domain: Literal["LEGACY", "OPTIONS", "MANUAL"]
    owner_id: Identifier
    command_id: Identifier
    opening_or_reducing: Literal["OPENING", "REDUCING"]
    required_cash: str
    required_buying_power: str
    incremental_max_loss_cash: str
    contract_deltas: list[ExposureDelta] = Field(min_length=1, max_length=16)
    estimation_source: Identifier
    estimation_as_of: str
    broker_snapshot_id: Identifier
    expires_at: str
    reduction_ref: Hash | None = None
    cash_collateral: str | None = None

    @model_serializer(mode="wrap")
    def original_wire(self, handler):
        wire = handler(self)
        if self.reduction_ref is None:
            wire.pop("reduction_ref", None)
        if self.cash_collateral is None:
            wire.pop('cash_collateral', None)
        return wire

    @field_validator("required_cash", "required_buying_power", "incremental_max_loss_cash")
    @classmethod
    def nonnegative_cash(cls, value):
        require(decimal_value(value) >= 0, "EXPOSURE_ESTIMATE_INVALID", "Exposure amounts cannot be negative.")
        return decimal_string(decimal_value(value))

    @model_validator(mode="after")
    def validate_claim(self):
        if self.cash_collateral is not None:
            require(self.owner_domain == 'OPTIONS' and self.opening_or_reducing == 'OPENING'
                    and 0 < decimal_value(self.cash_collateral) <= decimal_value(self.required_cash)
                    and len(self.contract_deltas) == 1 and self.contract_deltas[0].asset_class == 'US_OPTION'
                    and decimal_value(self.contract_deltas[0].signed_quantity) < 0,
                    'CASH_COLLATERAL_REQUIRED', 'Retained cash collateral must cover a short-put opening claim.')
        require(utc_datetime(self.estimation_as_of) < utc_datetime(self.expires_at),
                "EXPOSURE_ESTIMATE_EXPIRED", "An estimate requires bounded validity.")
        require(len({item.instrument_id for item in self.contract_deltas}) == len(self.contract_deltas),
                "EXPOSURE_ESTIMATE_INVALID", "Aggregate each exact instrument once.")
        if self.opening_or_reducing == "OPENING":
            require(self.reduction_ref is None, "EXPOSURE_ESTIMATE_INVALID", "Opening cannot claim closing ownership.")
            require(any(decimal_value(value) > 0 for value in (self.required_cash, self.required_buying_power, self.incremental_max_loss_cash)),
                    "EXPOSURE_ESTIMATE_UNAVAILABLE", "Opening exposure cannot use an all-zero estimate.")
        return self


class ExposureReserve(EvidenceModel):
    claim: AccountExposureClaim
    account_checkpoint: Hash
    order_payload_hash: Hash


class ExposureAdjust(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    expected_version: Annotated[int, Field(ge=1, le=2**53 - 1)]
    previous_claim_hash: Hash
    replacement: ExposureReserve

    @model_validator(mode="after")
    def scope(self):
        require(self.context == self.replacement.claim.execution_target
                and self.replacement.claim.owner_domain in {"LEGACY", "MANUAL"}
                and self.replacement.claim.opening_or_reducing == "OPENING",
                "EXPOSURE_ADJUSTMENT_INVALID", "Unsent adjustment requires the same cash opening context.")
        return self


class ExposureCommit(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    order_id: Identifier
    order_payload_hash: Hash
    expected_version: Annotated[int, Field(ge=1, le=2**53 - 1)]


class ExposureRelease(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    expected_version: Annotated[int, Field(ge=1, le=2**53 - 1)]
    reason: Identifier
    orders_evidence_ref: Identifier | None


class ExposureReflect(EvidenceModel):
    context: ExecutionTarget
    command_id: Identifier
    expected_version: Annotated[int, Field(ge=1, le=2**53 - 1)]
    orders_evidence_ref: Hash
