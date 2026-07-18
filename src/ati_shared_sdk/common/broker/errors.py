"""Core Broker SDK errors plus the isolated legacy IB compatibility error."""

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
    "dom_not_supported",
    "options_trading_not_supported",
]
