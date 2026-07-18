from enum import Enum

__all__ = ["OrderSide"]


class OrderSide(str, Enum):
    """Supported order directions."""

    BUY = "BUY"
    SELL = "SELL"
