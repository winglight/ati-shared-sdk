"""Orders-owned cash execution allocations, independently read by Risk."""

from decimal import Decimal, localcontext
from pydantic import Field, model_validator

from .account_evidence import EvidenceModel, Hash, Identifier, account_key
from .canonical import decimal_value, digest, utc_datetime
from .errors import require
from .models import ExecutionTarget
from .stock_control import StockReflectionEvidence


class CashCloseLot(EvidenceModel):
    entry_order_id: int = Field(ge=1)
    fill_id: int = Field(ge=1)
    quantity: str
    entry_reflection_ref: Hash

    @model_validator(mode="after")
    def whole_quantity(self):
        value = decimal_value(self.quantity)
        require(value > 0 and value == value.to_integral_value(), "CASH_OWNERSHIP_INVALID", "Closing allocation requires whole shares.")
        return self


class CashReductionQuery(EvidenceModel):
    context: ExecutionTarget
    reduction_ref: Hash


class CashReductionAllocation(EvidenceModel):
    context: ExecutionTarget
    order_id: int = Field(ge=1)
    order_payload_hash: Hash
    instrument_id: Identifier
    symbol: Identifier
    owner_domain: str
    owner_id: Identifier
    lots: list[CashCloseLot] = Field(min_length=1, max_length=10000)

    @property
    def reduction_ref(self):
        return digest(self.model_dump(mode="json"))

    @property
    def quantity(self):
        with localcontext() as context:
            context.prec = 160
            return sum((decimal_value(item.quantity) for item in self.lots), Decimal(0))

    @model_validator(mode="after")
    def unique_lots(self):
        require(len({item.fill_id for item in self.lots}) == len(self.lots) and self.owner_domain in {"LEGACY", "MANUAL"},
                "CASH_OWNERSHIP_INVALID", "Closing allocation must retain unique owned executions.")
        return self


class CashReductionEvidence(EvidenceModel):
    query: CashReductionQuery
    allocation: CashReductionAllocation
    entries: list[StockReflectionEvidence] = Field(min_length=1, max_length=10000)
    checked_at: str

    @model_validator(mode="after")
    def original_entries(self):
        require(self.query.context == self.allocation.context and self.query.reduction_ref == self.allocation.reduction_ref,
                "CASH_OWNERSHIP_INVALID", "Closing proof changed its account or allocation.")
        entries = {entry.query.order_id: entry for entry in self.entries}
        require(len(entries) == len(self.entries) and set(entries) == {lot.entry_order_id for lot in self.allocation.lots},
                "CASH_OWNERSHIP_INVALID", "Closing proof needs every original entry exactly once.")
        for lot in self.allocation.lots:
            entry = entries[lot.entry_order_id]
            native = entry.native_evidence.state
            fill = next((item for item in entry.fills if item.fill_id == lot.fill_id), None)
            require(account_key(entry.query.context) == account_key(self.query.context)
                    and entry.query.evidence_ref == lot.entry_reflection_ref
                    and native.query.side == "BUY" and native.query.instrument_id == self.allocation.instrument_id
                    and native.query.symbol == self.allocation.symbol and fill is not None
                    and decimal_value(lot.quantity) <= decimal_value(fill.quantity),
                    "CASH_OWNERSHIP_INVALID", "Reduction must consume the exact original entry execution.")
        utc_datetime(self.checked_at)
        return self
