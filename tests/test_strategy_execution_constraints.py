"""Source execution contracts are not account risk budgets or new risk engines."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from ati_shared_sdk.common.strategy_execution import StrategyEntryPriceBounds, StrategySessionClose, StrategyEntryCountLimit
from ati_shared_sdk.common.order_lifecycle import create_pending_entry_order, advance_pending_entry_order
from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
from ati_shared_sdk.common.historical_runtime.economics import HistoricalEconomicsMixin
from ati_shared_sdk.common.historical_runtime import session_policy
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec
from ati_shared_sdk.common.filled_entry_budget import FilledEntryBudget

START = datetime(2026, 10, 16, 14, tzinfo=UTC)
BOUNDS = dict(schemaVersion="strategy-entry-price-bounds.v1", minSignalPath="referenceLevels.rawOpenMin", maxSignalPath="referenceLevels.rawOpenMax")


def pending(side="BUY", quantity=4, symbol="MES", bounds=None):
    signal = dict(action=side, intent="OPEN", symbol=symbol, quantity=quantity,
        timestamp=START.isoformat(), referenceLevels={"rawOpenMin": 99., "rawOpenMax": 101., "stop": 95. if side == "BUY" else 105.},
        metadata={"nextBarOpenContract": "exact_next_open.v1", "expectedNextBarOpenEpoch": (START+timedelta(minutes=5)).timestamp()})
    config = StrategyEntryPriceBounds.model_validate(bounds or BOUNDS)
    order, _ = create_pending_entry_order(signal, order_spec={"orderType":"MKT"}, bar_index=0, timestamp=START, entry_price_bounds=config)
    return signal, order, config


@pytest.mark.parametrize("side", ["BUY", "SELL"])
@pytest.mark.parametrize("price,expected", [(98.75,"CANCELLED"),(99.,"FILLED"),(100.,"FILLED"),(101.,"FILLED"),(101.25,"CANCELLED")])
def test_pending_next_open_checks_source_price_not_money(side, price, expected):
    signal, order, config = pending(side)
    signal["referenceLevels"]["rawOpenMin"] = 999. # queued references are immutable
    order, event = advance_pending_entry_order(order, {"timestamp":START+timedelta(minutes=5), "open":price}, bar_index=1, entry_price_bounds=config)
    assert order.state == expected
    assert not event.type.startswith("risk.")
    if expected == "FILLED":
        assert event.price == price and order.quantity == 4


@pytest.mark.parametrize("value", [None,True,"99",float("nan"),float("inf")])
def test_invalid_reference_is_technical_error_not_a_failed_strategy(value):
    config=StrategyEntryPriceBounds.model_validate(BOUNDS)
    with pytest.raises(ValueError,match="finite number"):
        config.resolve({"referenceLevels":{"rawOpenMin":value,"rawOpenMax":101}})


def test_inverted_missing_and_account_fields_are_not_accepted():
    with pytest.raises(ValueError,match="minimum"):
        StrategyEntryPriceBounds.model_validate(BOUNDS).resolve({"referenceLevels":{"rawOpenMin":102,"rawOpenMax":101}})
    for payload in ({**BOUNDS,"maxRiskPerTrade":1},{**BOUNDS,"minSignalPath":"account.equity"}):
        with pytest.raises(ValidationError): StrategyEntryPriceBounds.model_validate(payload)
    with pytest.raises(ValidationError): StrategyEntryCountLimit.model_validate(dict(schemaVersion="strategy-entry-count-limit.v1",maxFilledEntriesPerTradingDay=1,timezone="UTC",maxDailyLoss=1))
    with pytest.raises(ValidationError): StrategySessionClose.model_validate(dict(schemaVersion="strategy-session-close.v1",noEntryBeforeCloseMinutes=5,forceCloseBeforeCloseMinutes=1,maxLoss=1))


def test_missing_open_is_not_replaced_by_future_close_and_stale_pending_expires():
    _,order,config=pending()
    with pytest.raises(ValueError,match="observed open"):
        advance_pending_entry_order(order,{"timestamp":START+timedelta(minutes=5),"close":100},bar_index=1,entry_price_bounds=config)
    _,order,config=pending()
    order,event=advance_pending_entry_order(order,{"timestamp":START+timedelta(minutes=10),"open":100},bar_index=2,entry_price_bounds=config)
    assert order.state=="EXPIRED" and event.reason=="exact_next_bar_open_unavailable"


def test_only_explicit_next_open_contract_and_legacy_serialization():
    result=HistoricalExecutionConfig().model_dump(by_alias=True)
    assert not {"strategyEntryPriceBounds","strategySessionClose","strategyEntryCountLimit"} & result.keys()
    with pytest.raises(ValueError,match="next_bar_open"):
        HistoricalExecutionConfig(strategyEntryPriceBounds=BOUNDS,fillModel={"type":"bar_close"})


@pytest.mark.parametrize("side",["BUY","SELL"])
@pytest.mark.parametrize("symbol,quantity,point_value",[("MES",4,5),("QQQ",100,1)])
def test_real_pending_fill_preserves_fixed_qty_sl_and_single_position_without_risk(side,symbol,quantity,point_value):
    _,order,config=pending(side,quantity,symbol)
    bar={"timestamp":START+timedelta(minutes=5),"open":100.,"high":101.,"low":99.,"close":100.}
    order,event=advance_pending_entry_order(order,bar,bar_index=1,entry_price_bounds=config)
    class Owner(HistoricalEconomicsMixin):
        _historical_policies=SimpleNamespace(session_policy=session_policy)
    owner=Owner()
    execution=HistoricalExecutionConfig(defaultQuantity=quantity,allowPyramiding=False,slippageModel={"ticks":1,"tickSize":.25})
    state=SimpleNamespace(request=SimpleNamespace(execution=execution,symbols=[symbol],timeframe="5m",unified_runtime_shadow=None),markers=[],trades=[])
    ee=ExitEngineSpec.model_validate({"schemaVersion":"ee.v2","strategyEESpec":{"layers":{"risk":[{"ruleId":"stop","layer":"risk","type":"hard_stop","params":{"mode":"reference_price","reference":"stop"}}],"profit":[{"ruleId":"tp","layer":"profit","type":"take_profit","params":{"rr":1}}]}}})
    def apply(position=None):
        return owner._apply_signal(state=state,signal=order.signal,bar=bar,bar_index=1,fill_price=event.price,cash=100000,position=position,ee_spec=ee,ee_atr=None,point_value=point_value)[0]
    position=apply()
    assert position.quantity==quantity
    assert position.entry_price==(100.25 if side=="BUY" else 99.75)
    assert position.stop_loss==(95 if side=="BUY" else 105)
    assert apply(position) is position
    order.signal["referenceLevels"]["stop"]=101 if side=="BUY" else 99
    assert apply() is None # wrong-side SL is not made valid by Risk OFF


def test_source_calendar_offsets_survive_risk_off():
    execution=HistoricalExecutionConfig(strategySessionClose={"schemaVersion":"strategy-session-close.v1","noEntryBeforeCloseMinutes":5,"forceCloseBeforeCloseMinutes":1},noOvernightSessionWindows=[{"startTime":"2024-07-03T04:00:00Z","sessionOpen":"2024-07-03T13:30:00Z","sessionClose":"2024-07-03T17:00:00Z"}])
    session_policy.configure(execution,{"rules":{}},default_symbol="QQQ")
    assert session_policy.entry_time(execution,"2024-07-03T16:54:00Z","1m") is not None
    assert session_policy.entry_time(execution,"2024-07-03T16:55:00Z","1m") is None
    result=session_policy.liquidation(execution,{"timestamp":"2024-07-03T16:58:00Z","open":100,"close":101},"1m","2024-07-03T14:00:00Z")
    assert result["timestamp"].isoformat()=="2024-07-03T16:59:00+00:00"
    assert result["ruleId"]=="strategy.session_close"


def test_source_filled_entry_count_never_counts_rejections_or_repeated_partial_fills():
    policy=StrategyEntryCountLimit(schemaVersion="strategy-entry-count-limit.v1",maxFilledEntriesPerTradingDay=1,timezone="America/New_York")
    ledger=FilledEntryBudget(timezone_name=policy.timezone)
    for rejected in ("cancelled","expired","wrong_side_stop"):
        assert ledger.reserve(rejected,START,limit=policy.maxFilledEntriesPerTradingDay)
        ledger.release(rejected)
        assert ledger.counts()=={}
        assert ledger.has_capacity(START,limit=1)
    assert ledger.reserve("filled",START,limit=1)
    assert ledger.record_fill("filled",START,quantity=4)
    assert not ledger.record_fill("filled",START,quantity=4)
    assert not ledger.has_capacity(START,limit=1)
    assert not ledger.reserve("second",START,limit=1)
    assert ledger.reserve("next_day",START+timedelta(days=1),limit=1)


@pytest.mark.parametrize("split",[False,True])
def test_full_replay_source_count_and_bounds_with_risk_off(monkeypatch,split):
    """Run the existing replay loop, not a replacement execution implementation."""
    from ati_shared_sdk.common.historical_runtime import prepared, replay, economics
    from test_prepared_historical_replay import fixture,run
    args=fixture()
    args["execution"].update(defaultQuantity=100)
    args["workflow"]["runtimeSpecs"]["riskSpec"]["rules"]=[]
    args["workflow"]["runtimeSpecs"]["eeSpec"]["rules"]=[
        {"ruleId":"stop","layer":"risk","semantic":"hard_stop.fixed_points","enabled":True,"triggerParams":{"mode":"fixed_points","value":1}},
        {"ruleId":"tp","layer":"profit","semantic":"take_profit.rr","enabled":True,"triggerParams":{"rr":1}},
    ]
    for row in args["bars"]+args["warmup_bars"]:
        row.update(open=100.,high=102.,low=99.5,close=100.)
    first=args["bars"][0]["timestamp"]
    def signals(self,workflow,bars,request,market,**kwargs):
        return [dict(action="BUY",intent="OPEN",symbol="QQQ",quantity=100,timestamp=bar["timestamp"],
            referenceLevels={"rawOpenMin":101. if bar["timestamp"].isoformat()==first else 99.,"rawOpenMax":102.},
            metadata={"nextBarOpenContract":"exact_next_open.v1","expectedNextBarOpenEpoch":(bar["timestamp"]+timedelta(minutes=5)).timestamp()}) for bar in bars]
    monkeypatch.setattr(prepared._PreparedOwner,"_try_compute_fast_signals",signals)
    def no_risk_evaluator(*a,**kw):
        raise AssertionError("Risk evaluator must not run with source execution constraints")
    monkeypatch.setattr(economics,"evaluate_runtime_risk_rule",no_risk_evaluator)
    observed=[]
    async def capture(owner,run_id,workflow,market,ee,**kwargs):
        owner.request.execution.strategyEntryPriceBounds=StrategyEntryPriceBounds.model_validate(BOUNDS)
        owner.request.execution.strategyEntryCountLimit=StrategyEntryCountLimit(schemaVersion="strategy-entry-count-limit.v1",maxFilledEntriesPerTradingDay=1,timezone="America/New_York")
        # Isolate the replay contract; Cloud tests verify native Risk-OFF ingress.
        owner._effective_risk_spec=lambda workflow,request: {"enabled":False,"rules":{}}
        if split:
            first_market=SimpleNamespace(**vars(market));first_market.primary_bars=market.primary_bars[:4]
            state=await replay.replay_history_batch(owner,run_id,workflow,first_market,ee,**{**kwargs,"final_chunk":False})
            next_market=SimpleNamespace(**vars(market));next_market.primary_bars=market.primary_bars[4:]
            state=await replay.replay_history_batch(owner,run_id,workflow,next_market,ee,state,**kwargs)
        else:
            state=await replay.replay_history_batch(owner,run_id,workflow,market,ee,**kwargs)
        observed.append(state)
        return state
    monkeypatch.setattr(prepared,"replay_history_batch",capture)
    from ati_shared_sdk.common.historical_runtime.event_trace import NativeExecutionTrace,trace_scope
    trace=NativeExecutionTrace("source-execution-test")
    with trace_scope(trace):
        result=run(args)
    assert trace.counts["STRATEGY_ENTRY_LIMIT"]>0
    assert trace.counts["ORDER"]==2 # cancelled first reference then one real filled order
    assert result["roundCount"]==1
    assert result["trades"][0]["quantity"]==100
    assert sum(observed[0].filled_entry_budget.counts().values())==1
    assert not result["accountRiskTransitions"]


def test_calendar_preparation_and_accounting_honor_source_flat_with_native_risk_off():
    from ati_shared_sdk.common.market_data.preparation import _request_no_overnight_params, _request_liquidation_offsets, request_uses_no_overnight_risk
    from ati_shared_sdk.common.historical_runtime.session_equity import overnight_equity_allowed, frozen_request_allows_overnight_equity
    execution=HistoricalExecutionConfig(hardLimits={"overnightAllowed":True},strategySessionClose={"schemaVersion":"strategy-session-close.v1","noEntryBeforeCloseMinutes":5,"forceCloseBeforeCloseMinutes":1})
    request=SimpleNamespace(execution=execution,risk=SimpleNamespace(enabled=False))
    assert request_uses_no_overnight_risk(request)
    assert _request_liquidation_offsets(request)==[1]
    assert _request_no_overnight_params(request)[0]["noEntryBeforeCloseMinutes"]==5
    assert not overnight_equity_allowed(execution,{"rules":{}})
    assert not frozen_request_allows_overnight_equity({"execution":execution.model_dump(by_alias=True),"risk":{"enabled":False}})
    old=SimpleNamespace(execution=HistoricalExecutionConfig(),risk=SimpleNamespace(enabled=False))
    assert _request_no_overnight_params(old)==[]


@pytest.mark.parametrize("field,value",[
    ("strategyEntryPriceBounds",BOUNDS),
    ("strategyEntryCountLimit",{"schemaVersion":"strategy-entry-count-limit.v1","maxFilledEntriesPerTradingDay":1,"timezone":"UTC"}),
    ("strategySessionClose",{"schemaVersion":"strategy-session-close.v1","noEntryBeforeCloseMinutes":5,"forceCloseBeforeCloseMinutes":1}),
])
def test_prepared_report_cannot_silently_ignore_new_execution_contracts(field,value):
    from ati_shared_sdk.common.historical_runtime import prepared
    from test_prepared_historical_replay import fixture
    args=fixture()
    args["execution"][field]=value
    result=prepared.capability(args["workflow"],args["execution"])
    assert result["available"] is False
    assert "unsupported_execution_field" in str(result)


def test_cutoffs_preserve_original_numeric_minutes_and_reject_invalid_order():
    assert StrategySessionClose(schemaVersion="strategy-session-close.v1",noEntryBeforeCloseMinutes=5.0,forceCloseBeforeCloseMinutes=1.0).forceCloseBeforeCloseMinutes==1
    for params in ({"noEntryBeforeCloseMinutes":1,"forceCloseBeforeCloseMinutes":5},{"noEntryBeforeCloseMinutes":float("inf"),"forceCloseBeforeCloseMinutes":1}):
        with pytest.raises(ValidationError):
            StrategySessionClose(schemaVersion="strategy-session-close.v1",**params)


def test_zero_observed_open_is_not_replaced_with_close():
    _,order,config=pending()
    order.signal["referenceLevels"].update(rawOpenMin=-1,rawOpenMax=1)
    order,event=advance_pending_entry_order(order,{"timestamp":START+timedelta(minutes=5),"open":0.,"close":100},bar_index=1,entry_price_bounds=config)
    assert event.price==0.


@pytest.mark.parametrize("signal_time,fill_time",[
    ("2026-01-06T04:55:00Z","2026-01-06T05:00:00Z"), # NY midnight winter
    ("2026-07-06T03:55:00Z","2026-07-06T04:00:00Z"), # NY midnight daylight time
    ("2026-03-08T06:55:00Z","2026-03-08T07:00:00Z"), # spring DST, same trading date
    ("2026-11-01T05:55:00Z","2026-11-01T06:00:00Z"), # fall DST, same trading date
])
def test_source_count_admits_by_actual_exact_fill_day_not_signal_day(signal_time,fill_time):
    from ati_shared_sdk.common.filled_entry_budget import trading_day_key
    policy=StrategyEntryCountLimit(schemaVersion="strategy-entry-count-limit.v1",maxFilledEntriesPerTradingDay=1,timezone="America/New_York")
    signal_dt=datetime.fromisoformat(signal_time.replace("Z","+00:00"))
    fill_dt=datetime.fromisoformat(fill_time.replace("Z","+00:00"))
    signal={"metadata":{"nextBarOpenContract":"exact_next_open.v1","expectedNextBarOpenEpoch":fill_dt.timestamp()}}
    admission=policy.next_open_time(signal,signal_dt)
    assert admission==fill_dt
    ledger=FilledEntryBudget(timezone_name=policy.timezone)
    ledger.record_fill("earlier",signal_dt,quantity=1)
    same_day=trading_day_key(signal_dt,timezone_name=policy.timezone)==trading_day_key(fill_dt,timezone_name=policy.timezone)
    assert ledger.has_capacity(admission,limit=1) is (not same_day)
    assert ledger.reserve("new",admission,limit=1) is (not same_day)


def test_source_count_does_not_guess_missing_next_open_clock():
    policy=StrategyEntryCountLimit(schemaVersion="strategy-entry-count-limit.v1",maxFilledEntriesPerTradingDay=1,timezone="UTC")
    with pytest.raises(ValueError,match="requires exact_next_open"):
        policy.next_open_time({},START)
