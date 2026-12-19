from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.pine_orb_source import (
    SOURCE_CODE_HASH,
    BracketOrder,
    PineOrbReferenceReplay,
    PineOrbSource,
    Position,
    TraceFill,
    TraceScope,
    _standing_fill,
    compare_native_trace,
)


ORIGIN = datetime(2023, 7, 12, 13, 5, tzinfo=UTC)
DAY = ORIGIN.date()
OPENING_START = 25
FIRST_SIGNAL = 40


def bar(index, *, opening=100.0, high=100.25, low=99.75, close=100.0, volume=1.0):
    return {
        "timestamp": ORIGIN + timedelta(minutes=index),
        "timeframe": "1m",
        "symbol": "NQ",
        "is_closed": True,
        "open": opening,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


def seeded_replay():
    engine = PineOrbReferenceReplay(
        source_code_hash=SOURCE_CODE_HASH, history_origin=ORIGIN, instrument="NQ"
    )
    for i in range(FIRST_SIGNAL):
        row = bar(i, high=104.0, low=96.0) if i < OPENING_START else bar(i)
        assert engine.step(row, trading_day=DAY).fills == ()
    return engine


def enter_long(engine):
    return engine.step(
        bar(FIRST_SIGNAL, opening=100.5, high=101.5, low=100.0, close=101.0, volume=10.0),
        trading_day=DAY,
    )


def test_same_bar_entry_uses_the_completed_close_without_post_fill_recalculation():
    result = enter_long(seeded_replay())
    (fill,) = result.fills
    assert (fill.order_id, fill.side, fill.price, fill.timestamp) == (
        "L",
        "long",
        101.0,
        ORIGIN + timedelta(minutes=FIRST_SIGNAL + 1),
    )
    assert result.position == Position("long", 101.0)
    assert result.standing_bracket is None
    assert result.decision.submitted_entries_today == 1
    assert all(order.stop is None and order.limit is None for order in result.decision.brackets)


def test_direct_reversal_uses_the_same_close_for_both_legs_and_carries_entry_bar():
    engine = seeded_replay()
    enter_long(engine)
    result = engine.step(
        bar(41, opening=100.5, high=101.0, low=99.25, close=99.5, volume=100.0), trading_day=DAY
    )
    assert [(fill.kind, fill.side, fill.order_id, fill.price) for fill in result.fills] == [
        ("exit", "long", "S", 99.5),
        ("entry", "short", "S", 99.5),
    ]
    assert all(fill.timestamp == ORIGIN + timedelta(minutes=42) for fill in result.fills)
    assert result.position == Position("short", 99.5)
    assert result.decision.position_before_close_orders == Position("long", 101.0)
    assert result.decision.bars_in_position == 0
    assert result.decision.submitted_entries_today == 2
    assert result.standing_bracket.stop == pytest.approx(101.0 + result.decision.atr)
    following = engine.step(
        bar(42, opening=99.5, high=99.75, low=99.25, close=99.5), trading_day=DAY
    )
    assert not following.fills
    assert following.decision.bars_in_position == 1
    assert following.standing_bracket.stop == pytest.approx(99.5 + following.decision.atr)
    assert following.standing_bracket.limit == pytest.approx(99.5 - 1.4 * following.decision.atr)


def test_atr_bracket_is_replaced_after_each_close_using_the_actual_entry_average():
    engine = seeded_replay()
    enter_long(engine)
    first = engine.step(bar(41, opening=101.0, high=102.5, low=100.5, close=102.0), trading_day=DAY)
    second = engine.step(
        bar(42, opening=102.0, high=103.0, low=99.75, close=102.0), trading_day=DAY
    )
    for result in (first, second):
        assert not result.fills and result.standing_bracket.order_id == "L-Exit"
        assert result.standing_bracket.stop == pytest.approx(101.0 - result.decision.atr)
        assert result.standing_bracket.limit == pytest.approx(101.0 + 1.4 * result.decision.atr)
    assert second.decision.atr > first.decision.atr
    assert second.standing_bracket.stop < first.standing_bracket.stop
    assert second.standing_bracket.limit > first.standing_bracket.limit
    gap = engine.step(bar(43, opening=92.0, high=93.0, low=91.0, close=92.5), trading_day=DAY)
    (fill,) = gap.fills
    assert (fill.order_id, fill.price, fill.reason, fill.timestamp) == (
        "L-Exit",
        92.0,
        "stop",
        ORIGIN + timedelta(minutes=43),
    )
    assert gap.position is None and gap.standing_bracket is None


def test_competing_close_queue_requires_an_independent_order_trace():
    engine = seeded_replay()
    enter_long(engine)
    with pytest.raises(ValueError, match="competing_close_orders_need_native_trace"):
        engine.step(
            bar(41, opening=101.0, high=101.5, low=94.5, close=95.0, volume=100.0), trading_day=DAY
        )
    with pytest.raises(ValueError, match="fresh_history_after_failure"):
        engine.step(bar(42), trading_day=DAY)


def test_stop_and_target_overlap_uses_the_documented_ohlc_path_and_rejects_ties():
    bracket = BracketOrder("L-Exit", "L", 95.0, 105.0)
    position = Position("long", 100.0)
    fill = _standing_fill(bar(1, opening=101.5, high=106.0, low=94.0), bracket, position)
    assert (fill.price, fill.reason) == (105.0, "target")
    with pytest.raises(ValueError, match="equal_distance_dual_touch_unproven"):
        _standing_fill(bar(1, high=106.0, low=94.0), bracket, position)
    with pytest.raises(ValueError, match="fractional_tick_execution_unproven"):
        _standing_fill(
            bar(1, high=103.9, low=99.0), BracketOrder("L-Exit", "L", 95.0, 104.1), position
        )


def test_time_exit_and_session_end_follow_the_original_clock_and_observed_flat_reset():
    owner = PineOrbSource(source_code_hash=SOURCE_CODE_HASH, history_origin=ORIGIN, instrument="NQ")
    for i in range(FIRST_SIGNAL):
        owner.close(bar(i), trading_day=DAY, position=None)
    for i in range(40, 71):
        side = "long" if i < 55 else "short"
        result = owner.close(bar(i), trading_day=DAY, position=Position(side, 100.0))
        assert result.bars_in_position == i - 40
        assert len(result.market_exits) == int(i == 70)
    assert (result.market_exits[0].from_entry, result.market_exits[0].reason) == ("S", "Time Exit")
    owner.close(bar(71), trading_day=DAY, position=None)
    closing = owner.close(bar(355), trading_day=DAY, position=Position("short", 100.0))
    assert closing.bars_in_position == 0
    assert (closing.market_exits[0].from_entry, closing.market_exits[0].reason) == (
        None,
        "Session End",
    )


def test_source_identity_and_authoritative_closed_bar_are_required():
    with pytest.raises(ValueError, match="code_hash_mismatch"):
        PineOrbSource(source_code_hash="e" * 64, history_origin=ORIGIN, instrument="NQ")
    owner = PineOrbSource(source_code_hash=SOURCE_CODE_HASH, history_origin=ORIGIN, instrument="NQ")
    with pytest.raises(ValueError, match="requires_closed_one_minute_bars"):
        owner.close({**bar(0), "is_closed": False}, trading_day=DAY, position=None)
    with pytest.raises(ValueError, match="requires_closed_one_minute_bars"):
        owner.close({**bar(0), "symbol": "MNQ"}, trading_day=DAY, position=None)
    with pytest.raises(ValueError, match="history_origin_or_order_mismatch"):
        owner.close(bar(1), trading_day=DAY, position=None)
    with pytest.raises(ValueError, match="requires_exchange_trading_day"):
        owner.close(bar(0), trading_day=None, position=None)


@pytest.fixture
def native_trace_fixture():
    rows = [
        (bar(i, high=104.0, low=96.0) if i < OPENING_START else bar(i), DAY)
        for i in range(FIRST_SIGNAL)
    ]
    rows.extend(
        [
            (bar(40, opening=100.5, high=101.5, low=100, close=101, volume=10), DAY),
            (bar(41, opening=100.5, high=101, low=99.25, close=99.5, volume=100), DAY),
            (bar(42, opening=99.5, high=99.75, low=99.25, close=99.5), DAY),
        ]
    )
    signal = ORIGIN + timedelta(minutes=40)
    reversal = ORIGIN + timedelta(minutes=41)
    end = ORIGIN + timedelta(minutes=42)
    scope = TraceScope(SOURCE_CODE_HASH, "NQ", "CME_MINI:NQ1!", "1m", ORIGIN, end)
    native = (
        TraceFill(signal, "entry", "long", "L", 101.0, 1),
        TraceFill(reversal, "exit", "long", "S", 99.5, 1),
        TraceFill(reversal, "entry", "short", "S", 99.5, 1),
    )
    return rows, scope, native


def test_compare_native_trace_uses_candle_labels_and_preserves_reversal_legs(native_trace_fixture):
    rows, scope, native = native_trace_fixture
    assert compare_native_trace(rows, bar_scope=scope, native_scope=scope, native_fills=native) == 3


@pytest.mark.parametrize(
    "mismatch", ["price", "order_id", "clock", "order", "quantity", "missing", "extra"]
)
def test_compare_native_trace_reports_the_first_different_leg(native_trace_fixture, mismatch):
    rows, scope, native = native_trace_fixture
    entry, closed, opened = native
    changed = {
        "price": [replace(closed, price=99.25), opened],
        "order_id": [replace(closed, order_id="L-Exit"), opened],
        "clock": [replace(closed, bar_open=opened.bar_open + timedelta(minutes=1)), opened],
        "order": [opened, closed],
        "quantity": [replace(closed, quantity=2), opened],
        "missing": [],
        "extra": [closed, opened, opened],
    }
    failed_leg = 4 if mismatch == "extra" else 2
    with pytest.raises(ValueError, match=f"orb_source_native_fill_mismatch at leg {failed_leg}"):
        compare_native_trace(
            rows, bar_scope=scope, native_scope=scope, native_fills=[entry, *changed[mismatch]]
        )


def test_compare_native_trace_rejects_mismatched_instrument_and_truncated_bars(
    native_trace_fixture,
):
    rows, scope, native = native_trace_fixture
    foreign = replace(scope, instrument="MNQ", chart_symbol="CME_MINI:MNQ1!")
    with pytest.raises(ValueError, match="orb_source_native_trace_scope_mismatch"):
        compare_native_trace(rows, bar_scope=scope, native_scope=foreign, native_fills=native)
    with pytest.raises(ValueError, match="orb_source_native_trace_candles_incomplete"):
        compare_native_trace(rows[:-1], bar_scope=scope, native_scope=scope, native_fills=native)


def test_compare_native_trace_does_not_turn_a_competing_fill_into_native_parity(
    native_trace_fixture,
):
    rows, scope, native = native_trace_fixture
    rows[41] = (bar(41, opening=101, high=101.5, low=94.5, close=95, volume=100), DAY)
    with pytest.raises(ValueError, match="competing_close_orders_need_native_trace"):
        compare_native_trace(rows, bar_scope=scope, native_scope=scope, native_fills=native)
