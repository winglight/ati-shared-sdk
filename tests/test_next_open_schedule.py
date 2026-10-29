"""Regression for the BBE72 April 29 maintenance-boundary exit failure."""
from copy import deepcopy
from datetime import datetime
import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.next_open_schedule import StrategyNextOpenSchedule
from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
from ati_shared_sdk.common.order_lifecycle import (
    PendingExitOrder, create_pending_exit_order, advance_pending_exit_order,
    create_pending_entry_order, advance_pending_entry_order,
)

def epoch(stamp): return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()

def contract():
    return dict(schemaVersion="strategy-next-open-schedule.v1", scheduleId="MNQ-2025-04-29-maintenance",
        startTime="2025-04-29T00:00:00Z", endTime="2025-04-30T00:00:00Z", symbols=["MNQ"],
        closures=[dict(symbol="MNQ", startTime="2025-04-29T21:00:00Z", endTime="2025-04-29T22:00:00Z",
            evidenceRef="https://www.cmegroup.com/trading/equity-index/files/cme-micro-e-mini-futures-fact-card.pdf")])

def signal(expected="2025-04-29T21:00:00Z"):
    return dict(symbol="MNQ", action="SELL", quantity=1., metadata=dict(
        nextBarOpenContract="exact_next_open.v1", expectedNextBarOpenEpoch=epoch(expected)))

def exit_order(schedule=None, expected="2025-04-29T21:00:00Z"):
    return create_pending_exit_order(dict(symbol="MNQ", side="LONG", quantity=1.,
        ownerRouteKey="original-lot", entryRouteEpisodeId="episode"), signal(expected),
        order_spec={"orderType":"MKT"}, bar_index=22721, timestamp="2025-04-29T21:00:00Z",
        next_open_schedule=schedule)[0]

def bar(stamp, price=19595.):
    return dict(timestamp=stamp, open=price, high=price+1, low=price-1, close=price+.5)

def test_original_failure_and_new_explicit_contract_at_actual_boundary():
    with pytest.raises(ValueError, match="exact_next_bar_open_exit_unavailable"):
        advance_pending_exit_order(exit_order(), bar("2025-04-29T22:00:00Z"), bar_index=22722)
    schedule=StrategyNextOpenSchedule.model_validate(contract())
    order=exit_order(schedule)
    binding=order.signal["metadata"]["nextOpenScheduleBinding"]
    assert binding["originalExpectedEpoch"]==epoch("2025-04-29T21:00:00Z")
    assert binding["resolvedExpectedEpoch"]==epoch("2025-04-29T22:00:00Z")
    assert binding["scheduleHash"]==schedule.digest
    # Checkpoint round-trip retains ownership and the resolved execution clock.
    order=PendingExitOrder.model_validate_json(order.model_dump_json())
    order,event=advance_pending_exit_order(order,bar("2025-04-29T21:55:00Z"),bar_index=22722)
    assert event is None and order.remaining_quantity==1
    order,event=advance_pending_exit_order(order,bar("2025-04-29T22:00:00Z"),bar_index=22723)
    assert event.state=="FILLED" and event.price==19595.
    assert order.owner_route_key=="original-lot" and order.entry_route_episode_id=="episode"

def test_missing_scheduled_reopen_and_unlisted_data_gap_still_fail_closed():
    schedule=StrategyNextOpenSchedule.model_validate(contract())
    for order,stamp in ((exit_order(schedule),"2025-04-29T22:05:00Z"),
                        (exit_order(schedule,"2025-04-29T22:05:00Z"),"2025-04-29T22:10:00Z")):
        with pytest.raises(ValueError,match="exact_next_bar_open_exit_unavailable"):
            advance_pending_exit_order(order,bar(stamp),bar_index=22722)
        assert order.remaining_quantity==1

def test_entries_use_same_frozen_clock_without_mutating_source_signal():
    schedule=StrategyNextOpenSchedule.model_validate(contract())
    source=signal(); source["action"]="BUY"; before=deepcopy(source)
    order,_=create_pending_entry_order(source,order_spec={"orderType":"MKT"},bar_index=0,
        timestamp="2025-04-29T20:55:00Z",next_open_schedule=schedule)
    assert source==before
    _,event=advance_pending_entry_order(order,bar("2025-04-29T22:00:00Z"),bar_index=1)
    assert event.state=="FILLED" and event.price==19595.

