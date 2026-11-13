"""Certified matching pauses change availability, not session/equity identity."""
from copy import deepcopy
from datetime import timedelta
import hashlib
import json
import pickle
from types import SimpleNamespace

import pytest
from test_historical_session_equity import stamp, tracker, observe
from ati_shared_sdk.common.historical_runtime.bar_coverage import (
    BAR_COVERAGE_POLICY, evaluate_bar_coverage, missing_bar_ranges, validate_session_bar_coverage,
)
from ati_shared_sdk.common.historical_runtime.session_equity import eligible_session_manifest, session_manifest_hash
from ati_shared_sdk.common.market_data.session_grid import session_bar_starts
from ati_shared_sdk.common.session_risk import SessionCalendar, session_entry_time, historical_session_liquidation
from ati_shared_sdk.common.risk_runtime import no_overnight_positions_state

STEP = timedelta(minutes=5)
ROW = dict(date="2019-05-07", startTime="2019-05-06T22:00:00Z", endTime="2019-05-07T21:00:00Z",
           sessionOpen="2019-05-06T22:00:00Z", sessionClose="2019-05-07T21:00:00Z",
           matchingIntervals=[
               dict(startTime="2019-05-06T22:00:00Z", endTime="2019-05-07T20:15:00Z"),
               dict(startTime="2019-05-07T20:30:00Z", endTime="2019-05-07T21:00:00Z"),
           ])


def bar(time):
    return dict(timestamp=time, end=time + STEP, open=100, close=100)


def test_manifest_preserves_pauses_and_legacy_bytes():
    plain = {k:v for k,v in ROW.items() if k != "matchingIntervals"}
    one = {**plain, "matchingIntervals": [dict(startTime=ROW["sessionOpen"], endTime=ROW["sessionClose"])]}
    for row in (plain, one):
        actual = eligible_session_manifest([row], ROW["startTime"], ROW["endTime"])
        assert actual == [plain]
        assert session_manifest_hash(actual) == hashlib.sha256(
            json.dumps([plain],sort_keys=True,separators=(",",":")).encode()).hexdigest()
    paused = eligible_session_manifest([ROW], ROW["startTime"], ROW["endTime"])
    assert paused == [ROW]
    assert session_manifest_hash(paused) != session_manifest_hash([plain])
    changed = deepcopy(ROW)
    changed["matchingIntervals"][0]["endTime"] = "2019-05-07T20:10:00Z"
    assert session_manifest_hash([changed]) != session_manifest_hash(paused)


@pytest.mark.parametrize("policy", [None, BAR_COVERAGE_POLICY])
@pytest.mark.parametrize("checkpoint", [False, True])
def test_pause_has_one_equity_day_and_survives_checkpoint(policy, checkpoint):
    subject = tracker([ROW], coverage_policy=policy)
    grid = session_bar_starts(ROW, STEP)
    assert len(grid) == 273
    before_pause = stamp("2019-05-07T20:10:00Z")
    for i, time in enumerate(grid):
        before, after = i > 0, i != len(grid)-1
        trades = () if after else (SimpleNamespace(entry_time=grid[0],exit_time=stamp(ROW["sessionClose"]),pnl=0),)
        observe(subject, bar(time), before=before, after=after, trades=trades)
        if time == before_pause:
            assert subject.observations == {}  # not an economic close
            assert subject.last_exposure
            if checkpoint:
                subject = pickle.loads(pickle.dumps(subject))
    rows, contract = subject.finalize(ending_equity=100000, trade_count=1)
    assert len(rows) == 1 and rows[0]["observedBarCount"] == 273
    assert rows[0]["sessionId"] == ROW["date"]
    assert rows[0]["observationTime"] == ROW["sessionClose"]
    assert contract["sessionGridSchemaVersion"] == "session-matching-interval-grid.v1"
    assert contract["manifestHash"] == session_manifest_hash([ROW])
    if policy:
        assert contract["replayBarCoverage"]["expectedBars"] == 273
        assert contract["replayBarCoverage"]["missingBars"] == 0


@pytest.mark.parametrize("time", ["2019-05-07T20:15:00Z", "2019-05-07T20:20:00Z", "2019-05-07T20:25:00Z"])
@pytest.mark.parametrize("policy", [None, BAR_COVERAGE_POLICY])
def test_pause_bars_fail_instead_of_becoming_outside_context(time, policy):
    with pytest.raises(ValueError, match="matching pause"):
        observe(tracker([ROW], coverage_policy=policy), bar(stamp(time)))


