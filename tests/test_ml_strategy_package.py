from __future__ import annotations

import hashlib
import json

import pytest

from ati_shared_sdk.common.ml_strategy_package import (
    MlObservationGateThresholds,
    MlObservationMetrics,
    MlObservationReport,
    MlPaperGateThresholds,
    MlPaperMetrics,
    MlPaperReport,
    MlStrategyPackageError,
    MlStrategyReleaseManifest,
    MlStrategyRuntimeSpec,
    compute_ml_observation_protocol_hash,
    compute_ml_paper_protocol_hash,
    compute_ml_strategy_package_hash,
    sign_ml_observation_report,
    sign_ml_paper_report,
    sign_ml_release_manifest,
    verify_ml_observation_report,
    verify_ml_paper_report,
    verify_ml_strategy_runtime_spec,
)


def _artifact(artifact_type: str, schema_version: str, payload: dict) -> dict:
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "artifactType": artifact_type,
        "schemaVersion": schema_version,
        "contentHash": digest,
        "payload": payload,
    }


def _unsigned_runtime_spec() -> dict:
    return {
        "schemaVersion": "ml-strategy-runtime.v1",
        "modelStrategyId": "mls_1",
        "researchRunId": "mlrun_1",
        "decisionContract": "CANDIDATE_FILTER",
        "researchTrack": "SUPERVISED_TABULAR",
        "upstreamStrategySpecRef": {
            "strategyId": "strategy_1",
            "version": 3,
            "specHash": "a" * 64,
        },
        "featureGraph": _artifact(
            "FeatureSetManifest.v1",
            "ml-feature-set-manifest.v1",
            {"schemaVersion": "ml-feature-set-manifest.v1", "members": ["x"]},
        ),
        "decisionPolicy": _artifact(
            "DecisionPolicy.v1",
            "ml-decision-policy.v1",
            {
                "schemaVersion": "ml-decision-policy.v1",
                "decisionContract": "CANDIDATE_FILTER",
                "mapping": {"acceptWhen": {"gte": 0.6}},
            },
        ),
        "modelBundle": _artifact(
            "ModelBundle.v1",
            "ml-model-bundle.v1",
            {"schemaVersion": "ml-model-bundle.v1", "model": {"algorithm": "LOGISTIC"}},
        ),
        "parityReport": _artifact(
            "FeatureParityReport.v1",
            "ml-feature-parity-report.v1",
            {"schemaVersion": "ml-feature-parity-report.v1", "gatePassed": True},
        ),
        "observationReport": _artifact(
            "ObservationReport.v1",
            "ml-observation-report.v1",
            {"schemaVersion": "ml-observation-report.v1", "gatePassed": True},
        ),
        "runtimeManifest": {
            "schemaVersion": "ml-inference-runtime.v1",
            "runtimeId": "ati-ml-inference-runtime",
            "contractVersion": "ml-decision.v1",
            "imageDigest": "sha256:" + "b" * 64,
            "supportedContracts": ["CANDIDATE_FILTER"],
            "sourceRevision": "git:1234567",
        },
        "observationThresholds": {
            "minimumSessions": 20,
            "minimumDecisions": 100,
            "maximumMissingRate": 0.01,
            "maximumErrorRate": 0.01,
            "maximumP95LatencyMs": 8.0,
            "requireZeroOrders": True,
        },
    }


def _signed_runtime_spec() -> dict:
    parsed = MlStrategyRuntimeSpec.model_validate(_unsigned_runtime_spec())
    package_hash = compute_ml_strategy_package_hash(parsed)
    manifest = MlStrategyReleaseManifest(
        modelStrategyId=parsed.model_strategy_id,
        researchRunId=parsed.research_run_id,
        decisionContract=parsed.decision_contract,
        researchTrack=parsed.research_track,
        strategyPackageHash=package_hash,
        releasedBy="admin-1",
        releasedAt="2026-09-04T12:00:00Z",
    )
    payload = parsed.model_dump(by_alias=True, mode="json")
    payload["releaseManifest"] = manifest.model_dump(by_alias=True, mode="json")
    payload["signature"] = sign_ml_release_manifest(
        manifest, key_id="ml-local", secret="secret"
    ).model_dump(by_alias=True, mode="json")
    return payload


def test_signed_candidate_filter_package_verifies_exact_content() -> None:
    payload = _signed_runtime_spec()

    verified = verify_ml_strategy_runtime_spec(
        payload, key_id="ml-local", secret="secret"
    )

    assert verified.decision_contract == "CANDIDATE_FILTER"
    assert verified.model_bundle.payload is not None


