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


class CashFlatQuery(EvidenceModel):
    context: ExecutionTarget
    entry_order_id: int = Field(ge=1)


class CashCloseSettlement(EvidenceModel):
    allocation: CashReductionAllocation
    closing: StockReflectionEvidence

    @model_validator(mode="after")
    def exact_close(self):
        native = self.closing.native_evidence.state
        require(self.closing.native_evidence.command.original.context == self.allocation.context
                and self.closing.query.order_id == self.allocation.order_id
                and self.closing.order_payload_hash == self.allocation.order_payload_hash
                and native.query.side == "SELL" and native.query.instrument_id == self.allocation.instrument_id
                and native.query.symbol == self.allocation.symbol
                and decimal_value(native.query.quantity) == self.allocation.quantity,
                "CASH_OWNERSHIP_INVALID", "Terminal close must retain its exact allocation and native order.")
        return self

    def consumed(self):
        remaining = decimal_value(self.closing.native_evidence.state.filled_quantity)
        result = []
        with localcontext() as context:
            context.prec = 160
            for lot in self.allocation.lots:
                quantity = min(remaining, decimal_value(lot.quantity))
                result.append((lot, quantity))
                remaining -= quantity
        require(remaining == 0, "CASH_OWNERSHIP_INVALID", "Close cannot consume more than its allocation.")
        return result


class CashFlatEvidence(EvidenceModel):
    query: CashFlatQuery
    entry: StockReflectionEvidence
    settlements: list[CashCloseSettlement] = Field(min_length=1, max_length=10000)
    checked_at: str

    @property
    def evidence_ref(self):
        return digest(self.model_dump(mode="json", exclude={"checked_at"}))

    @model_validator(mode="after")
    def closed_owned_position(self):
        require(self.entry.query.order_id == self.query.entry_order_id and
                account_key(self.entry.query.context) == account_key(self.query.context)
                and self.entry.native_evidence.state.query.side == "BUY"
                and len({item.closing.query.order_id for item in self.settlements}) == len(self.settlements),
                "CASH_OWNERSHIP_INVALID", "Flat proof needs one original entry and unique terminal closes.")
        totals = {item.fill_id: Decimal(0) for item in self.entry.fills}
        with localcontext() as context:
            context.prec = 160
            for settlement in self.settlements:
                require(account_key(settlement.allocation.context) == account_key(self.query.context),
                        "CASH_OWNERSHIP_INVALID", "Flat proof changed its financial account.")
                contributes = False
                for lot, quantity in settlement.consumed():
                    if lot.entry_order_id != self.query.entry_order_id:
                        continue
                    require(lot.fill_id in totals and lot.entry_reflection_ref == self.entry.query.evidence_ref
                            and settlement.allocation.instrument_id == self.entry.native_evidence.state.query.instrument_id,
                            "CASH_OWNERSHIP_INVALID", "Close does not consume the original entry execution.")
                    totals[lot.fill_id] += quantity
                    contributes = contributes or quantity > 0
                require(contributes, "CASH_OWNERSHIP_INVALID", "Unrelated closes cannot enter a flat proof.")
        require(all(totals[item.fill_id] == decimal_value(item.quantity) for item in self.entry.fills),
                "CASH_POSITION_NOT_FLAT", "Every original owned share must have a terminal closing execution.")
        utc_datetime(self.checked_at)
        return self