@pytest.mark.parametrize("change",[
    {"startTime":"2025-04-29T00:00:00"}, {"symbols":["OTHER"]},
    {"closures":[{**contract()["closures"][0],"endTime":"2025-04-29T20:00:00Z"}]},
    {"closures":contract()["closures"]*2}, {"accountRisk":100},
])
def test_malformed_or_overlapping_schedule_is_rejected(change):
    with pytest.raises(ValidationError): StrategyNextOpenSchedule.model_validate({**contract(),**change})

def test_outside_scope_and_inside_closure_are_not_guessed():
    schedule=StrategyNextOpenSchedule.model_validate(contract())
    for expected,match in (("2025-04-29T21:05:00Z","inside scheduled closure"),
                           ("2025-04-30T21:00:00Z","outside frozen schedule")):
        with pytest.raises(ValueError,match=match): exit_order(schedule,expected)

def test_legacy_serialization_and_optimized_replay_do_not_silently_change():
    assert "strategyNextOpenSchedule" not in HistoricalExecutionConfig().model_dump(by_alias=True)
    with pytest.raises(ValueError,match="requires next_bar_open"):
        HistoricalExecutionConfig(strategyNextOpenSchedule=contract(),fillModel={"type":"bar_close"})
    from ati_shared_sdk.common.historical_runtime import prepared
    from test_prepared_historical_replay import fixture
    args=fixture(); args["execution"]["strategyNextOpenSchedule"]=contract()
    assert not prepared.capability(args["workflow"],args["execution"])["available"]

@pytest.mark.parametrize("split",[False,True])
@pytest.mark.parametrize("scheduled",[False,True])
def test_real_shared_replay_reverse_exit_across_maintenance(split,scheduled):
    import asyncio
    import json
    from datetime import timedelta
    from ati_shared_sdk.common.historical_runtime.runner import HistoricalReplayRunner
    from test_prepared_historical_replay import fixture
    args=fixture("reverse")
    workflow=json.loads(json.dumps(args["workflow"]).replace("QQQ","MNQ"))
    workflow["workflowConfig"].update(stateful=False,evaluationMode="vectorized")
    stamps=["2025-04-29T20:40:00Z","2025-04-29T20:45:00Z","2025-04-29T20:50:00Z",
            "2025-04-29T20:55:00Z","2025-04-29T22:00:00Z","2025-04-29T22:05:00Z"]
    rows=[dict(timestamp=stamp,symbol="MNQ",timeframe="5m",is_closed=True,
        open=19600. if i<4 else 19595.,high=19602.,low=19590.,close=19600.,volume=100.)
        for i,stamp in enumerate(stamps)]
    signals=[]
    for index,action in ((0,"BUY"),(3,"SELL")):
        stamp=datetime.fromisoformat(stamps[index].replace("Z","+00:00"))
        signals.append(dict(symbol="MNQ",timestamp=stamp,action=action,intent="OPEN",quantity=1.,
            metadata=dict(nextBarOpenContract="exact_next_open.v1",
                expectedNextBarOpenEpoch=(stamp+timedelta(minutes=5)).timestamp())))
    execution={**args["execution"],"slippageModel":{"type":"fixed_ticks","ticks":1,"tickSize":.25}}
    if scheduled: execution["strategyNextOpenSchedule"]=contract()
    runner=HistoricalReplayRunner(run_id="boundary-regression",workflow=workflow,execution=execution,
        start=datetime.fromisoformat(stamps[0].replace("Z","+00:00")),
        end=datetime.fromisoformat("2025-04-29T22:10:00+00:00"),signals=signals)
    batches=[rows[:4],rows[4:]] if split else [rows]
    if not scheduled:
        with pytest.raises(ValueError,match="exact_next_bar_open_exit_unavailable"):
            asyncio.run(runner.run(batches,total_bars=6))
        return
    result=asyncio.run(runner.run(batches,total_bars=6))
    assert result["processedBars"]==6 and result["causalEvidence"]["status"]=="PASS"
    assert len(result["tradeEvents"])==1
    trade=result["tradeEvents"][0]
    assert epoch(trade["entryTime"])==epoch(stamps[1])
    assert epoch(trade["exitTime"])==epoch(stamps[4])
    assert trade["exitPrice"]==19594.75 and trade["quantity"]==1
    assert trade["commission"]>0 and trade["pnl"]<0
