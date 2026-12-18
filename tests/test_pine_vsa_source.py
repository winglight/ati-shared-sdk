from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.pine_vsa_source import (
    PineVsaReferenceReplay, SOURCE_CODE_HASH, TRADINGVIEW_SCRIPT_ID, VsaBracket, _Bar, _intrabar_touch,
)


ORIGIN = datetime(2024, 1, 3, 14, 30, tzinfo=UTC)


def bar(index, *, opening=1050, high=1100, low=1000, close=1050, volume=10):
    return {
        "timestamp": ORIGIN + timedelta(minutes=5 * index),
        "symbol": "MNQ",
        "timeframe": "5m",
        "is_closed": True,
        "open": opening,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


def seed_and_signal(**costs):
    replay = PineVsaReferenceReplay(script_id=TRADINGVIEW_SCRIPT_ID, source_code_hash=SOURCE_CODE_HASH, history_origin=ORIGIN, **costs)
    for index in range(18):
        assert replay.step(bar(index)).decision.entry_side is None
    replay.step(bar(18, close=1000))
    # The published script computes a wide-spread indicator but does not gate on it.
    signal = replay.step(bar(19, opening=1000, high=1050, volume=100))
    assert signal.decision.entry_side == signal.pending_entry == "long"
    assert signal.decision.evaluated_at == bar(20)["timestamp"]
    assert signal.fills == ()
    assert signal.position is None
    return replay


def test_reverses_both_directions_on_next_open_and_charges_one_fee_per_leg():
    replay = seed_and_signal(commission_per_contract=0.55, slippage_ticks=1)
    turn_short = replay.step(bar(20, high=1050, close=1000, volume=200))
    assert turn_short.pending_entry == "short"
    assert [(f.phase, f.kind, f.order_id, f.price) for f in turn_short.fills] == [
        ("open", "entry", "Absorb Long", 1050.25),
    ]

    turn_long = replay.step(bar(21, opening=1025, high=1050, volume=300))
    assert turn_long.pending_entry == "long"
    assert [(f.kind, f.side, f.order_id, f.reason, f.price) for f in turn_long.fills] == [
        ("exit", "long", "Reject Short", "reversal", 1024.75),
        ("entry", "short", "Reject Short", "signal", 1024.75),
    ]
    assert turn_long.next_bracket.entry_id == "Reject Short"

    result = replay.step(bar(22, opening=1025, high=1050, low=1020))
    assert [(f.kind, f.side, f.order_id, f.reason, f.price) for f in result.fills] == [
        ("exit", "short", "Absorb Long", "reversal", 1025.25),
        ("entry", "long", "Absorb Long", "signal", 1025.25),
    ]
    assert all(f.phase == "open" and f.bar_open == bar(22)["timestamp"] for f in result.fills)
    assert all(f.quantity == 1 for f in [*turn_short.fills, *turn_long.fills, *result.fills])
    assert sum(f.commission for f in [*turn_short.fills, *turn_long.fills, *result.fills]) == pytest.approx(2.75)
    assert result.position == "long"
    assert result.next_bracket.entry_id == "Absorb Long"


def test_requoted_protection_only_sees_subsequent_candles():
    replay = seed_and_signal(slippage_ticks=1)
    result = replay.step(bar(20, high=1070, close=1000))
    assert [f.kind for f in result.fills] == ["entry"]
    assert result.next_bracket.limit == pytest.approx(1035)
    assert result.position == "long"
    hit = replay.step(bar(21, opening=1040, high=1050, close=1000))
    assert [(f.phase, f.kind, f.reason, f.price) for f in hit.fills] == [
        ("open", "exit", "target", 1040),
    ]
    assert hit.position is None


def test_prev_close_bracket_can_exit_new_lot_inside_entry_bar():
    replay = seed_and_signal()
    result = replay.step(bar(20, opening=1040, high=1090, low=1025))
    assert [(f.phase, f.kind, f.reason, f.price) for f in result.fills] == [
        ("open", "entry", "signal", 1040),
        ("intrabar", "exit", "target", 1086.75),
    ]
    assert result.next_bracket is None


@pytest.mark.parametrize(
    "high,low,reason,price",
    [(1100, 985, "stop", 989.75), (1090, 960, "target", 1086.75)],
)
def test_two_bracket_touches_follow_documented_ohlc_path(high, low, reason, price):
    replay = seed_and_signal(slippage_ticks=1)
    result = replay.step(bar(20, opening=1040, high=high, low=low))
    assert [(f.reason, f.price) for f in result.fills] == [("signal", 1040.25), (reason, price)]


def test_equal_distance_and_opening_reversal_conflicts_fail_without_advancing_replay():
    replay = seed_and_signal()
    with pytest.raises(ValueError, match="equal_distance"):
        replay.step(bar(20, opening=1025, high=1090, low=960))
    step = replay.step(bar(20, high=1050, close=1000, volume=200))
    assert step.pending_entry == "short"
    with pytest.raises(ValueError, match="reversal_and_bracket_at_open"):
        replay.step(bar(21, opening=1035, high=1050))
    assert replay.step(bar(21, opening=1025, high=1050)).position == "short"


def test_undefined_delta_breaks_the_previous_bar_flip():
    replay = PineVsaReferenceReplay(script_id=TRADINGVIEW_SCRIPT_ID, source_code_hash=SOURCE_CODE_HASH, history_origin=ORIGIN)
    for index in range(17):
        replay.step(bar(index))
    replay.step(bar(17, close=1000))
    replay.step(bar(18, high=1050, low=1050))
    no_entry = replay.step(bar(19, opening=1000, high=1050, volume=100))
    assert no_entry.pending_entry is None
    assert no_entry.fills == ()
    assert no_entry.position is None


def test_fractional_stop_waits_for_the_executable_tick():
    replay = seed_and_signal()
    result = replay.step(bar(20, high=1070, low=1000.25))
    assert result.next_bracket.stop == pytest.approx(990.2475)
    retained = replay.step(bar(21, high=1060, low=990.25))
    assert retained.fills == ()
    assert retained.position == "long"


def test_closed_scope_and_history_origin_required():
    replay = PineVsaReferenceReplay(script_id=TRADINGVIEW_SCRIPT_ID, source_code_hash=SOURCE_CODE_HASH, history_origin=ORIGIN)
    with pytest.raises(ValueError, match="history_origin_mismatch"):
        replay.step(bar(1))
    unclosed = dict(bar(0), is_closed=False)
    with pytest.raises(ValueError, match="requires_closed"):
        replay.step(unclosed)
    assert replay.step(bar(0)).position is None
    with pytest.raises(ValueError, match="bars_out_of_order"):
        replay.step(bar(0))


@pytest.mark.parametrize(
    "scope,side,stop,target,opening,high,low,price,reason",
    [
        ("2024-01-18", "short", 16860.25 * 1.01, 16858.75 * 0.965, 16996.75, 17047.5, 16995.5, 17029, "stop"),
        ("2024-04-25", "short", 17572.75 * 1.01, 17567.5 * 0.965, 17567.75, 17788, 17547, 17748.5, "stop"),
        ("2024-07-30", "long", 18927.75 * 0.99, 18939.25 * 1.035, 18938.5, 18955.5, 18726.75, 18738.25, "stop"),
        ("2025-04-07", "long", 17219.5 * 0.99, 17261.5 * 1.035, 17261.5, 18121.75, 17253.75, 17865.75, "target"),
    ],
)
def test_native_bracket_prices(scope, side, stop, target, opening, high, low, price, reason):
    observed = _Bar.read(bar(0, opening=opening, high=high, low=low, close=opening))
    assert _intrabar_touch(observed, VsaBracket(side, stop, target)) == (price, reason), scope


def test_vsa_rejects_different_source_code():
    with pytest.raises(ValueError, match="requires_published_script"):
        PineVsaReferenceReplay(
            script_id=TRADINGVIEW_SCRIPT_ID, source_code_hash="0" * 64, history_origin=ORIGIN,
        )


def test_chart_clock_rejects_extra_holiday_candles_and_missing_regular_candles():
    def replay(rows, intervals):
        source = PineVsaReferenceReplay(
            script_id=TRADINGVIEW_SCRIPT_ID, source_code_hash=SOURCE_CODE_HASH, history_origin=ORIGIN,
        )
        return list(source.replay_chart(rows, matching_intervals=intervals))

    friday = ORIGIN
    monday = ORIGIN + timedelta(days=3)
    tuesday = ORIGIN + timedelta(days=4)
    intervals = [(friday, friday + timedelta(minutes=5)), (tuesday, tuesday + timedelta(minutes=5))]
    source_bars = [dict(bar(0), timestamp=friday), dict(bar(0), timestamp=tuesday)]
    assert len(replay(source_bars, intervals)) == 2
    with pytest.raises(ValueError, match="candle_clock_mismatch"):
        replay([source_bars[0], dict(bar(0), timestamp=monday), source_bars[1]], intervals)
    with pytest.raises(ValueError, match="candle_clock_mismatch"):
        replay(source_bars[:1], intervals)
