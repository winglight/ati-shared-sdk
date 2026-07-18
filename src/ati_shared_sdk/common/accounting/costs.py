from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, getcontext
from typing import Iterable, Mapping


getcontext().prec = 28


class CostType:
    COMMISSION = "commission"
    FEE = "fee"
    TAX = "tax"


@dataclass(slots=True)
class TradeCost:
    type: str
    amount: Decimal
    currency: str | None = None
    source: str | None = None
    execution_id: str | None = None


class CostAllocator:
    def allocate_by_notional(
        self,
        costs: Iterable[TradeCost],
        lots: Iterable[Mapping[str, Decimal]],
        *,
        lot_notional_key: str = "notional",
    ) -> list[list[TradeCost]]:
        lots_list = list(lots)
        if not lots_list:
            return [[] for _ in costs]
        total_notional = sum((Decimal(lot.get(lot_notional_key, Decimal(0))) for lot in lots_list), Decimal(0))
        if total_notional <= 0:
            return [[TradeCost(c.type, c.amount, c.currency, c.source, c.execution_id) for _ in lots_list] for c in costs]
        allocations: list[list[TradeCost]] = []
        for cost in costs:
            per_lot: list[TradeCost] = []
            for lot in lots_list:
                weight = Decimal(lot.get(lot_notional_key, Decimal(0))) / total_notional
                per_lot.append(
                    TradeCost(cost.type, (cost.amount * weight), cost.currency, cost.source, cost.execution_id)
                )
            allocations.append(per_lot)
        return allocations


class CostAggregator:
    def total(self, costs: Iterable[TradeCost]) -> Decimal:
        total = Decimal(0)
        for c in costs:
            total += c.amount
        return total

    def breakdown_by_type(self, costs: Iterable[TradeCost]) -> dict[str, Decimal]:
        out: dict[str, Decimal] = {}
        for c in costs:
            out[c.type] = out.get(c.type, Decimal(0)) + c.amount
        return out
