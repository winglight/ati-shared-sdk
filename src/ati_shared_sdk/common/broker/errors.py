"""Core Broker SDK errors plus the isolated legacy IB compatibility error."""

from typing import Any, Mapping

from algo_trader_broker_sdk.errors import (
    BrokerCapabilityError,
    BrokerConnectionError,
    BrokerContractError,
    BrokerError,
    BrokerOrderError,
)


class IBError(RuntimeError):
    """Vendor error retained only for legacy IB contract-builder callers."""


def dom_not_supported() -> BrokerCapabilityError:
    return BrokerCapabilityError(
        "DOM strategies are deprecated and incompatible with broker runner v1",
        code="dom_not_supported",
    )


def options_trading_not_supported() -> BrokerCapabilityError:
    return BrokerCapabilityError(
        "Options trading is not supported by broker runner v1",
        code="options_trading_not_supported",
    )


__all__ = [
    "BrokerCapabilityError",
    "BrokerConnectionError",
    "BrokerContractError",
    "BrokerError",
    "BrokerOrderError",
    "IBError",
    "IBConnectionError",
    "IBOrderError",
    "IBMarketDataError",
    "IBScreenerError",
    "dom_not_supported",
    "options_trading_not_supported",
]


class IBConnectionError(IBError):
    """Raised when the client cannot connect to the IB gateway."""


class IBOrderError(IBError):
    """Raised for order submission failures."""

    def __init__(self, message: str, *, code: str = "broker_order_error") -> None:
        super().__init__(message)
        self.code = code


class IBMarketDataError(BrokerError):
    """Raised when market data subscriptions cannot be established."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "broker_market_data_error",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, details=details)


class IBScreenerError(IBMarketDataError):
    """Stable adapter-neutral projection of a native IB Screener failure."""
