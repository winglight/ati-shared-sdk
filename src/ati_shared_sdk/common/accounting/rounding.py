from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP


class MoneyRoundingPolicy:
    def __init__(self, places: int = 2) -> None:
        self._quant = Decimal(10) ** -places

    def round(self, value: float | Decimal | None) -> float | None:
        if value is None:
            return None
        d = Decimal(str(value))
        return float(d.quantize(self._quant, rounding=ROUND_HALF_UP))
