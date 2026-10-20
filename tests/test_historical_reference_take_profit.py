"""Fixed-reference protection uses the shared fill, cost, and replay owners.

Synthetic MES fixtures certify mechanics only, not a research result or fee profile.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec
from test_historical_economics_parity import SharedOwner, START, state


def spec():
    return ExitEngineSpec.model_validate({
        "schemaVersion": "ee.v2", "strategyEESpec": {"layers": {
            "risk": [{"ruleId": "stop", "layer": "risk", "type": "hard_stop",
                      "params": {"mode": "reference_price", "reference": "stop"}}],
            "profit": [{"ruleId": "target", "layer": "profit", "type": "take_profit",
                        "params": {"mode": "reference_price", "reference": "midpoint"}}],
        }}})


def enter(*, side="BUY", target=102.125, stop=None, ticks=0, fill_model="next_bar_open", fill=100):
    owner = SharedOwner()
    s = state(defaultQuantity=4, commissionPerContract=0.62,
              fillModel={"type": fill_model},
              slippageModel={"type": "fixed_ticks", "ticks": ticks, "tickSize": 0.25})
    s.request.symbols = ["MES"]
    signal = {"action": side, "intent": "OPEN", "symbol": "MES", "quantity": 4,
              "timestamp": START.isoformat(), "referenceLevels": {
                  "midpoint": target, "stop": stop if stop is not None else (98 if side == "BUY" else 102)}}
    bar = {"timestamp": START, "open": fill, "high": 110, "low": 90, "close": fill}
    position, cash = owner._apply_signal(state=s, signal=signal, bar=bar, bar_index=0,
        fill_price=fill, cash=100000, position=None, ee_spec=spec(), ee_atr=None, point_value=5)
    return owner, s, signal, bar, position, cash


def close(owner, s, bar, position, cash):
    return owner._close_if_stop_or_target_hit(
        state=s, position=position, bar=bar, cash=cash, point_value=5)


@pytest.mark.parametrize("side,target,expected", [("BUY", 102.125, 102), ("SELL", 97.875, 98)])
def test_reference_binding_is_frozen_and_tick_conservative(side, target, expected):
    owner, s, signal, bar, position, cash = enter(side=side, target=target)
    assert position.take_profit == expected
    assert position.ee_context.risk.initial_take_profit_price == target
    signal["referenceLevels"]["midpoint"] = 999
    owner._initialize_exit_targets(position, spec(), None)
    assert position.take_profit == expected
    assert position.ee_context.risk.initial_take_profit_price == target
    # Model serialization used by adapters must carry the frozen original.
    restored = type(position.ee_context).model_validate(position.ee_context.model_dump(by_alias=True))
    assert restored.risk.initial_take_profit_price == target


@pytest.mark.parametrize("side,target", [("BUY", 100.25), ("SELL", 99.75)])
@pytest.mark.parametrize("fill_model", ["next_bar_open", "bar_close"])
def test_slipped_fill_crosses_target_keeps_both_fills_and_costs(side, target, fill_model):
    owner, s, signal, bar, position, cash = enter(side=side, target=target, ticks=1, fill_model=fill_model)
    assert position is not None and "entryProtectionExit" in position.entry_order
    actual_entry = position.entry_price
    entry_time = position.entry_time
    position, cash = close(owner, s, bar, position, cash)
    assert position is None
    trade = s.trades[0]
    assert trade.entry_price == actual_entry == target
    assert trade.exit_price == 100
    assert trade.entry_time == trade.exit_time == entry_time
    assert trade.holding_seconds == 0
    assert trade.grossPnl == -5
    assert trade.commission == pytest.approx(4.96)
    assert trade.pnl == pytest.approx(-9.96)
    assert cash == pytest.approx(99990.04)
    assert trade.exit_reason == "invalid_reference_take_profit"
    assert trade.slippageEvidence["entryPriceImpact"] == .25
    assert trade.slippageEvidence["exitPriceImpact"] == .25


@pytest.mark.parametrize("target", [None, True, "102", "bad", float("nan"), float("inf"), {}, []])
def test_bad_reference_never_falls_back_or_erases_fill(target):
    owner, s, signal, bar, position, cash = enter(target=target)
    assert position is not None
    position, cash = close(owner, s, bar, position, cash)
    assert position is None and len(s.trades) == 1
    assert s.trades[0].exit_reason == "required_reference_take_profit_missing"
    assert s.trades[0].pnl == pytest.approx(-4.96)


@pytest.mark.parametrize("side,stop,target,raw", [("BUY", 98, 102, 97), ("SELL", 102, 98, 103)])
def test_gap_through_stop_preserves_fill_and_immediately_exits(side, stop, target, raw):
    owner, s, signal, bar, position, cash = enter(side=side, stop=stop, target=target, fill=raw, ticks=1)
    assert position is not None and "entryProtectionExit" in position.entry_order
    position, cash = close(owner, s, bar, position, cash)
    assert position is None
    assert s.trades[0].exit_reason == "invalid_reference_stop"
    assert s.trades[0].pnl == pytest.approx(-9.96)


@pytest.mark.parametrize("side,target,expected_stop", [("BUY", 102.125, 98), ("SELL", 97.875, 102)])
def test_next_open_same_bar_both_levels_stop_first(side, target, expected_stop):
    owner, s, signal, bar, position, cash = enter(side=side, target=target)
    position, cash = close(owner, s, bar, position, cash)
    assert position is None
    assert s.trades[0].exit_reason == "stop_loss"
    assert s.trades[0].exit_price == expected_stop


@pytest.mark.parametrize("side,target", [("BUY", 102.125), ("SELL", 97.875)])
def test_bar_close_entry_cannot_exit_on_preentry_high_low(side, target):
    owner, s, signal, bar, position, cash = enter(side=side, target=target, fill_model="bar_close")
    original = position
    position, cash = close(owner, s, bar, position, cash)
    assert position is original and not s.trades
    later = {**bar, "timestamp": START + timedelta(minutes=5)}
    position, cash = close(owner, s, later, position, cash)
    assert position is None and s.trades[0].exit_reason == "stop_loss"


@pytest.mark.parametrize("side,target,gap,exit_price", [("BUY",102.125,103,102.75), ("SELL",97.875,97,97.25)])
def test_subsequent_target_gap_uses_shared_limit_and_cost_accounting(side, target, gap, exit_price):
    owner, s, signal, bar, position, cash = enter(side=side, target=target, ticks=1)
    later = {"timestamp": START + timedelta(minutes=5), "open": gap, "high": gap+.5, "low": gap-.5, "close": gap}
    position, cash = close(owner, s, later, position, cash)
    assert position is None
    assert s.trades[0].exit_reason == "take_profit"
    assert s.trades[0].exit_price == exit_price
    assert s.trades[0].commission == pytest.approx(4.96)


@pytest.mark.parametrize("at_close", [False, True])
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("target,exit_reason", [(100.25,"invalid_reference_take_profit"), (102.125,"take_profit")])
def test_full_shared_replay_counts_fills_and_preserves_targets_across_chunks(monkeypatch, split, target, exit_reason, at_close):
    """Inject a frozen signal fixture, not an alternative execution algorithm."""
    from ati_shared_sdk.common.historical_runtime import prepared
    from ati_shared_sdk.common.historical_runtime.replay import replay_history_batch
    from test_prepared_historical_replay import fixture, run

    args = fixture()
    args["execution"].update(defaultQuantity=4, commissionPerContract=.62,
        slippageModel={"type":"fixed_ticks", "ticks":25, "tickSize":.01})
    args["workflow"]["runtimeSpecs"]["eeSpec"]["rules"] = [
        {"ruleId":"stop", "layer":"risk", "semantic":"hard_stop.reference_price", "enabled":True,
         "triggerParams":{"mode":"reference_price", "reference":"stop"}},
        {"ruleId":"target", "layer":"profit", "semantic":"take_profit.reference_price", "enabled":True,
         "triggerParams":{"mode":"reference_price", "reference":"midpoint"}},
    ]
    for row in args["bars"] + args["warmup_bars"]:
        row.update(symbol="QQQ", open=100, high=100.5, low=99.5, close=100)
    args["bars"][3].update(open=103, high=103.5, low=102.5, close=103)
    first_time = args["bars"][0]["timestamp"]
    if at_close:
        args["bars"][0].update(low=1, high=110)  # Entire range precedes close fill.
    from ati_shared_sdk.common.historical_runtime import replay
    original_observe = replay.historical_position_equity_observation
    observed_entry_ranges = []
    def observe(**kwargs):
        bar = kwargs["bar"]
        if at_close and bar["timestamp"].isoformat() == args["bars"][0]["timestamp"]:
            observed_entry_ranges.append((bar["low"], bar["high"]))
            assert bar["low"] == bar["high"] == bar["close"] == 100
        return original_observe(**kwargs)
    monkeypatch.setattr(replay, "historical_position_equity_observation", observe)

    def frozen_signals(self, workflow, bars, request, market, **kwargs):
        return [{"action":"BUY", "intent":"OPEN", "symbol":"QQQ", "quantity":4, "entryPrice":100,
                 "timestamp":bar["timestamp"], "referenceLevels":{"stop":98, "midpoint":target}}
                if bar["timestamp"].isoformat() == first_time else None for bar in bars]
    monkeypatch.setattr(prepared._PreparedOwner, "_try_compute_fast_signals", frozen_signals)
    observations = []

    async def capture(owner, run_id, workflow, market, ee, *, final_chunk=True, **kwargs):
        # Prepared report admits next-open only. Exercise the shared replay
        # adapter's bar-close mode directly after prepared ingress validation.
        if at_close:
            owner.request.execution.fill_model.type = "bar_close"
        native_risk = owner._effective_risk_spec
        def with_account_floor(workflow, request):
            risk = native_risk(workflow, request)
            risk.setdefault("rules", {}).setdefault("account", []).append({
                "ruleId":"test-floor", "type":"equity_floor", "enabled":True,
                "params":{"amount":100},
            })
            return risk
        owner._effective_risk_spec = with_account_floor
        if split:
            # Cut while the valid target position is open, then continue the
            # same authoritative session; no reseeding from a later signal.
            first = SimpleNamespace(**vars(market))
            first.primary_bars = market.primary_bars[:2]
            session = await replay_history_batch(owner, run_id, workflow, first, ee,
                **kwargs, total_bars=len(market.primary_bars), final_chunk=False)
            if target > 101:
                assert session.position.ee_context.risk.initial_take_profit_price == target
            second = SimpleNamespace(**vars(market))
            second.primary_bars = market.primary_bars[2:]
            session = await replay_history_batch(owner, run_id, workflow, second, ee,
                session, **kwargs, total_bars=len(market.primary_bars), final_chunk=True)
        else:
            session = await replay_history_batch(owner, run_id, workflow, market, ee, final_chunk=final_chunk, **kwargs)
        observations.append(session)
        return session
    monkeypatch.setattr(prepared, "replay_history_batch", capture)
    result = run(args)
    assert result["roundCount"] == result["closedLotCount"] == 1
    assert not result["accountRiskTransitions"]
    trade = result["trades"][0]
    assert trade["exitReason"] == exit_reason
    assert trade["quantity"] == trade["filledEntryQuantity"] == 4
    assert sum(observations[0].filled_entry_budget.counts().values()) == 1
    assert trade["commission"] == pytest.approx(4.96)
    if target < 101:
        assert trade["pnl"] == pytest.approx(-5.96)
        assert trade["entryTime"] == trade["exitTime"]
    else:
        assert trade["exitPrice"] == 102.75
        assert trade["slippageEvidence"]["executableOrderPrice"] == 102.12
        if at_close:
            assert observed_entry_ranges


@pytest.mark.parametrize("mode", ["disabled", "legacy_rr"])
def test_reference_addition_does_not_change_legacy_wrong_side_stop_rejection(mode):
    ee = spec()
    rule = ee.strategy_ee_spec.layers.profit[0]
    if mode == "disabled":
        rule.enabled = False
    else:
        rule.params = {"mode":"rr", "rr":2}
    owner = SharedOwner()
    s = state()
    result = owner._apply_signal(state=s,
        signal={"action":"BUY", "quantity":4, "referenceLevels":{"stop":101, "midpoint":99}},
        bar={"timestamp":START}, bar_index=0, fill_price=100, cash=100000,
        position=None, ee_spec=ee, ee_atr=None, point_value=1)
    assert result == (None, 100000)
    assert not s.trades and not s.markers
