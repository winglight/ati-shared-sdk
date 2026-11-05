"""Synthetic opt-in geometry: no trading data, brokers, or alternate fill engine."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.historical_runtime.entry_geometry import entry_geometry_rejection
from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
from ati_shared_sdk.common.order_lifecycle import create_pending_entry_order, advance_pending_entry_order
from test_historical_economics_parity import SharedOwner, START
from test_historical_reference_take_profit import spec

CONTRACT = {"schemaVersion": "strategy-entry-geometry.v1", "invalidGeometryPolicy": "skip_before_fill"}


def check(*, side="BUY", stop=98, target=102.125, raw=100, ticks=0, mutate=None, rules=None, symbol="MES"):
    execution = HistoricalExecutionConfig(strategyEntryGeometry=CONTRACT,
        slippageModel={"ticks": ticks, "tickSize": .25})
    signal = {"intent": "OPEN", "action": side, "symbol": symbol, "orderType": "MKT",
        "referenceLevels": {"stop": stop, "midpoint": target},
        "metadata": {"nextBarOpenContract": "exact_next_open.v1", "expectedNextBarOpenEpoch": START.timestamp()}}
    if mutate:
        mutate(signal)
    pending, _ = create_pending_entry_order(signal, order_spec={}, bar_index=0, timestamp=START-timedelta(minutes=5))
    bar = {"timestamp": START, "open": raw, "high": object(), "low": object(), "close": object()}
    return advance_pending_entry_order(pending, bar, bar_index=1,
        pre_fill_check=lambda p, b: entry_geometry_rejection(SharedOwner(), execution, p, b, rules or spec(), symbol=symbol))


@pytest.mark.parametrize("side,stop,target,raw,ticks,reason", [
    ("BUY", 98, 102, 102, 0, "target"), ("SELL", 102, 98, 98, 0, "target"),
    ("BUY", 98, 102, 103, 0, "target"), ("SELL", 102, 98, 97, 0, "target"),
    ("BUY", 98, 102, 101.75, 1, "target"), ("SELL", 102, 98, 98.25, 1, "target"),
    ("BUY", 98, 102, 98, 0, "stop"), ("SELL", 102, 98, 102, 0, "stop"),
    ("BUY", 98, 102, 97, 1, "stop"), ("SELL", 102, 98, 103, 1, "stop"),
    ("BUY", 98, 100.125, 100, 0, "target"), ("SELL", 102, 99.875, 100, 0, "target"),
])
def test_geometry_rejects_before_lifecycle_fill(side, stop, target, raw, ticks, reason):
    pending, event = check(side=side, stop=stop, target=target, raw=raw, ticks=ticks)
    assert pending.state == event.state == "REJECTED"
    assert event.type == "order.entry.rejected" and event.price is None
    assert event.reason == "strategy_entry_geometry_on_or_through_" + reason
    assert event.trace["entryPrice"] == raw + (ticks*.25 if side == "BUY" else -ticks*.25)


@pytest.mark.parametrize("side,stop,target", [("BUY",98,102.125),("SELL",102,97.875)])
def test_valid_geometry_ignores_execution_bar_extremes(side, stop, target):
    pending, event = check(side=side, stop=stop, target=target)
    assert pending.state == event.state == "FILLED" and event.price == 100


@pytest.mark.parametrize("value", [None, True, "98", {}, [], float("nan"), float("inf"), 10**400])
@pytest.mark.parametrize("field", ["stop", "midpoint"])
def test_malformed_references_are_rejected(value, field):
    pending, event = check(mutate=lambda s: s["referenceLevels"].update({field:value}))
    assert pending.state == "REJECTED" and event.reason == "strategy_entry_geometry_invalid_references"


@pytest.mark.parametrize("mutation,reason", [
    (lambda s:s.update(orderType="STP"), "requires_market_next_open"),
    (lambda s:s.update(orderType="garbage"), "requires_market_next_open"),
    (lambda s:s.update(side="SELL"), "conflicting_entry_side"),
    (lambda s:s.update(symbol="QQQ"), "conflicting_entry_symbol"),
    (lambda s:s.pop("referenceLevels"), "missing_references"),
    (lambda s:s.pop("metadata"), "requires_exact_next_open"),
    (lambda s:s.update(effectiveStopPrice=90), "conflicting_stop_reference"),
    (lambda s:s.update(orderType="LMT", entryPrice=100), "requires_market_next_open"),
])
def test_invalid_source_contract_is_inspectable(mutation, reason):
    pending,event=check(mutate=mutation)
    assert pending.state == "REJECTED" and event.reason == "strategy_entry_geometry_" + reason


def test_stop_offset_uses_frozen_reference_and_shared_tick_rounding():
    ee=spec()
    ee.strategy_ee_spec.layers.risk[0].params.update(tickSize=.25, offsetTicks=1)
    assert check(raw=97.75, rules=ee)[0].state == "REJECTED"
    assert check(raw=98, rules=ee)[0].state == "FILLED"


def test_typed_contract_and_legacy_serialization():
    assert "strategyEntryGeometry" not in HistoricalExecutionConfig().model_dump()
    assert HistoricalExecutionConfig(strategyEntryGeometry=CONTRACT).model_dump()["strategyEntryGeometry"] == CONTRACT
    for contract in ({}, {**CONTRACT,"invalidGeometryPolicy":"fill_then_close"}, {**CONTRACT,"unknown":True}):
        with pytest.raises(ValidationError):
            HistoricalExecutionConfig(strategyEntryGeometry=contract)
    with pytest.raises(ValidationError,match="requires next_bar_open"):
        HistoricalExecutionConfig(strategyEntryGeometry=CONTRACT,fillModel={"type":"bar_close"})


@pytest.mark.parametrize("mode", ["backtest", "simulation"])
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("reenter", [False, True])
def test_shared_replay_skips_without_fees_fills_or_entry_budget(monkeypatch, split, reenter, mode):
    from ati_shared_sdk.common.historical_runtime import prepared
    from ati_shared_sdk.common.historical_runtime.replay import replay_history_batch
    from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace, trace_scope
    from test_prepared_historical_replay import fixture, run

    args=fixture()
    args["execution"].update(strategyEntryGeometry=CONTRACT,
        commissionPerContract=.62, slippageModel={"type":"fixed_ticks","ticks":25,"tickSize":.01})
    args["workflow"]["runtimeSpecs"]["eeSpec"]["rules"]=[
        {"ruleId":"stop","layer":"risk","semantic":"hard_stop.reference_price","enabled":True,
         "triggerParams":{"mode":"reference_price","reference":"stop"}},
        {"ruleId":"target","layer":"profit","semantic":"take_profit.reference_price","enabled":True,
         "triggerParams":{"mode":"reference_price","reference":"midpoint"}}]
    for row in args["bars"]+args["warmup_bars"]:
        row.update(symbol="QQQ",open=100,high=100.5,low=99.5,close=100)
    first_time=args["bars"][0]["timestamp"]
    second_time=args["bars"][2]["timestamp"]
    def signals(self, workflow, bars, request, market, **kwargs):
        result=[]
        for bar in bars:
            stamp=bar["timestamp"]
            target=100.25 if stamp.isoformat()==first_time else 102
            result.append({"action":"BUY","intent":"OPEN","symbol":"QQQ","quantity":1,"orderType":"MKT",
                "timestamp":stamp,"referenceLevels":{"stop":98,"midpoint":target},
                "metadata":{"nextBarOpenContract":"exact_next_open.v1", "expectedNextBarOpenEpoch":(stamp+timedelta(minutes=5)).timestamp()}}
                if stamp.isoformat()==first_time or (reenter and stamp.isoformat()==second_time) else None)
        return result
    monkeypatch.setattr(prepared._PreparedOwner,"_try_compute_fast_signals",signals)
    sessions=[]
    async def capture(owner, run_id, workflow, market, ee, **kwargs):
        owner._historical_execution_mode = mode
        from ati_shared_sdk.common.strategy_execution import StrategyEntryCountLimit
        owner.request.execution.strategyEntryCountLimit=StrategyEntryCountLimit(
            schemaVersion="strategy-entry-count-limit.v1", maxFilledEntriesPerTradingDay=1, timezone="UTC")
        if split:
            kwargs.pop("final_chunk",None)
            first=SimpleNamespace(**vars(market));first.primary_bars=market.primary_bars[:2]
            session=await replay_history_batch(owner,run_id,workflow,first,ee,**kwargs,total_bars=len(market.primary_bars),final_chunk=False)
            assert session.position is None
            assert session.filled_entry_budget.counts()=={}
            assert session.filled_entry_budget.reserved_count()==0
            second=SimpleNamespace(**vars(market));second.primary_bars=market.primary_bars[2:]
            session=await replay_history_batch(owner,run_id,workflow,second,ee,session,**kwargs,total_bars=len(market.primary_bars),final_chunk=True)
        else:
            session=await replay_history_batch(owner,run_id,workflow,market,ee,**kwargs)
        sessions.append(session)
        return session
    monkeypatch.setattr(prepared,"replay_history_batch",capture)
    trace=NativeExecutionTrace("geometry-test")
    with trace_scope(trace):
        result=run(args)
    rejected=[e for e in trace.events if e["kind"]=="ORDER_TERMINAL" and e["facts"].get("lifecycleState")=="REJECTED"]
    assert len(rejected)==1
    assert rejected[0]["facts"]["appliedEntry"] is False
    assert rejected[0]["facts"]["reason"]=="strategy_entry_geometry_on_or_through_target"
    rejected_id=rejected[0]["facts"]["orderId"]
    assert not any(e["kind"]=="FILL" and e["facts"]["orderId"]==rejected_id for e in trace.events)
    assert sessions[0].filled_entry_budget.reserved_count()==0
    assert sum(sessions[0].filled_entry_budget.counts().values())==int(reenter)
    assert len(result["trades"])==int(reenter)
    if not reenter:
        assert result["roundCount"]==0
        assert sessions[0].cash==100000


def test_simulation_model_preserves_typed_opt_in_and_absence():
    from ati_shared_sdk.common.ml_canonical_contracts import StudioSimulationExecutionConfig
    assert "strategyEntryGeometry" not in StudioSimulationExecutionConfig().model_dump()
    model=StudioSimulationExecutionConfig(strategyEntryGeometry=CONTRACT)
    assert model.model_dump()["strategyEntryGeometry"]==CONTRACT
    with pytest.raises(ValidationError,match="requires next_bar_open"):
        StudioSimulationExecutionConfig(strategyEntryGeometry=CONTRACT,fillModel="bar_close")
    with pytest.raises(ValidationError):
        StudioSimulationExecutionConfig(strategyEntryGeometry={**CONTRACT,"other":1})


def test_zero_stop_is_rejected_before_owner_truthiness_fallback():
    assert check(stop=0)[1].reason=="strategy_entry_geometry_unusable_zero_stop"
    assert check(stop=.1)[1].reason=="strategy_entry_geometry_unusable_zero_stop"


@pytest.mark.parametrize("raw", [None, True, "100", float("nan"), float("inf"), 10**400])
def test_invalid_open_is_rejected_without_close_fallback(raw):
    assert check(raw=raw)[1].reason=="strategy_entry_geometry_invalid_open"


def test_shared_shape_validation_accepts_source_and_rejects_competing_rules():
    from ati_shared_sdk.common.strategy_execution import validate_strategy_entry_geometry_ee
    from ati_shared_sdk.common.schemas.strategy_spec import EERuleSpec
    source={"rules":[
        {"layer":"risk","semantic":"hard_stop.reference_price","enabled":True,
         "triggerParams":{"reference":"structureExtreme","offsetTicks":1,"tickSize":.25}},
        {"layer":"profit","semantic":"take_profit.reference_price","enabled":True,
         "triggerParams":{"reference":"structureTarget"}}]}
    assert len(validate_strategy_entry_geometry_ee(source))==2
    for malformed in (None,[],{},"",False):
        ee=spec();ee.strategy_ee_spec.layers.profit[0].params['reference']=malformed
        assert check(rules=ee)[1].reason=="strategy_entry_geometry_invalid_reference_name"
    ee=spec();ee.strategy_ee_spec.layers.risk.append(EERuleSpec(
        ruleId="other",layer="risk",type="hard_stop",params={"mode":"fixed_points","value":1}))
    assert check(rules=ee)[1].reason=="strategy_entry_geometry_competing_rules"
    ee=spec();ee.strategy_ee_spec.layers.state.append(EERuleSpec(
        ruleId="state",layer="state",type="maxHolding",params={"maxHoldingBars":1}))
    assert check(rules=ee)[1].reason=="strategy_entry_geometry_competing_rules"


@pytest.mark.parametrize("name", ["structureTarget","ibTarget"])
@pytest.mark.parametrize("side,raw,reference,expected", [("BUY",99,98,"FILLED"),("SELL",101,102,"FILLED"),
    ("BUY",97.75,98,"REJECTED"),("SELL",102.25,102,"REJECTED")])
def test_mnq_a_b_reference_shapes(name,side,raw,reference,expected):
    ee=spec();ee.strategy_ee_spec.layers.risk[0].params.update(reference="structureExtreme",offsetTicks=1,tickSize=.25)
    ee.strategy_ee_spec.layers.profit[0].params.update(reference=name,orderType="limit")
    target=105 if side=="BUY" else 95
    pending,event=check(symbol="MNQ",side=side,raw=raw,rules=ee,
        mutate=lambda s:s.update(referenceLevels={"structureExtreme":reference,name:target}))
    assert pending.state==expected


@pytest.mark.parametrize("page_size", [1, 50])
def test_mnq_portfolio_releases_rejected_slot_and_freezes_source_refs(page_size):
    import asyncio
    import json
    from datetime import datetime
    from ati_shared_sdk.common.historical_runtime.runner import HistoricalReplayRunner
    from test_historical_entry_capacity import spec as capacity_spec
    from test_prepared_historical_replay import fixture

    data=json.loads(json.dumps(fixture("none")).replace("QQQ","MNQ"))
    workflow=data["workflow"]
    workflow["executionProfile"]["symbol"]="MNQ"
    for node in workflow["nodes"]:
        if node["type"]=="source.market_bars":
            node["config"]["symbol"]="MNQ"
    workflow["runtimeSpecs"]["eeSpec"]["rules"]=[
        {"ruleId":"stop","layer":"risk","semantic":"hard_stop.reference_price","enabled":True,
         "triggerParams":{"mode":"reference_price","reference":"structureExtreme","offsetTicks":1,"tickSize":.25}},
        {"ruleId":"target","layer":"profit","semantic":"take_profit.reference_price","enabled":True,
         "triggerParams":{"mode":"reference_price","reference":"structureTarget","orderType":"limit"}}]
    bars=[dict(b,open=100,high=100,low=100,close=100) for b in data["bars"][:6]]
    start=datetime.fromisoformat(bars[0]["timestamp"])
    signals=[{"timestamp":bars[i]["timestamp"],"action":"BUY","intent":"OPEN","side":"BUY",
        "symbol":"MNQ","quantity":1,"orderType":"MKT","producerNodeId":f"p{i}",
        "referenceLevels":{"structureExtreme":98,"structureTarget":target},
        "metadata":{"nextBarOpenContract":"exact_next_open.v1","expectedNextBarOpenEpoch":
            (datetime.fromisoformat(bars[i]["timestamp"])+timedelta(minutes=5)).timestamp()}}
        for i,target in [(0,100.25),(2,105)]]
    snapshots=[]
    def observe(bar,state):
        snapshots.append(state)
        # Mutation after submission cannot rewrite the first order's frozen target.
        if len(snapshots)==1:
            signals[0]["referenceLevels"]["structureTarget"]=105
    runner=HistoricalReplayRunner(run_id="geometry-portfolio",workflow=workflow,
        execution={"strategyEntryGeometry":CONTRACT,"entryCapacitySpec":capacity_spec(1).model_dump(by_alias=True),
            "slippageModel":{"ticks":1,"tickSize":.25},"commissionPerContract":.6},
        start=start,end=start+timedelta(minutes=30),signals=signals,step_observer=observe)
    result=asyncio.run(runner.run([bars[i:i+page_size] for i in range(0,len(bars),page_size)],total_bars=len(bars)))
    assert snapshots[1]["occupiedEntries"]==0
    assert snapshots[1]["positions"]==[]
    assert snapshots[1]["cash"]==100000
    assert snapshots[1]["dailyEntryCounts"]=={}
    assert snapshots[1]["commission"]==0
    assert result["orderEvents"][0]["historicalExecution"]["state"]=="REJECTED"
    assert result["orderEvents"][0]["historicalExecution"]["reason"]=="strategy_entry_geometry_on_or_through_target"
    assert len(result["tradeEvents"])==1
    assert datetime.fromisoformat(result["tradeEvents"][0]["entryTime"])==datetime.fromisoformat(bars[3]["timestamp"])
    assert result["tradeEvents"][0]["commission"]==pytest.approx(1.2)
    assert sum(snapshots[-1]["dailyEntryCounts"].values())==1


def test_prepared_and_local_ingress_validate_opt_in_shape(tmp_path):
    from ati_shared_sdk.common.historical_runtime import prepared, local_cli
    from test_prepared_historical_replay import fixture
    data=fixture()
    data["workflow"]["workflowConfig"].update(stateful=False,evaluationMode="vectorized")
    data["execution"]["slippageModel"]={"type":"fixed_ticks","ticks":1,"tickSize":.01}
    data["workflow"]["runtimeSpecs"]["eeSpec"]["rules"]=[
        {"ruleId":"stop","layer":"risk","semantic":"hard_stop.reference_price","enabled":True,
         "triggerParams":{"mode":"reference_price","reference":"structureExtreme","offsetTicks":1,"tickSize":.01}},
        {"ruleId":"target","layer":"profit","semantic":"take_profit.reference_price","enabled":True,
         "triggerParams":{"mode":"reference_price","reference":"structureTarget","orderType":"limit"}}]
    data["execution"]["strategyEntryGeometry"]=CONTRACT
    assert prepared.capability(data["workflow"],data["execution"])["available"]
    local_cli.validate(data["workflow"],data["execution"],data["instrument"],"QQQ","5m")
    data["workflow"]["runtimeSpecs"]["eeSpec"]["rules"].pop()
    assert not prepared.capability(data["workflow"],data["execution"])["available"]
    with pytest.raises(ValueError,match="strategy_entry_geometry_requires_unique_reference_rules"):
        local_cli.validate(data["workflow"],data["execution"],data["instrument"],"QQQ","5m")


def test_duplicate_terminal_observation_does_not_become_fill():
    pending,event=check(target=100.25,ticks=1)
    assert pending.state=="REJECTED"
    again,event=advance_pending_entry_order(pending,{"timestamp":START+timedelta(minutes=5),"open":99},bar_index=2)
    assert again.state=="REJECTED" and event is None


def test_disabled_ee_and_shadowing_disabled_stop_fail_closed():
    ee=spec();ee.enabled=False
    assert check(rules=ee)[1].reason=="strategy_entry_geometry_disabled_ee"
    ee=spec()
    disabled=ee.strategy_ee_spec.layers.risk[0].model_copy(deep=True)
    disabled.enabled=False
    disabled.params["reference"]="bad"
    ee.strategy_ee_spec.layers.risk.insert(0,disabled)
    assert check(rules=ee,mutate=lambda s:s["referenceLevels"].update(bad=10**400))[1].reason=="strategy_entry_geometry_conflicting_stop_reference"