def test_missing_ranges_do_not_bridge_pause_and_reconcile_independently():
    grid = session_bar_starts(ROW, STEP)
    missing = {stamp("2019-05-07T20:10:00Z"),stamp("2019-05-07T20:30:00Z")}
    ranges = missing_bar_ranges(grid,set(grid)-missing,step=STEP,session_close=stamp(ROW["sessionClose"]))
    assert ranges == [
        dict(startTime="2019-05-07T20:10:00Z",endTime="2019-05-07T20:15:00Z",missingBars=1),
        dict(startTime="2019-05-07T20:30:00Z",endTime="2019-05-07T20:35:00Z",missingBars=1),
    ]
    evidence = {**evaluate_bar_coverage(expected_bars=273,observed_bars=271),"missingBarRanges":ranges}
    kwargs = dict(session_open=ROW["sessionOpen"],session_close=ROW["sessionClose"],timeframe="5m",
                  observed_bars=271,matching_intervals=ROW["matchingIntervals"])
    validate_session_bar_coverage(evidence,**kwargs)
    evidence["missingBarRanges"] = [dict(startTime=ranges[0]["startTime"],endTime=ranges[1]["endTime"],missingBars=2)]
    with pytest.raises(ValueError,match="matching pause"):
        validate_session_bar_coverage(evidence,**kwargs)
    with pytest.raises(ValueError,match="nonempty"):
        validate_session_bar_coverage(evidence,**{**kwargs,"matching_intervals":None})


def test_tolerated_missing_label_does_not_treat_scheduled_pause_as_missing():
    subject = tracker([ROW],coverage_policy=BAR_COVERAGE_POLICY)
    for time in session_bar_starts(ROW,STEP):
        if time != stamp("2019-05-07T20:10:00Z"):
            observe(subject,bar(time))
    _, contract = subject.finalize(ending_equity=100000,trade_count=0)
    evidence = contract["replayBarCoverage"]
    assert (evidence["expectedBars"],evidence["observedBars"],evidence["missingBars"]) == (273,272,1)
    assert evidence["coverageComplete"]


def test_pause_blocks_entries_not_identity_or_no_overnight_liquidation():
    calendar = SessionCalendar([ROW])
    before = calendar.at("2019-05-07T20:10:00Z")
    assert calendar.at("2019-05-07T20:20:00Z") is before
    assert calendar.at("2019-05-07T20:30:00Z") is before
    assert session_entry_time(calendar,"2019-05-07T20:10:00Z","5m",at_close=True) is None
    assert session_entry_time(calendar,"2019-05-07T20:20:00Z","5m") is None
    assert session_entry_time(calendar,"2019-05-07T20:30:00Z","5m") == stamp("2019-05-07T20:30:00Z")
    for position_entry in (None,"2019-05-07T19:00:00Z"):
        state = no_overnight_positions_state("2019-05-07T20:20:00Z",{},
            session_windows=calendar,position_entry=position_entry)
        assert state["evaluated"] and state["entryBlocked"] and not state["forceCloseDue"]
        assert state["reasonCode"] == "SESSION_MATCHING_PAUSED"
    assert historical_session_liquidation(calendar,bar(stamp("2019-05-07T20:10:00Z")),"5m",
        "2019-05-07T19:00:00Z") is None
    final = historical_session_liquidation(calendar,bar(stamp("2019-05-07T20:55:00Z")),"5m",
        "2019-05-07T19:00:00Z")
    assert final["timestamp"] == stamp(ROW["sessionClose"])
    with pytest.raises(ValueError,match="matching pause"):
        historical_session_liquidation(calendar,bar(stamp("2019-05-07T20:20:00Z")),"5m",
            "2019-05-07T19:00:00Z")


def test_continuous_contract_remains_byte_identical_to_single_interval():
    plain = {k:v for k,v in ROW.items() if k != "matchingIntervals"}
    one = {**plain,"matchingIntervals":[dict(startTime=ROW["sessionOpen"],endTime=ROW["sessionClose"])]}
    results = []
    for row in (plain,one):
        subject = tracker([row],coverage_policy=BAR_COVERAGE_POLICY)
        for time in session_bar_starts(row,STEP):observe(subject,bar(time))
        results.append(subject.finalize(ending_equity=100000,trade_count=0))
    assert json.dumps(results[0],sort_keys=True) == json.dumps(results[1],sort_keys=True)
    assert "sessionGridSchemaVersion" not in results[0][1]


