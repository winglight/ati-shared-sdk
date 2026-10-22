from datetime import datetime, timedelta, timezone

import pytest

from ati_shared_sdk.common.ml_signal import (
    CandidateBinding, ConfidencePolicy, MlSignalReceipt, OutputContract,
    build_signal_receipt, filter_signal, select_signal, validate_signal_context,
)

NOW = datetime(2026, 10, 11, 12, tzinfo=timezone.utc)


def contract(actions=("BUY", "HOLD"), labels=("UP", "NOT_UP"), kind="BINARY_PROBABILITY", role="SIGNAL_SCORE"):
    return OutputContract.model_validate({
        "decisionContract": role, "labelSpecRef": "a" * 64, "horizonBars": 5,
        "rawOutputKind": kind, "rawOutputUnit": "LOG_ODDS" if kind == "BINARY_LOGIT" else "PROBABILITY",
        "classes": [{"label": label, "event": label, "action": action} for label, action in zip(labels, actions)],
        "mutuallyExclusiveExhaustive": True,
        "positiveClass": labels[0] if kind != "CLASS_PROBABILITIES" else None,
        "probabilitySource": "MODEL_LOGISTIC_LINK" if kind == "BINARY_LOGIT" else "NATIVE",
    })


def receipt(p=0.58, c=None, **kw):
    return build_signal_receipt(c or contract(), p, bundleRef="b" * 64,
        inferenceId="infer-1", symbol="MNQ", timeframe="5m", decisionTime=NOW,
        informationCutoff=NOW, availableAt=NOW, validUntil=NOW + timedelta(minutes=5), **kw)


@pytest.mark.parametrize("p,threshold,expected", [(0.54, .55, "LOW_CONFIDENCE"), (.55, .55, "CONFIDENCE_PASSED"), (.58, .60, "LOW_CONFIDENCE"), (.60, .60, "CONFIDENCE_PASSED")])
def test_only_signal_confidence_is_filtered_without_mutation(p, threshold, expected):
    original = receipt(p)
    before = original.model_dump()
    filtered = filter_signal(original, ConfidencePolicy(confidenceThreshold=threshold))
    assert filtered["reasonCode"] == expected
    assert original.model_dump() == before
    assert original.signal.action == "BUY"


def test_not_up_is_hold_and_cannot_restore_direction():
    original = receipt(.15)
    assert original.signal.action == "HOLD"
    assert original.signal.confidence == .85
    assert filter_signal(original, ConfidencePolicy(confidenceThreshold=0))["reasonCode"] == "MODEL_HOLD"


def test_sell_probability_only_under_explicit_sell_class():
    assert receipt(.15, contract(("BUY", "SELL"), ("UP", "NOT_UP"))).signal.confidence == .85
    assert receipt(.15).signal.action == "HOLD"


def test_multiclass_keeps_hold_probability():
    c = contract(("BUY", "SELL", "HOLD"), ("UP", "DOWN", "NEUTRAL"), "CLASS_PROBABILITIES")
    original = receipt([.4, .3, .3], c)
    assert original.signal.confidence == .4
    assert filter_signal(original, ConfidencePolicy(confidenceThreshold=.55))["reasonCode"] == "LOW_CONFIDENCE"
    for raw in ([.4, .3], [.4, .3, .4], [True, 0, 0], [float("nan"), 0, 1]):
        with pytest.raises(ValueError):
            select_signal(c, raw)


def test_candidate_binding_preserves_side_and_rejection():
    c = contract(("CANDIDATE", "HOLD"), ("ACCEPT", "REJECT"), role="CANDIDATE_FILTER")
    binding = CandidateBinding(candidateId="sell-1", candidateAction="SELL", candidateTime=NOW, sourceStrategyRef="rule#v1")
    accepted = receipt(.85, c, candidate=binding)
    assert accepted.signal.action == "SELL"
    rejected = receipt(.15, c, candidate=binding)
    assert rejected.signal.action == "HOLD" and rejected.signal.confidence == .85
    assert filter_signal(rejected, ConfidencePolicy(confidenceThreshold=0))["effectiveAction"] == "HOLD"
    with pytest.raises(ValueError):
        receipt(.85, c)


