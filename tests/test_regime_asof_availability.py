from copy import deepcopy

from ati_shared_sdk.common.strategy_semantics.asof_join import causal_asof_join

CONFIG = {"version":"feature_asof_join.v1", "prefixByTimeframe":True,"prefixSeparator":"_","prefixLeading":"ctx_"}


def row(end, **extra):
    return {"symbol":"TEST", "end":f"2026-01-02T{end}:00Z", "timeframe":"5m", "is_closed":True, **extra}


def test_asof_uses_latest_available_past_row_not_late_revision():
    context = [row("14:30", value=1),row("14:35",value=2,availableAt="2026-01-02T15:00:00Z")]
    result = causal_asof_join([row("14:40")],[context],config=CONFIG)
    assert result[0]["ctx_5m_value"] == 1
    later = causal_asof_join([row("15:00")],[context],config=CONFIG)
    assert later[0]["ctx_5m_value"] == 2


def test_asof_uses_actual_revision_and_never_future_logical_bar_even_later_decision():
    context = [row("14:30",value=1), row("14:35",value=2,availableAt="2026-01-02T14:35:00Z",revisionAvailableAt="2026-01-02T15:00:00Z"),row("14:45",value=3)]
    assert causal_asof_join([row("14:40")],[context],config=CONFIG)[0]["ctx_5m_value"] == 1
    left = row("14:40",decisionTime="2026-01-02T15:00:00Z")
    assert causal_asof_join([left],[context],config=CONFIG)[0]["ctx_5m_value"] == 2


def test_asof_prefix_quality_survives_projection_without_mutating_inputs():
    evidence = {"value":None,"status":"warmup","reason":"insufficient_history","reasons":["insufficient_history"],"availableAt":"2026-01-02T14:35:00Z"}
    source = row("14:35",vr=None,computationEvidence={"vr":evidence})
    original = deepcopy(source)
    cfg = {**CONFIG,"outputFeatures":["ctx_5m_vr"]}
    result = causal_asof_join([row("14:40")],[[source]],config=cfg)
    assert result[0]["computationEvidence"]["ctx_5m_vr"]["status"] == "warmup"
    assert source == original
    early = causal_asof_join([row("14:30")],[[source]],config=cfg)
    assert early[0]["ctx_5m_vr"] is None
    assert early[0]["computationEvidence"]["ctx_5m_vr"]["value"] is None


def test_asof_handles_nonmonotone_availability_without_prefix_scan():
    context = [row("14:30",value=1,availableAt="2026-01-02T16:00:00Z"),row("14:35",value=2,availableAt="2026-01-02T14:37:00Z"),row("14:40",value=3,availableAt="2026-01-02T15:00:00Z")]
    result = causal_asof_join([row("14:40")],[context],config=CONFIG)
    assert result[0]["ctx_5m_value"] == 2


def test_asof_null_explicit_availability_is_not_end_clock_fallback():
    result = causal_asof_join([row("14:40")],[[row("14:35",value=2,availableAt=None)]],config=CONFIG)
    assert result[0]["ctx_5m_value"] is None