def test_package_rejects_inline_artifact_mutation_and_bad_signature() -> None:
    mutated = _signed_runtime_spec()
    mutated["modelBundle"]["payload"]["model"]["algorithm"] = "MUTATED"
    with pytest.raises(MlStrategyPackageError, match="inline_payload_hash_mismatch"):
        verify_ml_strategy_runtime_spec(mutated, key_id="ml-local", secret="secret")

    wrong_secret = _signed_runtime_spec()
    with pytest.raises(MlStrategyPackageError, match="signature_invalid"):
        verify_ml_strategy_runtime_spec(
            wrong_secret, key_id="ml-local", secret="not-the-secret"
        )


def test_contract_and_runtime_authority_fail_closed() -> None:
    missing_upstream = _unsigned_runtime_spec()
    missing_upstream["upstreamStrategySpecRef"] = None
    with pytest.raises(ValueError, match="upstream_strategy_required"):
        MlStrategyRuntimeSpec.model_validate(missing_upstream)

    unsupported = _unsigned_runtime_spec()
    unsupported["runtimeManifest"]["supportedContracts"] = ["SIGNAL_SCORE"]
    with pytest.raises(ValueError, match="does_not_support_decision_contract"):
        MlStrategyRuntimeSpec.model_validate(unsupported)

    candidate = _unsigned_runtime_spec()
    candidate["packageStage"] = "SHADOW_CANDIDATE"
    candidate.pop("observationReport")
    assert MlStrategyRuntimeSpec.model_validate(candidate).observation_report is None

    released_without_observation = _unsigned_runtime_spec()
    released_without_observation.pop("observationReport")
    with pytest.raises(ValueError, match="observationReport_missing"):
        MlStrategyRuntimeSpec.model_validate(released_without_observation)


def test_observation_report_signature_and_protocol_are_verified() -> None:
    thresholds = MlObservationGateThresholds(
        minimumSessions=2,
        minimumDecisions=4,
        maximumMissingRate=0.1,
        maximumErrorRate=0.1,
        maximumP95LatencyMs=8.0,
    )
    attestation = {
        "runtimeId": "ati-ml-inference-runtime",
        "contractVersion": "ml-decision.v1",
        "imageDigest": "sha256:" + "a" * 64,
        "sourceRevision": "git:1234567",
        "executionEnvironment": "container",
    }
    protocol_hash = compute_ml_observation_protocol_hash(
        package_hash="b" * 64,
        feature_graph_hash="c" * 64,
        model_hash="d" * 64,
        decision_policy_hash="e" * 64,
        thresholds=thresholds,
        runtime_attestation=attestation,
    )
    report = MlObservationReport(
        reportId="observation-1",
        modelStrategyId="mls-1",
        researchRunId="run-1",
        deploymentId=7,
        packageHash="b" * 64,
        featureGraphHash="c" * 64,
        modelHash="d" * 64,
        decisionPolicyHash="e" * 64,
        protocolHash=protocol_hash,
        windowStart="2026-09-01T00:00:00+00:00",
        windowEnd="2026-09-02T00:00:00+00:00",
        firstEventId=11,
        lastEventId=20,
        evidenceHash="f" * 64,
        thresholds=thresholds,
        metrics=MlObservationMetrics(
            sessions=2,
            decisions=4,
            accepted=3,
            vetoed=1,
            missingInputs=0,
            runtimeErrors=0,
            p95LatencyMs=3.2,
            ordersSubmitted=0,
        ),
        runtimeAttestation=attestation,
        gatePassed=True,
        sealedAt="2026-09-02T00:01:00+00:00",
        sealedBy="local-spec-runtime",
    )
    envelope = sign_ml_observation_report(
        report,
        key_id="local-observation",
        secret="observation-secret",
    )

    verified = verify_ml_observation_report(
        envelope.model_dump(by_alias=True, mode="json"),
        key_id="local-observation",
        secret="observation-secret",
    )

    assert verified.report_id == "observation-1"
    assert verified.gate_passed is True


def test_observation_report_rejects_forged_gate_result() -> None:
    thresholds = MlObservationGateThresholds(
        minimumSessions=20,
        minimumDecisions=100,
        maximumMissingRate=0.01,
        maximumErrorRate=0.01,
        maximumP95LatencyMs=8.0,
    )
    with pytest.raises(ValueError, match="ml_observation_gate_result_invalid"):
        MlObservationReport(
            reportId="observation-forged",
            modelStrategyId="mls-1",
            researchRunId="run-1",
            deploymentId=7,
            packageHash="b" * 64,
            featureGraphHash="c" * 64,
            modelHash="d" * 64,
            decisionPolicyHash="e" * 64,
            protocolHash="a" * 64,
            windowStart="2026-09-01T00:00:00+00:00",
            windowEnd="2026-09-02T00:00:00+00:00",
            firstEventId=11,
            lastEventId=12,
            evidenceHash="f" * 64,
            thresholds=thresholds,
            metrics=MlObservationMetrics(
                sessions=1,
                decisions=1,
                accepted=1,
                vetoed=0,
                missingInputs=0,
                runtimeErrors=0,
                p95LatencyMs=3.2,
                ordersSubmitted=0,
            ),
            runtimeAttestation={},
            gatePassed=True,
            sealedAt="2026-09-02T00:01:00+00:00",
            sealedBy="local-spec-runtime",
        )