def test_states_are_distinct_and_never_normal_hold():
    tied = receipt(.5)
    assert tied.status == "ABSTAIN" and tied.signal is None
    for state in ("ERROR", "NOT_READY", "ABSTAIN"):
        value = tied.model_dump(by_alias=True)
        value["status"] = state
        parsed = MlSignalReceipt.model_validate(value)
        assert filter_signal(parsed, ConfidencePolicy(confidenceThreshold=.55))["reasonCode"] == state
        value["signal"] = {"action": "HOLD", "confidence": .9}
        with pytest.raises(ValueError):
            MlSignalReceipt.model_validate(value)


@pytest.mark.parametrize("raw", [True, float("nan"), float("inf"), -.1, 1.1, "0.6"])
def test_invalid_probability_rejected(raw):
    with pytest.raises(ValueError):
        receipt(raw)
    with pytest.raises(ValueError):
        ConfidencePolicy(confidenceThreshold=raw)


def test_raw_returns_and_labels_require_registered_probability_source():
    value = contract().model_dump(by_alias=True)
    for kind in ("REGRESSION", "MARGIN", "RANK", "LABEL"):
        with pytest.raises(ValueError):
            OutputContract.model_validate({**value, "rawOutputKind": kind})


def test_consumer_rejects_wrong_identity_and_expiry():
    original = receipt()
    context = dict(contract_ref=contract().ref, bundle_ref="b" * 64, symbol="MNQ", timeframe="5m", decision_time=NOW, now=NOW)
    validate_signal_context(original, **context)
    for field, wrong in (("symbol", "ES"), ("bundle_ref", "c" * 64), ("contract_ref", "d" * 64), ("timeframe", "1h"), ("now", NOW + timedelta(minutes=5))):
        with pytest.raises(ValueError):
            validate_signal_context(original, **{**context, field: wrong})

@pytest.mark.parametrize("p,threshold,action", [(.58,.55,"BUY"),(.58,.60,None),(.15,0,None),(.5,0,None)])
def test_standard_workflow_consumes_same_policy_and_retains_receipt(p, threshold, action):
    import asyncio
    from ati_shared_sdk.common.ml_signal_workflow import standard_signal_workflow
    from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
    original = receipt(p)
    policy = {"schemaVersion":"ml-decision-policy.v2", "decisionContract":"SIGNAL_SCORE",
        "outputContract":contract().model_dump(by_alias=True, mode="json"), "outputContractRef":contract().ref,
        "confidencePolicy":ConfidencePolicy(confidenceThreshold=threshold).model_dump(by_alias=True,mode="json"), "missingInputAction":"BLOCK_NEW_ENTRY"}
    workflow = StrategyStudioWorkflowDefinition.model_validate(standard_signal_workflow(model_strategy_id="test", symbol="MNQ", timeframe="5m"))
    outer = {"schemaVersion":"ml-decision.v2", "packageHash":"b"*64, "modelStrategyId":"test", "decisionContract":"SIGNAL_SCORE", "signalReceipt":original.model_dump(by_alias=True,mode="json"), "latencyMs":2}
    bar = {"symbol":"MNQ", "timestamp":NOW.isoformat(), "end":NOW.isoformat(), "open":100,"high":102,"low":99,"close":101,"volume":100}
    result = asyncio.run(StrategyStudioWorkflowEngine().run(workflow, inputs={"bars":[bar]}, variables={"runtimeMode":"backtest", "symbol":"MNQ", "__mlSignalScoreDecision__":outer, "__mlSignalPolicy__":policy,"__mlSignalConsumedAt__":NOW.isoformat()}))
    assert result.status == "completed", result.error
    assert (result.output["latestSignal"]["action"] if result.output["latestSignal"] else None) == action
    assert outer["signalReceipt"] == original.model_dump(by_alias=True,mode="json")


