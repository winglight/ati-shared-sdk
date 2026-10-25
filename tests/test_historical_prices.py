"""Original Cloud protective-price edge cases, now exercised on the shared owner."""

from decimal import Decimal
import ast
import inspect
import pytest
from ati_shared_sdk.common.historical_runtime.prices import (
    adverse_slippage_price,
    protective_bar_fill,
)


@pytest.mark.parametrize(
    "side,stop,target,ohlc,expected",
    [
        ("LONG", None, 100.12, (100, 100.12, 99.5), None),
        ("LONG", None, 100.12, (100, 100.25, 99.5), ("take_profit", 100.25)),
        ("SHORT", None, 99.88, (100, 100.5, 99.88), None),
        ("SHORT", None, 99.88, (100, 100.5, 99.75), ("take_profit", 99.75)),
        ("LONG", 99.88, None, (100, 100.5, 99.8), None),
        ("LONG", 99.88, None, (100, 100.5, 99.75), ("stop_loss", 99.75)),
        ("SHORT", 100.12, None, (100, 100.2, 99.5), None),
        ("SHORT", 100.12, None, (100, 100.25, 99.5), ("stop_loss", 100.25)),
        ("LONG", 99.88, None, (99, 100, 98), ("stop_loss", 99)),
        ("SHORT", 100.12, None, (101, 102, 100), ("stop_loss", 101)),
        ("LONG", None, 100.12, (101, 102, 100), ("take_profit", 101)),
        ("SHORT", None, 99.88, (99, 100, 98), ("take_profit", 99)),
        ("LONG", 99.88, 100.12, (100, 101, 99), ("stop_loss", 99.75)),
        ("SHORT", 100.12, 99.88, (100, 101, 99), ("stop_loss", 100.25)),
        ("LONG", None, 100.25, (100, 100.25, 99), ("take_profit", 100.25)),
        ("LONG", None, 100.25 + 1e-12, (100, 100.25, 99), ("take_profit", 100.25)),
    ],
)
def test_protection_checks_executable_levels_before_touch(side, stop, target, ohlc, expected):
    open_, high, low = ohlc
    fill = protective_bar_fill(
        symbol="MNQ",
        side=side,
        stop_loss=stop,
        take_profit=target,
        open_price=open_,
        high=high,
        low=low,
    )
    assert ((fill.reason, fill.price) if fill else None) == expected
    if fill:
        assert Decimal(str(fill.price)) % Decimal("0.25") == 0
        assert low <= fill.price <= high
        assert fill.theoretical_price == (stop if fill.reason == "stop_loss" else target)


@pytest.mark.parametrize(
    "symbol,target,high,expected,increment",
    [
        ("MNQ", 18346.39475, 18347, 18346.5, ".25"),
        ("FUT:MNQZ6", 18337.566, 18339, 18337.75, ".25"),
        ("NQ", 19090.53225, 19092, 19090.75, ".25"),
        ("MES", 21389.791, 21391, 21390, ".25"),
        ("MNQ", 17603.77075, 17605, 17604, ".25"),
        ("RTY", 100.04, 101, 100.1, ".1"),
        ("MYM", 100.04, 102, 101, "1"),
        ("AAPL", 100.004, 101, 100.01, ".01"),
    ],
)
def test_instrument_tick_size_and_observed_mnq_regressions(
    symbol, target, high, expected, increment
):
    fill = protective_bar_fill(
        symbol=symbol,
        side="LONG",
        stop_loss=None,
        take_profit=target,
        open_price=target - 1,
        high=high,
        low=target - 2,
    )
    assert fill.price == expected
    assert Decimal(str(fill.price)) % Decimal(increment) == 0


@pytest.mark.parametrize(
    "side,ticks,price,limit,expected",
    [
        ("SELL", 0, 100.25, 100.25, 100.25),
        ("SELL", 2, 100.25, 100.25, 100.25),
        ("BUY", 2, 99.75, 99.75, 99.75),
        ("SELL", 0.5, 101, 100.25, 100.75),
        ("BUY", 0.5, 99, 99.75, 99.25),
        ("SELL", 20, 101, 100.25, 100.25),
        ("BUY", 20, 99, 99.75, 99.75),
        ("SELL", 0.5, 99.75, None, 99.5),
        ("BUY", 0.5, 100.25, None, 100.5),
    ],
)
def test_slippage_is_adverse_on_grid_and_respects_limit(side, ticks, price, limit, expected):
    result = adverse_slippage_price(
        price, order_side=side, ticks=ticks, tick_size=0.25, price_increment=0.25, limit_price=limit
    )
    assert result == expected
    assert result <= price if side == "SELL" else result >= price
    if limit is not None:
        assert result >= limit if side == "SELL" else result <= limit


def test_zero_slippage_does_not_rewrite_observed_market_quotes():
    assert (
        adverse_slippage_price(
            100.123, order_side="BUY", ticks=0, tick_size=0.25, price_increment=0.25
        )
        == 100.123
    )


@pytest.mark.parametrize("symbol", ["FUT:GC", "FUT:UNKNOWN", "NKD"])
def test_unsupported_identified_future_does_not_inherit_penny_tick(symbol):
    with pytest.raises(ValueError, match="Missing minimum price increment"):
        protective_bar_fill(
            symbol=symbol,
            side="LONG",
            stop_loss=None,
            take_profit=100.12,
            open_price=100,
            high=101,
            low=99,
        )


def test_price_helpers_are_exact_mechanical_extraction():
    from ati_shared_sdk.common.historical_runtime import prices
    from historical_economics_reference import historical_execution_prices as original

    shared = ast.parse(inspect.getsource(prices))
    reference = ast.parse(inspect.getsource(original))
    shared_functions = {node.name: node for node in shared.body if isinstance(node, ast.FunctionDef)}
    for node in reference.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        owner = shared_functions['_default_execution_price_increment' if node.name == 'execution_price_increment' else node.name]
        owner.name = node.name
        assert ast.dump(owner) == ast.dump(node)
