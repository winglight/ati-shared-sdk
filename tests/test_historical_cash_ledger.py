"""Ordered cash evidence must preserve fills, fees and strict reconciliation."""
from datetime import UTC, datetime, timedelta
import math
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.historical_runtime.cash_ledger import replay_cash_from_trade_pnls
from ati_shared_sdk.common.historical_runtime.economics import HistoricalEconomicsMixin
from ati_shared_sdk.common.historical_runtime.models import StudioBacktestExecutionConfig
from ati_shared_sdk.common.historical_runtime.owner_helpers import HistoricalOwnerHelpers
from ati_shared_sdk.common.historical_runtime.session_equity import ResearchSessionEquity
from ati_shared_sdk.common.historical_runtime.state import _OpenPosition


def test_cash_rebuild_preserves_original_float_operation_order():
    pnls = [5.76] * 2000
    actual = 100000.0
    for pnl in pnls:
        actual += pnl
    rebuilt = replay_cash_from_trade_pnls(100000.0, iter(pnls))
    assert rebuilt == actual
    assert abs(rebuilt - (100000.0 + sum(pnls))) > 1e-8
    assert abs(rebuilt - (100000.0 + math.fsum(pnls))) > 1e-8


def test_empty_cash_rebuild_and_split_continuations_are_exact():
    pnls = [5.76, -4.24, 125.125, -0.1] * 1000
    expected = replay_cash_from_trade_pnls(100000.0, pnls)
    actual = replay_cash_from_trade_pnls(100000.0, ())
    assert actual == 100000.0
    for start in range(0, len(pnls), 137):
        actual = replay_cash_from_trade_pnls(actual, pnls[start:start + 137])
    assert actual == expected


@pytest.mark.parametrize("invalid", [True, False, None, float("nan"), float("inf"), -float("inf"), "bad"])
@pytest.mark.parametrize("field", ["initial", "pnl"])
def test_cash_rebuild_rejects_invalid_amounts(invalid, field):
    with pytest.raises(ValueError, match="invalid|finite"):
        replay_cash_from_trade_pnls(invalid if field == "initial" else 100000.0,
                                    [invalid] if field == "pnl" else [])


def test_cash_rebuild_rejects_overflow():
    with pytest.raises(ValueError, match="running balance must be finite"):
        replay_cash_from_trade_pnls(1e308, [1e308])


def _long_replay(*, overnight=False, terminal=False, session_count=100, trades_per_session=20,
                 bar_seconds=300):
    days = []
    day = datetime(2024, 1, 2, 13, 30, tzinfo=UTC)
    while len(days) < session_count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    rows = [dict(date=d.date().isoformat(), startTime=d.isoformat(), sessionOpen=d.isoformat(),
                 endTime=(d + timedelta(hours=6, minutes=30)).isoformat(),
                 sessionClose=(d + timedelta(hours=6, minutes=30)).isoformat()) for d in days]
    initial = 100000.0
    timeframe = f"{bar_seconds}s" if bar_seconds < 60 else f"{bar_seconds // 60}m"
    recorder = ResearchSessionEquity(rows=rows, start=rows[0]["startTime"], end=rows[-1]["endTime"],
        timeframe=timeframe, initial_cash=initial, overnight_allowed=overnight)
    owner = HistoricalEconomicsMixin()
    state = SimpleNamespace(request=SimpleNamespace(
        execution=StudioBacktestExecutionConfig(initialCash=initial, commissionPerContract=2.12,
            slippageModel={"type": "none", "ticks": 0, "tickSize": .25}),
        symbols=["MES"], timeframe=timeframe, unified_runtime_shadow=None), trades=[], markers=[],
        session_equity=recorder, max_drawdown=0.0, max_drawdown_pct=0.0, daily_equity={},
        equity_curve=[], drawdown_curve=[], account_equity_path=[])
    cash = initial
    for day_index, start in enumerate(days):
        bar_count = 23400 // bar_seconds
        for ordinal in range(bar_count):
            opened = start + timedelta(seconds=bar_seconds * ordinal)
            closed = opened + timedelta(seconds=bar_seconds)
            bar = dict(timestamp=opened, end=closed, open=5000., high=5002., low=5000., close=5002., volume=1)
            terminal_bar = terminal and day_index == len(days) - 1 and ordinal == bar_count - 1
            trades = []
            if ordinal < trades_per_session:
                position = _OpenPosition(symbol="MES", side="LONG", quantity=1, entry_time=opened,
                                         entry_price=5000.)
                _, cash = owner._close_position(state=state, position=position, bar=bar, price=5002.,
                    cash=cash, point_value=5, reason="synthetic_signal_close", ee_rule_id=None, exit_time=closed)
                trades = state.trades[-1:]
            recorder.observe_bar(bar, equity=cash + 10 if terminal_bar else cash, cash=cash,
                exposed_before=bool(trades) or terminal_bar, exposed_after=terminal_bar, trades=trades)
            if terminal_bar:
                position = _OpenPosition(symbol="MES", side="LONG", quantity=1, entry_time=opened,
                                         entry_price=5000.)
                _, cash = owner._close_position(state=state, position=position, bar=bar, price=5002.,
                    cash=cash, point_value=5, reason="flatten_at_end", ee_rule_id=None, exit_time=closed)
                HistoricalOwnerHelpers._record_terminal_equity(state, bar, cash, cash + 4.24)
    return state, cash


