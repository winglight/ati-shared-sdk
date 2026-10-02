"""Wire contracts for strategy fill and activity queries owned by Orders."""
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Mapping, Literal
from pydantic import BaseModel, Field, ConfigDict

@dataclass(slots=True)
class FillEvent:
    """A trade fill emitted by a running strategy."""

    strategy_id: int | str
    timestamp: datetime
    quantity: float
    price: float
    side: str
    pnl: float
    order_id: str | None = None
    metadata: Mapping[str, Any] | None = None
    strategy_name: str | None = None

    def as_dict(self) -> Dict[str, Any]:
        payload = {
            "strategy_id": self.strategy_id,
            "timestamp": self.timestamp.isoformat(),
            "quantity": self.quantity,
            "price": self.price,
            "side": self.side,
            "pnl": self.pnl,
        }
        if self.order_id is not None:
            payload["order_id"] = self.order_id
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        if self.strategy_name:
            payload["strategy_name"] = self.strategy_name
        return payload

@dataclass(slots=True)
class FillQueryResult:
    """Collection of fills retrieved for a strategy/period combination."""

    fills: list[FillEvent]
    last_fill_at: datetime | None

@dataclass(slots=True)
class OrderPageResult:
    """Paginated order payload derived from the orders table."""

    items: list[dict[str, Any]]
    total: int
    page: int
    page_size: int
    last_fill_at: datetime | None

class StrategyPerformanceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["fills", "orders_page", "latest_fill", "latest_activity"]
    strategy_id: int | str
    start: datetime | None = None
    end: datetime | None = None
    page: int = Field(1, ge=1)
    page_size: int = Field(50, ge=1, le=500)
    filled_only: bool = True
