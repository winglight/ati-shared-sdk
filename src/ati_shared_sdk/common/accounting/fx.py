from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping


@dataclass(slots=True)
class FxRate:
    pair: str
    rate: Decimal
    as_of: str | None = None


class FxConverter:
    def __init__(self, rates: Mapping[str, Decimal] | None = None) -> None:
        self._rates: dict[str, Decimal] = dict(rates or {})

    def set_rate(self, pair: str, rate: Decimal) -> None:
        self._rates[pair] = rate

    def convert(self, amount: Decimal, from_ccy: str, to_ccy: str) -> Decimal:
        if from_ccy == to_ccy:
            return amount
        key = f"{from_ccy}/{to_ccy}"
        rate = self._rates.get(key)
        if rate is None:
            return amount
        return amount * rate
