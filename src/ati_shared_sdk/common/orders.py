from enum import Enum

__all__ = ["OrderSide", "OrderType", "OrderStatus", "OrderSource", "PositionEffect", "TradeLogType"]


class OrderSide(str, Enum):
    """Supported order directions."""

    BUY = "BUY"
    SELL = "SELL"


class OrderType(str, Enum):
    """Order execution styles aligned with IB semantics."""

    MARKET = "MKT"
    LIMIT = "LMT"
    STOP = "STP"
    STOP_LIMIT = "STP LMT"
    TRAIL = "TRAIL"

class OrderStatus(str, Enum):
    """Normalized broker order states tracked for persistence."""

    PENDING_SUBMIT = "PendingSubmit"
    SUBMITTED = "Submitted"
    PRESUBMITTED = "PreSubmitted"
    FILLED = "Filled"
    CANCELLED = "Cancelled"
    API_CANCELLED = "ApiCancelled"
    INACTIVE = "Inactive"
    REJECTED = "Rejected"
    UNKNOWN = "Unknown"

class OrderSource(str, Enum):
    """High-level origin of an order used for analytics."""

    MANUAL = "manual"
    AGENT = "agent"
    COPILOT = "copilot"
    STRATEGY = "strategy"
    RISK = "risk"
    SYSTEM = "system"
    OPTIONS = "options"

class PositionEffect(str, Enum):
    """Machine-readable effect an order has on the current position."""

    OPEN = "OPEN"
    CLOSE = "CLOSE"
    REDUCE = "REDUCE"
    REVERSE = "REVERSE"
    UNKNOWN = "UNKNOWN"

class TradeLogType(str, Enum):
    """Supported trade log record types."""

    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    YEARLY = "yearly"
