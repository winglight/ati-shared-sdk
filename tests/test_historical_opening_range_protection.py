"""The opening range policy uses filled trades and standing orders in shared replay."""
from datetime import datetime, timedelta
import json
import pickle
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.historical_runtime import prepared
from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace, trace_scope
from ati_shared_sdk.common.historical_runtime.replay import replay_history_batch
from ati_shared_sdk.common.historical_runtime.warmup import ExecutionBars
from test_prepared_historical_replay import fixture, run


CONTRACT = {
    "schemaVersion": "strategy-entry-geometry.v1", "invalidGeometryPolicy": "skip_before_fill",
    "openingRangeProtection": {
        "highReference": "rangeHigh", "lowReference": "rangeLow",
        "targetBelowRangePoints": 200, "targetRangeMultiple": .75,
        "activationProfitPoints": 20, "atrPeriod": 14, "atrMultiple": 3.5,
    },
}


@pytest.mark.parametrize("direction", [1, -1])
@pytest.mark.parametrize("case", ["fixed_target", "wide_trail", "old_stop", "invalid_open"])
def test_1m_native_replay_uses_actual_fill_and_protection_active_at_the_start_of_each_bar(monkeypatch, direction, case):
    args = fixture()
    args["workflow"] = json.loads(json.dumps(args["workflow"]).replace("5m", "1m"))
    args["execution"].update(strategyEntryGeometry=CONTRACT,
        slippageModel={"type": "fixed_ticks", "ticks": 25, "tickSize": .01})
    args["workflow"]["runtimeSpecs"]["eeSpec"]["rules"] = [
        {"ruleId": "stop", "layer": "risk", "semantic": "hard_stop.reference_price", "enabled": True,
         "triggerParams": {"mode": "reference_price", "reference": "structureStop"}},
    ]
    start = datetime.fromisoformat(args["session"]["sessionOpen"])

    def flip(price):
        return 1000 - price if direction == -1 else price

    def row(index, opened=500., high=501., low=499., close=500.):
        return {"symbol": "QQQ", "timeframe": "1m", "is_closed": True, "volume": 100.,
            "timestamp": (start + timedelta(minutes=index)).isoformat(), "open": flip(opened),
            "high": flip(low) if direction == -1 else high, "low": flip(high) if direction == -1 else low,
            "close": flip(close)}

    args["bars"] = [row(i) for i in range(390)]
    args["warmup_bars"] = [row(i) for i in range(-500, 0)]
    # Entry is 500.25, even though the signal price says 488. A high above
    # the threshold and a close at only +19.99 must leave the old stop in place.
    args["bars"][2] = row(2, 500, 522, 498, 520.24)
    args["bars"][3] = row(3, 519, 535, 498 if case != "old_stop" else 379, 520.25)
    args["bars"][4] = row(4, 522, 634 if case == "wide_trail" else 557, 521,
                          595 if case == "wide_trail" else 539)
    args["bars"][5] = row(5, 510, 511, 505, 509)
    if case == "invalid_open":
        args["bars"][1] = row(1, 555, 556, 554, 555)
    lower, upper = sorted((flip(480), flip(280 if case == "wide_trail" else 380)))

    def signals(self, workflow, bars, request, market, **kwargs):
        return [{
            "action": "BUY" if direction == 1 else "SELL", "intent": "OPEN", "symbol": "QQQ",
            "timestamp": bar["timestamp"], "entryPrice": flip(488.), "quantity": 1, "orderType": "MKT",
            "referenceLevels": {"rangeHigh": upper, "rangeLow": lower,
                                "structureStop": lower if direction == 1 else upper},
        } if bar["timestamp"] == start else None for bar in bars]

    async def split_at_first_move(owner, run_id, workflow, market, ee, **kwargs):
        kwargs.pop("final_chunk", None)
        rows = market.primary_bars
        first = SimpleNamespace(**vars(market))
        first.primary_bars = ExecutionBars(rows[:4], history_context=rows.history_context)
        session = await replay_history_batch(owner, run_id, workflow, first, ee, final_chunk=False, **kwargs)
        if case in {"fixed_target", "wide_trail"}:
            assert session.position is not None, trace.events[:12]
            assert session.position.opening_range_trail_active
            assert session.position.stop_loss == flip(500.25)
            assert session.position.take_profit == (None if case == "wide_trail" else flip(555.))
            assert session.opening_range_atr.count == 504
        second = SimpleNamespace(**vars(market))
        second.primary_bars = rows[4:]
        restored = pickle.loads(pickle.dumps(session))
        return await replay_history_batch(owner, run_id, workflow, second, ee, restored, final_chunk=True, **kwargs)

    monkeypatch.setattr(prepared._PreparedOwner, "_try_compute_fast_signals", signals)
    monkeypatch.setattr(prepared, "replay_history_batch", split_at_first_move)
    trace = NativeExecutionTrace("opening-range-test", timeframe="1m")
    with trace_scope(trace):
        result = run(args)
    moves = [event for event in trace.events if event["kind"] == "EE_DECISION"
             and event["facts"].get("ruleId") == "opening_range_protection.atr_trail"]
    if case == "invalid_open":
        assert not result["trades"] and not moves
        assert any(event["facts"].get("reason") == "strategy_entry_geometry_on_or_through_target"
                   for event in trace.events), trace.events[:12]
        return
    trade, = result["trades"]
    assert trade["entryPrice"] == flip(500.25)
    assert datetime.fromisoformat(trade["entryTime"]) == start + timedelta(minutes=1)
    if case == "old_stop":
        assert not moves
        assert trade["exitReason"] == "stop_loss"
    else:
        assert datetime.fromisoformat(moves[0]["eventTime"]) == start + timedelta(minutes=4)
        assert moves[0]["facts"]["price"] == flip(500.25)
        assert trade["exitReason"] == ("take_profit" if case == "fixed_target" else "stop_loss")
        assert trade["exitPrice"] == (flip(555.) if case == "fixed_target" else flip(510. - .25))