@pytest.mark.parametrize("safety_policy", ["none", "no_overnight", "hard_limit"])
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("expected_open", ["20:15", "20:30", "21:00"])
def test_native_next_open_contract_and_budget_checkpoint_across_pause(monkeypatch, split, expected_open, safety_policy):
    from test_prepared_historical_replay import fixture, run
    from test_source_session_entry_replay import policy
    from ati_shared_sdk.common.historical_runtime import prepared, replay
    args = fixture()
    times = list(session_bar_starts(ROW, STEP))
    signal_time, fill_time = stamp("2019-05-07T20:10:00Z"), stamp("2019-05-07T20:30:00Z")
    split_index = times.index(fill_time)
    # Use the supported cash prepared ingress solely as a fixture owner.
    # The isolated native callback below binds synthetic MNQ bars/calendar;
    # this is not a claim that prepared cash ingress accepts futures sessions.
    args["workflow"]["runtimeSpecs"]["eeSpec"]["rules"] = [
        {"ruleId":"stop","layer":"risk","semantic":"hard_stop.fixed_points","enabled":True,
         "triggerParams":{"mode":"fixed_points","value":20}}]
    def signals(self, workflow, bars, request, market, **kwargs):
        return [dict(action="BUY",intent="OPEN",symbol="MNQ",quantity=1,timestamp=b["timestamp"],
            metadata={"nextBarOpenContract":"exact_next_open.v1",
                "expectedNextBarOpenEpoch":stamp("2019-05-07T"+expected_open+":00Z").timestamp()})
            if b["timestamp"] == signal_time else None for b in bars]
    monkeypatch.setattr(prepared._PreparedOwner,"_try_compute_fast_signals",signals)
    states = []
    async def capture(owner, run_id, workflow, market, ee, **kwargs):
        owner.request.symbols = ["MNQ"]
        owner.request.start_time, owner.request.end_time = times[0], times[-1]+STEP
        owner._point_value = lambda symbol: 2
        market.primary_bars = [{**market.primary_bars[0],"timestamp":time,
            "open":100.,"high":100.5,"low":99.5,"close":100.} for time in times]
        owner.request.execution.strategySessionEntryLimit = policy(times[0],times[-1]+STEP,maximum=1)
        if safety_policy == "no_overnight":
            owner.request.execution.noOvernightSessionWindows = [deepcopy(ROW)]
            owner._effective_risk_spec = lambda *args: {"enabled":True,"rules":{"preEntry":[{
                "ruleId":"no_overnight","type":"no_overnight_positions","enabled":True,
                "params":{"noEntryBeforeCloseMinutes":5,"forceCloseBeforeCloseMinutes":1}}]}}
            from ati_shared_sdk.common.historical_runtime import session_policy
            session_policy.configure(owner.request.execution, owner._effective_risk_spec())
            assert owner.request.execution._no_overnight_params is not None
        if safety_policy == "hard_limit":
            owner.request.execution.researchSessionWindows = [deepcopy(ROW)]
            owner.request.execution.hardLimits = {"rthOnly":True}
        if split:
            left=SimpleNamespace(**vars(market));left.primary_bars=market.primary_bars[:split_index]
            state=await replay.replay_history_batch(owner,run_id,workflow,left,ee,**{**kwargs,"final_chunk":False})
            state=pickle.loads(pickle.dumps(state))
            right=SimpleNamespace(**vars(market));right.primary_bars=market.primary_bars[split_index:]
            state=await replay.replay_history_batch(owner,run_id,workflow,right,ee,state,**kwargs)
        else:
            state=await replay.replay_history_batch(owner,run_id,workflow,market,ee,**kwargs)
        states.append(state)
        return state
    monkeypatch.setattr(prepared,"replay_history_batch",capture)
    result=run(args)
    expected_count = int(expected_open == "20:30")
    assert result["roundCount"] == expected_count
    assert sum(states[0].filled_entry_budget.counts().values()) == expected_count
    assert sum(states[0].source_session_entry_budget.counts().values()) == expected_count
    if result["trades"]:
        assert stamp(result["trades"][0]["entryTime"]) == fill_time