def _paper_report(*, gate_passed: bool = True) -> MlPaperReport:
    thresholds = MlPaperGateThresholds(
        minimumSessions=10,
        minimumDecisions=100,
        minimumOrdersSubmitted=1,
        maximumAbsPosition=1,
        maximumOrderRejectRate=0.1,
        maximumRuntimeErrors=0,
    )
    attestation = {
        "runtimeId": "ati-ml-inference-runtime",
        "sourceRevision": "git:paper-runtime",
        "executionEnvironment": "container",
        "brokerEnvironment": "PAPER",
    }
    protocol_hash = compute_ml_paper_protocol_hash(
        candidate_package_hash="a" * 64,
        shadow_report_hash="b" * 64,
        thresholds=thresholds,
        runtime_attestation=attestation,
    )
    return MlPaperReport(
        reportId="paper-1",
        modelStrategyId="mls-1",
        researchRunId="run-1",
        deploymentId=8,
        candidatePackageHash="a" * 64,
        shadowReportHash="b" * 64,
        protocolHash=protocol_hash,
        windowStart="2026-09-01T00:00:00Z",
        windowEnd="2026-09-05T00:00:00Z",
        firstEventId=21,
        lastEventId=320,
        evidenceHash="c" * 64,
        authorityPath=["RISK", "EXIT_ENGINE", "ORDER"],
        thresholds=thresholds,
        metrics=MlPaperMetrics(
            sessions=12,
            decisions=240,
            ordersSubmitted=20,
            ordersAccepted=19,
            ordersRejected=1,
            maximumAbsPosition=1,
            runtimeErrors=0,
        ),
        runtimeAttestation=attestation,
        rollbackVerified=True,
        gatePassed=gate_passed,
        sealedAt="2026-09-05T00:01:00Z",
        sealedBy="local-spec-runtime",
    )


def test_paper_report_is_signed_and_protocol_bound() -> None:
    report = _paper_report()
    envelope = sign_ml_paper_report(
        report,
        key_id="local-paper",
        secret="paper-secret",
    )

    verified = verify_ml_paper_report(
        envelope.model_dump(by_alias=True, mode="json"),
        key_id="local-paper",
        secret="paper-secret",
    )

    assert verified.mode == "PAPER"
    assert verified.authority_path == ["RISK", "EXIT_ENGINE", "ORDER"]
    assert verified.gate_passed is True


def test_paper_report_rejects_forged_gate_and_order_partition() -> None:
    with pytest.raises(ValueError, match="ml_paper_gate_result_invalid"):
        _paper_report(gate_passed=False)
    with pytest.raises(ValueError, match="ml_paper_order_partition_invalid"):
        MlPaperMetrics(
            sessions=12,
            decisions=240,
            ordersSubmitted=20,
            ordersAccepted=18,
            ordersRejected=1,
            maximumAbsPosition=1,
            runtimeErrors=0,
        )


def test_conditional_population_cannot_enter_executable_package():
    from ati_shared_sdk.common.ml_signal import OutputContract
    from ati_shared_sdk.common.ivu_direction_adapter import HORIZON
    contract = OutputContract.model_validate({
        "schemaVersion":"ati.ml_output_contract.v2","decisionContract":"SIGNAL_SCORE","labelSpecRef":"a"*64,
        "horizonBars":None,"sessionHorizon":HORIZON,"rawOutputKind":"BINARY_PROBABILITY","rawOutputUnit":"PROBABILITY",
        "classes":[{"label":"UP","event":"positive conditional return","action":"BUY"},
                   {"label":"DOWN","event":"negative conditional return","action":"SELL"}],
        "mutuallyExclusiveExhaustive":True,"positiveClass":"UP","probabilitySource":"NATIVE",
        "probabilityPopulation":{"kind":"CONDITIONAL_NON_NEUTRAL","neutralBandBps":0,"returnMeasure":"SIMPLE_RETURN"}})
    policy={"schemaVersion":"ml-decision-policy.v2","decisionContract":"SIGNAL_SCORE",
        "outputContract":contract.model_dump(by_alias=True,mode="json"),"outputContractRef":contract.ref,
        "confidencePolicy":{"confidenceThreshold":.55},"missingInputAction":"BLOCK_NEW_ENTRY"}
    value=_unsigned_runtime_spec()
    value.update(decisionContract="SIGNAL_SCORE",upstreamStrategySpecRef=None)
    value["runtimeManifest"].update(contractVersion="ml-decision.v2",supportedContracts=["SIGNAL_SCORE"])
    value["decisionPolicy"]=_artifact("DecisionPolicy.v1","ml-decision-policy.v2",policy)
    with pytest.raises(ValueError,match="conditional_population_policy_not_frozen"):
        MlStrategyRuntimeSpec.model_validate(value)
