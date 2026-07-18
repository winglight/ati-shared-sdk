from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(slots=True)
class Position:
    quantity: Decimal
    avg_price: Decimal
    multiplier: Decimal = Decimal(1)


class UnrealizedPnlCalculator:
    def compute(self, position: Position, mark_price: Decimal) -> Decimal:
        return (mark_price - position.avg_price) * position.quantity * position.multiplier


class RealizedPnlCalculator:
    def close(self, open_avg_price: Decimal, close_price: Decimal, quantity: Decimal, multiplier: Decimal = Decimal(1)) -> Decimal:
        return (close_price - open_avg_price) * quantity * multiplier
