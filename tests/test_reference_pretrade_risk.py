"""Reference-price EE stops use one shared pretrade Risk binding."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.historical_runtime.economics import HistoricalEconomicsMixin
from ati_shared_sdk.common.historical_runtime.state import _ReplaySession
from ati_shared_sdk.common.pretrade_risk import (
    bind_pretrade_risk_rule, reference_stop_distance, resolve_pretrade_risk_distance,
)
from ati_shared_sdk.common.risk_runtime import evaluate_runtime_risk_rule
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec


def ee(**params):
    return {"enabled": True, "strategyEESpec": {"layers": {"risk": [{
        "ruleId":"reference-stop", "layer":"risk", "type": "hard_stop", "enabled": True,
        "params": {"mode": "reference_price", "reference": "structureExtreme", **params},
    }]}}}


def signal(side="BUY", reference=98, **extra):
    return {"symbol": "QQQ", "side": side, "entryPrice": 100,
            "referenceLevels": {"structureExtreme": reference}, **extra}


def decision(s, spec=None, *, cap=1000, quantity=100, point_value=1, overrides=None):
    r = {"type": "max_risk_per_trade", "params": {"maxRiskPerTrade": cap, **(overrides or {})}}
    bound = bind_pretrade_risk_rule(r, scope="order", exit_engine_spec=spec or ee())
    return evaluate_runtime_risk_rule(bound, scope="order", signal=s,
        default_quantity=quantity, point_value_resolver=lambda _: point_value)


@pytest.mark.parametrize("side,reference", [("BUY", 98), ("long", 98), ("SELL", 102), ("SHORT", 102)])
def test_exact_incident_planned_reference_risk(side, reference):
    s = signal(side, reference)
    assert resolve_pretrade_risk_distance(s, ee(), 999) == 2
    result = decision(s)
    assert result["decision"] == "allow"
    assert result["metrics"]["estimatedRisk"] == 200
    assert decision(s, cap=199)["decision"] == "block"
    assert decision(s, cap=200)["decision"] == "allow"


@pytest.mark.parametrize("side,reference", [("LONG", 98), ("SHORT", 102)])
def test_tick_offsets_match_actual_ee_reference_stop(side, reference):
    spec = ee(tickSize=.25, offsetTicks=2)
    s = signal(side, reference)
    compiled = ExitEngineSpec.model_validate(spec)
    stop = HistoricalEconomicsMixin._reference_stop_price_from_signal(s, compiled, side=side)
    distance = resolve_pretrade_risk_distance(s, compiled, 999)
    assert distance == abs(100-stop) == 2.5
    assert decision(s, compiled, quantity=4, point_value=5)["metrics"]["estimatedRisk"] == 50


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), True, "bad"])
def test_missing_or_invalid_reference_never_uses_available_atr(bad):
    s = signal(reference=bad, atr=1, atrMultiple=2)
    assert resolve_pretrade_risk_distance(s, ee(), 1) is None
    result = decision(s)
    assert result["decision"] == "block"
    assert result["metrics"]["estimatedRisk"] is None


@pytest.mark.parametrize("s", [signal(reference=100), signal(reference=101), signal("SELL", 99),
    signal("UNKNOWN",98), {"side":"BUY","referenceLevels":{"structureExtreme":98}},
    signal(entryPrice=float("nan")), signal(entryPrice=True), signal(referenceLevels=None)])
def test_non_protective_or_missing_identity_fails_closed(s):
    assert decision(s)["decision"] == "block"


@pytest.mark.parametrize("params", [{"tickSize":float("nan")}, {"offsetTicks":float("inf")},
    {"tickSize":-1}, {"offsetTicks":-1}, {"tickSize":0,"offsetTicks":1},
    {"offsetTicks":True}, {"tickSize":None}])
def test_invalid_offset_contract_fails_closed(params):
    assert decision(signal(), ee(**params))["decision"] == "block"


def test_no_mutation_and_only_intended_scope_bound():
    spec = ee(); rule = {"type":"max_risk_per_trade","params":{"maxRiskPerTrade":1000}}
    before = deepcopy((spec,rule))
    bound = bind_pretrade_risk_rule(rule,scope="order",exit_engine_spec=spec)
    assert bound is not rule and (spec,rule) == before
    assert bind_pretrade_risk_rule(rule,scope="preEntry",exit_engine_spec=spec) is rule
    other = {"type":"max_notional","params":{}}
    assert bind_pretrade_risk_rule(other,scope="order",exit_engine_spec=spec) is other
    bound["params"]["eeReferenceStop"]["reference"]="changed"
    assert spec == before[0]


def test_disabled_rules_and_disabled_ee_do_not_bind():
    spec=ee(); spec["enabled"]=False
    assert decision(signal(),spec)["decision"] == "block"
    spec=ee(); spec["strategyEESpec"]["layers"]["risk"][0]["enabled"]=False
    assert decision(signal(),spec)["decision"] == "block"


def test_explicit_existing_risk_overrides_keep_priority():
    assert decision(signal(atr=1),overrides={"atrMultiple":3})["metrics"]["estimatedRisk"] == 300
    assert decision(signal(),overrides={"stopDistancePoints":4})["metrics"]["estimatedRisk"] == 400
    assert decision(signal(stopPrice=97))["metrics"]["estimatedRisk"] == 300
    assert decision(signal(atr=1),overrides={"atrMultiple":0})["decision"] == "block"
    assert resolve_pretrade_risk_distance(signal(riskDistance=7),ee(),1) == 7


def test_named_reference_selected_without_fallback_to_default():
    s=signal(referenceLevels={"structureExtreme":98,"customStop":95})
    assert decision(s,ee(reference="customStop"))["metrics"]["estimatedRisk"] == 500
    assert decision(s,ee(reference="absent"))["decision"] == "block"


@pytest.mark.parametrize("quantity,point_value", [(100,1),(4,5),(2,50)])
def test_historical_economics_consumer_uses_shared_binding(quantity,point_value):
    observations=[]
    class Owner(HistoricalEconomicsMixin):
        _point_value=staticmethod(lambda _: point_value)
        _historical_policies=SimpleNamespace(
            session_policy=SimpleNamespace(runtime_context=lambda *a,**k:{}),
            trading_timezone=lambda *a,**k:"America/New_York")
        _historical_observer=SimpleNamespace(rule_decision=lambda r,d: observations.append(d))
    request=SimpleNamespace(symbols=["QQQ"],timeframe="30m",execution=SimpleNamespace(default_quantity=quantity))
    session=_ReplaySession(cash=100000,point_value=point_value,equity_peak=100000)
    for cap,expected in ((quantity*2*point_value,True),(quantity*2*point_value-1,False)):
        assert Owner()._entry_risk_allows(
            {"rules":{"order":[{"type":"max_risk_per_trade","params":{"maxRiskPerTrade":cap}}]}},
            signal(timestamp="2022-02-01T15:00:00Z"),request,session,exit_engine_spec=ee(),entry_atr=999) is expected
        assert observations[-1]["metrics"]["estimatedRisk"] == quantity*2*point_value


def test_future_entry_price_changes_planned_risk_no_fill_guarantee():
    assert reference_stop_distance(signal(),{"reference":"structureExtreme"}) == 2
    assert reference_stop_distance(signal(entryPrice=105),{"reference":"structureExtreme"}) == 7
    assert decision(signal(entryPrice=110),cap=1000)["decision"] == "block"


@pytest.mark.parametrize('reverse',[False,True])
@pytest.mark.parametrize('fixed_enabled',[False,True])
def test_multiple_hard_stops_share_existing_fixed_reference_atr_precedence(reverse,fixed_enabled):
    spec=ee()
    spec['strategyEESpec']['layers']['risk'] += [
        {'ruleId':'fixed','layer':'risk','type':'hard_stop','enabled':fixed_enabled,'params':{'mode':'fixed_points','value':4}},
        {'ruleId':'atr','layer':'risk','type':'hard_stop','enabled':True,'params':{'mode':'atr_multiple','value':3}},
    ]
    if reverse: spec['strategyEESpec']['layers']['risk'].reverse()
    compiled=ExitEngineSpec.model_validate(spec)
    distance=4 if fixed_enabled else 2
    assert resolve_pretrade_risk_distance(signal(atr=1),compiled,1)==distance
    assert decision(signal(atr=1),compiled)['metrics']['estimatedRisk']==distance*100
    assert decision(signal(atr=1),compiled,overrides={'stopDistancePoints':5})['metrics']['estimatedRisk']==500
    assert decision(signal(atr=1),compiled,overrides={'atrMultiple':6})['metrics']['estimatedRisk']==600
