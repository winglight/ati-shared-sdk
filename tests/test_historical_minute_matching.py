from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.historical_runtime import prepared
from ati_shared_sdk.common.historical_runtime.replay import replay_history_batch
from ati_shared_sdk.common.strategy_execution import StrategySessionClose
from test_prepared_historical_replay import fixture, run


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("outcome", ["target_first", "same_minute", "gap", "missing", "session_close"])
def test_closed_five_minute_signal_uses_real_minute_fills(monkeypatch, split, outcome):
    args = fixture()
    args["execution"]["strategyEntryGeometry"] = {
        "schemaVersion": "strategy-entry-geometry.v1", "invalidGeometryPolicy": "skip_before_fill",
        "matchingTimeframe": "1m",
    }
    args["workflow"]["runtimeSpecs"]["eeSpec"]["rules"] = [
        {"ruleId": "stop", "layer": "risk", "semantic": "hard_stop.reference_price", "enabled": True,
         "triggerParams": {"mode": "reference_price", "reference": "stop"}},
        {"ruleId": "target", "layer": "profit", "semantic": "take_profit.rr", "enabled": True,
         "triggerParams": {"mode": "risk_reward", "rr": 2}},
    ]
    first = datetime.fromisoformat(args["bars"][0]["timestamp"])
    matching_open = first + timedelta(minutes=5)
    args["bars"][1].update(open=100., high=112., low=95., close=109.)
    minute_bars = [
        {"timestamp": matching_open + timedelta(minutes=i), "symbol": "QQQ", "timeframe": "1m",
         "open": 101., "high": 102., "low": 100., "close": 101.}
        for i in range(5)
    ]
    if outcome == "target_first":
        minute_bars[1].update(high=108.)
        minute_bars[2].update(low=97.)
    elif outcome == "same_minute":
        minute_bars[1].update(high=108., low=97.)
    elif outcome == "gap":
        minute_bars[1].update(open=108., high=109., low=97.)
    elif outcome == "missing":
        minute_bars.pop(1)
        minute_bars[1].update(high=108.)
    else:
        minute_bars[2].update(close=102.)

    def signals(self, workflow, bars, request, market, **kwargs):
        return [
            {"action": "BUY", "intent": "OPEN", "symbol": "QQQ", "quantity": 1,
             "timestamp": first, "referenceLevels": {"stop": 98.}}
            if bar["timestamp"] == first else None for bar in bars
        ]

    async def replay(owner, run_id, workflow, market, ee, **kwargs):
        execution = owner.request.execution
        execution.flatten_at_end = False
        execution.strategySessionClose = StrategySessionClose(
            schemaVersion="strategy-session-close.v1", liquidationPricePolicy="deadline_bar_close",
            noEntryBeforeCloseMinutes=0, forceCloseBeforeCloseMinutes=0,
        )
        cutoff = matching_open + timedelta(minutes=3) if outcome == "session_close" else args["session"]["sessionClose"]
        execution.noOvernightSessionWindows = [{"symbol": "QQQ", "sessionOpen": first, "sessionClose": cutoff}]
        market = SimpleNamespace(**vars(market))
        market.bars_by_key = {("QQQ", "1m"): minute_bars}
        if not split:
            return await replay_history_batch(owner, run_id, workflow, market, ee, **kwargs)
        kwargs.pop("final_chunk", None)
        first_page = SimpleNamespace(**vars(market))
        first_page.primary_bars = market.primary_bars[:1]
        session = await replay_history_batch(owner, run_id, workflow, first_page, ee, final_chunk=False, **kwargs)
        assert session.position is None and session.pending_order is not None
        market.primary_bars = market.primary_bars[1:]
        return await replay_history_batch(owner, run_id, workflow, market, ee, session, final_chunk=True, **kwargs)

    monkeypatch.setattr(prepared._PreparedOwner, "_try_compute_fast_signals", signals)
    monkeypatch.setattr(prepared, "replay_history_batch", replay)
    if outcome == "missing":
        with pytest.raises(ValueError, match="minute_matching_missing_1m_bar"):
            run(args)
        return

    result = run(args)
    assert result["positionFlat"] and len(result["trades"]) == 1
    trade = result["trades"][0]
    assert trade["entryPrice"] == 101.
    assert datetime.fromisoformat(trade["entryTime"]) == matching_open
    price, reason, elapsed = {
        "target_first": (107., "take_profit", 2), "same_minute": (98., "stop_loss", 2),
        "gap": (108., "take_profit", 1), "session_close": (102., "no_overnight_positions", 3),
    }[outcome]
    assert trade["exitPrice"] == price and trade["exitReason"] == reason
    assert datetime.fromisoformat(trade["exitTime"]) == matching_open + timedelta(minutes=elapsed)
