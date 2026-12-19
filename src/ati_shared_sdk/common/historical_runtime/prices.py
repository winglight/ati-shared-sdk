"""Executable prices at the historical broker boundary, not EE rule semantics.

EE levels remain continuous theoretical values. Standing take-profits are limit
orders (sell ceiling / buy floor); stops trigger in the adverse direction (sell
floor / buy ceiling). Check the executable level before granting a bar fill.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math

from ati_shared_sdk.common.pricing_defaults import (
    resolve_index_future_point_value,
    resolve_min_price_increment,
)


HISTORICAL_EXECUTION_PRICE_VERSION = "historical-execution-prices.v2"


def execution_price_increment(symbol: str) -> float:
    from .instrument_context import frozen_instrument_value
    frozen = frozen_instrument_value(symbol, "tickSize")
    if frozen is not None:
        return float(frozen)
    return _default_execution_price_increment(symbol)


def _default_execution_price_increment(symbol: str) -> float:
    # Never disguise an explicitly identified, unsupported future as a penny
    # stock. Unqualified equity symbols retain the SDK's existing cent default.
    future = str(symbol).upper().startswith("FUT:") or resolve_index_future_point_value(symbol) is not None
    increment = resolve_min_price_increment(symbol, sec_type="FUT" if future else None)
    if increment is None or not math.isfinite(increment) or increment <= 0:
        raise ValueError(f"Missing minimum price increment for {symbol}")
    return increment


def _on_grid(price: float | Decimal, increment: float, *, up: bool) -> float:
    value, tick = Decimal(str(price)), Decimal(str(increment))
    if not value.is_finite() or not tick.is_finite() or tick <= 0:
        raise ValueError("Historical execution prices and increments must be finite and valid")
    units = value / tick
    # Suppress binary arithmetic noise only, never a meaningful fraction of a tick.
    nearest = units.to_integral_value()
    if abs(units - nearest) <= Decimal("1e-9"):
        units = nearest
    return float(units.to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * tick)


def protective_order_level(price: float, increment: float, *, stop: bool, buy: bool) -> float:
    """Round a protective stop adversely and a limit toward its required price."""
    return _on_grid(price, increment, up=buy if stop else not buy)


@dataclass(frozen=True)
class ProtectiveBarFill:
    reason: str
    theoretical_price: float
    order_price: float
    price: float
    price_increment: float

    @property
    def limit_price(self) -> float | None:
        return self.order_price if self.reason == "take_profit" else None


def protective_bar_fill(
    *, symbol: str, side: str, stop_loss: float | None, take_profit: float | None,
    open_price: float, high: float, low: float,
) -> ProtectiveBarFill | None:
    """Resolve standing protection, stop first when bar ordering is unknown.

    Gap opens retain their existing price improvement/adverse-gap convention.
    Prices are restricted to executable ticks inside the observed bar. The
    slippage cost unit is deliberately separate from the instrument increment.
    """
    if side not in {"LONG", "SHORT"}:
        raise ValueError("Historical position side must be LONG or SHORT")
    increment = execution_price_increment(symbol)
    if not all(math.isfinite(value) for value in (open_price, high, low)):
        raise ValueError("Historical protection requires finite bar prices")
    low, high = sorted((low, high))
    grid_low, grid_high = _on_grid(low, increment, up=True), _on_grid(high, increment, up=False)
    if grid_low > grid_high:
        return None
    buy = side == "SHORT"
    for reason, theoretical in (("stop_loss", stop_loss), ("take_profit", take_profit)):
        if theoretical is None:
            continue
        stop = reason == "stop_loss"
        order_price = protective_order_level(theoretical, increment, stop=stop, buy=buy)
        touched = high >= order_price if buy == stop else low <= order_price
        if not touched:
            continue
        raw = (max(order_price, open_price) if buy == stop else min(order_price, open_price))
        price = max(grid_low, min(grid_high, _on_grid(raw, increment, up=buy)))
        return ProtectiveBarFill(reason, float(theoretical), order_price, price, increment)
    return None


def adverse_slippage_price(
    price: float, *, order_side: str, ticks: float, tick_size: float,
    price_increment: float | None = None, limit_price: float | None = None,
) -> float:
    """Apply adverse costs without turning a limit order into a market order.

    Fractional-tick synthetic slippage rounds adversely to an executable tick.
    Zero-cost observed market quotes remain unchanged; protective fills have
    already been aligned. Limit fills may lose gap improvement, not their limit.
    """
    if order_side not in {"BUY", "SELL"}:
        raise ValueError("Historical order side must be BUY or SELL")
    amount = Decimal(str(ticks)) * Decimal(str(tick_size))
    if not amount.is_finite() or amount < 0:
        raise ValueError("Historical slippage must be finite and non-negative")
    buy = order_side == "BUY"
    value = Decimal(str(price)) + (amount if buy else -amount)
    result = _on_grid(value, price_increment, up=buy) if amount and price_increment else float(value)
    if limit_price is not None:
        result = min(result, limit_price) if buy else max(result, limit_price)
    return result

