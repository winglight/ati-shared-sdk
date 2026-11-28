"""A bounded, validated OHLCV batch shared by the Redis reader and Rust pipe."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass(frozen=True, slots=True)
class HistoricalBarColumns:
    rows: Any
    first: datetime
    last: datetime

    def __len__(self) -> int:
        return self.rows.num_rows