@pytest.mark.parametrize("overnight", [False, True])
@pytest.mark.parametrize("terminal", [False, True])
def test_long_actual_economics_reconciles_without_regrouping_or_dropping_fees(overnight, terminal):
    state, cash = _long_replay(overnight=overnight, terminal=terminal)
    expected = replay_cash_from_trade_pnls(state.request.execution.initial_cash,
                                         (trade.pnl for trade in state.trades))
    assert cash == expected == state.session_equity.realized_cash
    assert len(state.trades) == 2000 + terminal
    assert all(trade.grossPnl == 10 and trade.commission == 4.24 and trade.pnl == 5.76
               for trade in state.trades)
    output, contract = state.session_equity.finalize(ending_equity=expected, trade_count=len(state.trades))
    assert contract["status"] == "VERIFIED"
    assert all(row["flat"] for row in output)
    if terminal:
        assert state.trades[-1].exit_reason == "flatten_at_end"
        assert output[-1]["equity"] == cash
        assert state.equity_curve[-1]["value"] == cash
        if overnight:
            assert output[-1]["unrealizedPnl"] == 0
            assert contract["tradeRealizations"][-1]["terminalSettlement"] is True


def test_wrong_final_cash_still_fails_with_bounded_numeric_diagnostics():
    state, cash = _long_replay()
    with pytest.raises(ValueError, match="session equity does not reconcile with final economic PnL") as failure:
        state.session_equity.finalize(ending_equity=cash + .01, trade_count=len(state.trades))
    message = str(failure.value)
    assert "trade_count=2000" in message and "session_count=100" in message
    assert "initial=100000.0" in message and "session_delta=" in message and "last_delta=" in message
    assert len(message) < 500


def test_overnight_cash_check_still_rejects_missing_trade_cost():
    state, cash = _long_replay(overnight=True)
    recorder = state.session_equity
    # Corrupt only the supplied terminal cash; independently recorded trade PnL
    # retains the fee, so the unchanged tight cash assertion must reject it.
    last = recorder.last_start
    with pytest.raises(ValueError, match="terminal cash does not reconcile to realized net trade PnL"):
        recorder.settle_terminal({"timestamp": last, "end": recorder.last_end}, cash=cash + 4.24, trades=[])


@pytest.mark.parametrize("overnight", [False, True])
@pytest.mark.parametrize("terminal", [False, True])
def test_busy_single_session_reconciles_independent_cash_boundaries(overnight, terminal):
    state, cash = _long_replay(overnight=overnight, terminal=terminal,
        session_count=1, trades_per_session=2000, bar_seconds=5)
    recorder = state.session_equity
    assert abs(recorder.realized_pnl[0] - (cash - recorder.initial_cash)) > 1e-8
    output, contract = recorder.finalize(ending_equity=replay_cash_from_trade_pnls(
        recorder.initial_cash, (trade.pnl for trade in state.trades)), trade_count=len(state.trades))
    assert contract["status"] == "VERIFIED"
    assert output[0]["pnl"] == cash - recorder.initial_cash
    if overnight:
        assert output[0]["realizedPnl"] == cash - recorder.initial_cash


