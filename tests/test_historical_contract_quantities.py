"""BUG381: futures entries, reductions and recorded fills use whole contracts."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.historical_runtime.economics import HistoricalEconomicsMixin, size_frozen_position
from ati_shared_sdk.common.historical_runtime.instrument_context import with_frozen_instrument
from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
from ati_shared_sdk.common.historical_runtime.quantities import executable_quantity
from ati_shared_sdk.common.historical_runtime.state import _OpenPosition


START = datetime(2026, 10, 16, 14, tzinfo=UTC)


def position(symbol="MES", quantity=10, side="LONG"):
    return _OpenPosition(symbol=symbol, side=side, quantity=quantity,
        entry_time=START, entry_price=2800, entry_order={"filledEntryQuantity": quantity})


@pytest.mark.parametrize("symbol", ["MES", "MESZ26", "FUT:MES", "FUT:CL", "MNQ"])
@pytest.mark.parametrize("percent", [33, .33])
def test_percentage_reductions_floor_contracts_not_round_up(symbol, percent):
    assert HistoricalEconomicsMixin._ee_exit_quantity(10, action="PARTIAL_EXIT",
        quantity=10, close_percent=percent, symbol=symbol) == 3


@pytest.mark.parametrize("quantity, percent, expected", [(1, 33, 0), (10, 50, 5), (10, 100, 10), (10, 150, 10)])
def test_percentage_edges(quantity, percent, expected):
    assert HistoricalEconomicsMixin._ee_exit_quantity(quantity, action="PARTIAL_EXIT",
        quantity=quantity, close_percent=percent, symbol="MES") == expected


def test_explicit_fractional_reduction_uses_the_same_grid():
    assert HistoricalEconomicsMixin._ee_exit_quantity(10, action="PARTIAL_EXIT",
        quantity=3.3, close_percent=None, symbol="MES") == 3
    assert HistoricalEconomicsMixin._ee_exit_quantity(10, action="EXIT_POSITION",
        quantity=3.3, close_percent=33, symbol="MES") == 10


@pytest.mark.parametrize("quantity", [3.3, float("nan"), float("inf"), -1])
def test_fractional_or_invalid_contract_entries_fail_closed(quantity):
    with pytest.raises(ValueError, match="Futures execution quantity"):
        size_frozen_position(HistoricalExecutionConfig(), position(quantity=quantity), equity=100000, point_value=5)


def test_frozen_fixed_quantity_is_also_validated_after_sizing():
    with pytest.raises(ValueError, match="whole number"):
        size_frozen_position(HistoricalExecutionConfig(researchQuantity={"mode": "FIXED", "fixed": 3.3}),
            position(), equity=100000, point_value=5)


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_explicit_partial_records_three_then_seven_and_conserves_pnl_and_fees(side):
    owner = HistoricalEconomicsMixin()
    state = SimpleNamespace(request=SimpleNamespace(execution=HistoricalExecutionConfig(commissionPerContract=.62),
        timeframe="5m", unified_runtime_shadow=None), trades=[], markers=[])
    current = position(side=side)
    sign = 1 if side == "LONG" else -1
    reduction = owner._ee_exit_quantity(10, action="PARTIAL_EXIT", quantity=10, close_percent=33, symbol="MES")
    current, cash = owner._apply_exit_fill(state=state, position=current,
        bar={"timestamp": START + timedelta(minutes=5)}, fill_price=2800 + sign * 10,
        fill_quantity=reduction, cash=100000, point_value=5, reason="partial_take_profit", ee_rule_id="partial")
    assert current.quantity == 7
    current, cash = owner._close_position(state=state, position=current,
        bar={"timestamp": START + timedelta(minutes=10)}, price=2800 + sign * 20,
        cash=cash, point_value=5, reason="take_profit", ee_rule_id="final")
    assert current is None
    assert [trade.quantity for trade in state.trades] == [3, 7]
    assert sum(trade.grossPnl for trade in state.trades) == 850
    assert sum(trade.commission for trade in state.trades) == pytest.approx(12.4)
    assert cash == pytest.approx(100837.6)


def test_fills_cannot_bypass_grid_or_emit_fractional_trade_rows():
    owner = HistoricalEconomicsMixin()
    state = SimpleNamespace(trades=[])
    with pytest.raises(ValueError, match="whole number"):
        owner._apply_exit_fill(state=state, position=position(), bar={}, fill_price=2800,
            fill_quantity=3.3, cash=100000, point_value=5, reason="partial", ee_rule_id=None)
    with pytest.raises(ValueError, match="whole number"):
        owner._close_position(state=state, position=position(quantity=6.7), bar={}, price=2800,
            cash=100000, point_value=5, reason="final", ee_rule_id=None)
    assert state.trades == []


def test_equity_fractional_shares_and_authoritative_identity_are_preserved():
    assert executable_quantity("AAPL", 3.3) == 3.3
    assert HistoricalEconomicsMixin._ee_exit_quantity(10, action="PARTIAL_EXIT",
        quantity=10, close_percent=.33, symbol="AAPL") == pytest.approx(3.3)

    @with_frozen_instrument
    def equity(*, instrument):
        return executable_quantity("ES", 3.3)

    assert equity(instrument=dict(symbol="ES", assetClass="equity", currency="USD", pointValue=1, tickSize=.01)) == 3.3
    with pytest.raises(ValueError, match="whole number"):
        executable_quantity("ES", 3.3)


def test_float_noise_does_not_create_or_destroy_a_contract():
    assert executable_quantity("MES", 3.0000000000000004) == 3
    assert executable_quantity("MES", 2.9999999999999996, reduction=True) == 3


@pytest.mark.parametrize("symbol", ["ICLN", "ICLR", "ESLT", "IHI", "CL", "GC", "MESOTHER", "MESZ", "MESA26"])
def test_equity_names_sharing_a_futures_prefix_are_not_contracts(symbol):
    assert executable_quantity(symbol, 3.3) == 3.3
