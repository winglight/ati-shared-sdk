from __future__ import annotations

import hashlib
import json

import pytest

from ati_shared_sdk.common.ml_strategy_package import (
    MlStrategyPackageError,
    MlStrategyReleaseManifest,
    MlStrategyRuntimeSpec,
    compute_ml_strategy_package_hash,
    sign_ml_release_manifest,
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