def test_signed_shadow_funnel_preserves_states_and_legacy_serialization():
    from ati_shared_sdk.common.ml_strategy_package import MlObservationMetrics,MlObservationReport,sign_ml_observation_report,verify_ml_observation_report
    counts={'BUY':1,'SELL':0,'MODEL_HOLD':1,'LOW_CONFIDENCE':0,'CONFIDENCE_PASSED':1,'ABSTAIN':1,'NOT_READY':1,'ERROR':1}
    metrics=MlObservationMetrics(sessions=1,decisions=5,missingInputs=1,runtimeErrors=1,p95LatencyMs=2,ordersSubmitted=0,signalFunnel=counts)
    legacy=MlObservationMetrics(sessions=1,decisions=1,accepted=1,missingInputs=0,runtimeErrors=0,p95LatencyMs=2,ordersSubmitted=0)
    assert 'signalFunnel' not in legacy.model_dump(by_alias=True,mode='json')
    fields=dict(reportId='r',modelStrategyId='s',researchRunId='run',deploymentId=1,packageHash='b'*64,featureGraphHash='c'*64,modelHash='d'*64,decisionPolicyHash='e'*64,protocolHash='a'*64,evidenceHash='f'*64,windowStart=NOW.isoformat(),windowEnd=(NOW+timedelta(minutes=5)).isoformat(),firstEventId=1,lastEventId=5,thresholds={'minimumSessions':1,'minimumDecisions':5,'maximumMissingRate':.1,'maximumErrorRate':.1,'maximumP95LatencyMs':8},runtimeAttestation={'contractVersion':'ml-decision.v2'},sealedAt=NOW.isoformat(),sealedBy='local',decisionContract='SIGNAL_SCORE')
    from ati_shared_sdk.common.ml_strategy_package import compute_ml_observation_protocol_hash,MlObservationGateThresholds
    fields["protocolHash"]=compute_ml_observation_protocol_hash(package_hash=fields["packageHash"],feature_graph_hash=fields["featureGraphHash"],model_hash=fields["modelHash"],decision_policy_hash=fields["decisionPolicyHash"],thresholds=MlObservationGateThresholds.model_validate(fields["thresholds"]),runtime_attestation=fields["runtimeAttestation"],decision_contract=fields["decisionContract"])
    report=MlObservationReport(**fields,metrics=metrics,gatePassed=False)
    signed=sign_ml_observation_report(report,key_id='local',secret='fixture-secret')
    assert verify_ml_observation_report(signed.model_dump(by_alias=True,mode='json'),key_id='local',secret='fixture-secret').metrics.signal_funnel==counts
    with pytest.raises(ValueError,match='gate_result'):
        MlObservationReport(**fields,metrics=metrics,gatePassed=True)
    with pytest.raises(ValueError):
        MlObservationMetrics(**{**metrics.model_dump(by_alias=True),'signalFunnel':{**counts,'ERROR':True}})


def conditional_contract():
    from ati_shared_sdk.common.ivu_direction_adapter import HORIZON
    value = contract().model_dump(by_alias=True, mode="json")
    value.update(schemaVersion="ati.ml_output_contract.v2", horizonBars=None,
                 sessionHorizon=HORIZON, probabilityPopulation={"kind":"CONDITIONAL_NON_NEUTRAL",
                 "neutralBandBps":0, "returnMeasure":"SIMPLE_RETURN"})
    return OutputContract.model_validate(value)


def test_conditional_population_cannot_be_action_confidence_or_policy():
    from ati_shared_sdk.common.ml_signal import validate_signal_policy, validate_signal_policy_for_diagnostics
    c = conditional_contract()
    for probability in [0, .55, 1]:
        r = receipt(probability, c)
        assert r.status == "NOT_READY" and r.signal is None
        assert filter_signal(r, ConfidencePolicy(confidenceThreshold=0))["effectiveAction"] == "HOLD"
    policy = {"schemaVersion":"ml-decision-policy.v2", "outputContract":c.model_dump(by_alias=True),
              "outputContractRef":c.ref, "decisionContract":"SIGNAL_SCORE",
              "confidencePolicy":{"confidenceThreshold":.55}, "missingInputAction":"BLOCK_NEW_ENTRY"}
    assert validate_signal_policy_for_diagnostics(policy)[0] == c
    with pytest.raises(ValueError, match="conditional_population_policy_not_frozen"):
        validate_signal_policy(policy)


@pytest.mark.parametrize("raw", [True, float("nan"), float("inf"), -.1, 1.1, [.6,.4], "0.6"])
def test_conditional_diagnostics_reject_invalid_probability(raw):
    with pytest.raises(ValueError):
        receipt(raw, conditional_contract())


def test_legacy_contract_has_no_population_serialization_changes():
    legacy = contract()
    dumped = legacy.model_dump(by_alias=True, mode="json")
    assert dumped["schemaVersion"] == "ati.ml_output_contract.v1"
    assert "probabilityPopulation" not in dumped
    assert "sessionHorizon" not in dumped
    assert OutputContract.model_validate(dumped).ref == legacy.ref
    assert legacy.ref == "d0c8e8dcd1e6fc53286a2f92250912d0b7ba3536a40ac31ea4c37c9c0cb1b63d"
    with pytest.raises(ValueError, match="population_version_mismatch"):
        OutputContract.model_validate({**dumped, "schemaVersion":"ati.ml_output_contract.v2"})