@pytest.mark.parametrize("overnight", [False, True])
def test_equal_opposite_corrupted_session_cash_cannot_hide_in_final_balance(overnight):
    state, cash = _long_replay(overnight=overnight)
    recorder = state.session_equity
    recorder.observations[0]["equity"] += .01
    if overnight:
        recorder.observations[0]["cash"] += .01
    with pytest.raises(ValueError, match="session MTM change|session closing equity"):
        recorder.finalize(ending_equity=cash, trade_count=len(state.trades))


def test_overnight_no_trade_session_and_same_bar_partial_terminal_costs():
    starts = [datetime(2024, 1, day, 13, 30, tzinfo=UTC) for day in (2, 3, 4)]
    rows = [dict(date=start.date().isoformat(), startTime=start.isoformat(), sessionOpen=start.isoformat(),
        endTime=(start + timedelta(hours=1)).isoformat(),
        sessionClose=(start + timedelta(hours=1)).isoformat()) for start in starts]
    recorder = ResearchSessionEquity(rows=rows, start=rows[0]["startTime"], end=rows[-1]["endTime"],
        timeframe="1h", initial_cash=100000, overnight_allowed=True)
    execution = StudioBacktestExecutionConfig(initialCash=100000, commissionPerContract=2.12,
        slippageModel={"type": "none", "ticks": 0, "tickSize": .25})
    state = SimpleNamespace(request=SimpleNamespace(execution=execution, symbols=["MES"],
        timeframe="1h", unified_runtime_shadow=None), trades=[], markers=[], session_equity=recorder,
        max_drawdown=0.0, max_drawdown_pct=0.0, daily_equity={}, equity_curve=[], drawdown_curve=[],
        account_equity_path=[])
    owner = HistoricalEconomicsMixin()
    position = _OpenPosition(symbol="MES", side="LONG", quantity=2, entry_time=starts[0], entry_price=5000.,
                             entry_order={"filledEntryQuantity": 2})
    for start, equity in zip(starts[:2], [100010., 100020.], strict=True):
        recorder.observe_bar({"timestamp": start}, equity=equity, cash=100000,
                             exposed_before=True, exposed_after=True)
    bar = {"timestamp": starts[2], "close": 5002.}
    partial_time = starts[2] + timedelta(minutes=30)
    position, cash = owner._apply_exit_fill(state=state, position=position, bar=bar,
        fill_price=5002., fill_quantity=1, cash=100000., point_value=5,
        reason="partial_take_profit", ee_rule_id=None, exit_time=partial_time)
    assert position.quantity == 1
    recorder.observe_bar(bar, equity=cash + 10, cash=cash, exposed_before=True,
                         exposed_after=True, trades=state.trades[:])
    _, cash = owner._close_position(state=state, position=position, bar=bar, price=5002., cash=cash,
        point_value=5, reason="flatten_at_end", ee_rule_id=None, exit_time=starts[2] + timedelta(hours=1))
    HistoricalOwnerHelpers._record_terminal_equity(state, bar, cash, 100020.)
    expected = replay_cash_from_trade_pnls(100000., (trade.pnl for trade in state.trades))
    output, contract = recorder.finalize(ending_equity=expected, trade_count=2)
    assert output[0]["realizedPnl"] == output[1]["realizedPnl"] == 0
    assert output[0]["cash"] == output[1]["cash"] == 100000.
    assert output[1]["unrealizedPnl"] == 20
    assert output[2]["realizedPnl"] == cash - 100000.
    assert output[2]["unrealizedPnl"] == 0
    assert all(trade.commission == 4.24 and trade.pnl == 5.76 for trade in state.trades)
    assert [event["terminalSettlement"] for event in contract["tradeRealizations"]] == [False, True]
