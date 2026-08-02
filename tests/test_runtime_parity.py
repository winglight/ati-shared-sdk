from __future__ import annotations

from copy import deepcopy

from ati_shared_sdk.common.effective_runtime_plan import (
    EffectiveRuntimePlanCompileRequestV1,
    compile_effective_runtime_plan_shadow,
)
from ati_shared_sdk.common.runtime_parity import (
    REQUIRED_PARITY_LAYERS,
    build_runtime_parity_artifact,
    compare_runtime_parity_artifacts,
)
from ati_shared_sdk.common.schemas import RunManifestV1
from unified_runtime_fixtures import HASH_A, effective_plan_request_payload


def _plan_and_manifest():
    plan = compile_effective_runtime_plan_shadow(
        EffectiveRuntimePlanCompileRequestV1.model_validate(effective_plan_request_payload())
    )
    manifest = RunManifestV1.model_validate(
        {
            "schemaVersion": "run-manifest.v1",
            "runId": "run:parity:001",
            "environment": "simulation",
            "clockMode": "event_time",
            "randomSeed": 7,
            "workflowId": "workflow:single-asset",
            "workflowVersion": 3,
            "strategySpecHash": HASH_A,
            "workflowEngineVersion": "workflow-engine.v2",
            "nodeRegistryVersion": "node-registry.v2",
            "datasetSnapshotIds": ["snapshot:mnq:5m:v1", "snapshot:mnq:1h:v1"],
            "effectiveRuntimePlanId": plan.plan_id,
            "effectiveRuntimePlanHash": plan.plan_hash,
            "portfolioModelVersion": "portfolio.single-asset.v1",
            "riskModelVersion": "risk.legacy-shadow.v1",
            "feeProfileRef": "fee:ibkr:v1",
            "costModelVersion": "cost.default.v1",
            "fillModelVersion": "fill.next-bar.v1",
            "executionModelVersion": "execution.sim.v1",
            "instrumentMetadataVersions": {"future:MNQ:202609:CME": 4},
            "codeCommits": {"cloud": "1" * 40, "ati-shared-sdk": "2" * 40},
            "sharedSdkProtocolFingerprint": HASH_A,
            "createdAt": "2026-08-02T00:00:00Z",
        }
    ).with_computed_hash()
    return plan, manifest


def _layer_payloads():
    return {
        "features": [{"timeframe": "1h", "trend": 1}],
        "signals": [{"action": "BUY", "timeframe": "5m"}],
        "riskDecisions": [{"decision": "ALLOW"}],
        "orders": [{"quantityDecimal": "1"}],
        "fills": [{"quantityDecimal": "1", "priceDecimal": "100"}],
        "positions": [{"quantityDecimal": "1"}],
        "pnl": {"realizedPnlDecimal": "0"},
    }


def test_parity_artifact_freezes_all_layers_and_is_deterministic() -> None:
    plan, manifest = _plan_and_manifest()
    levels = {layer: "exact" for layer in REQUIRED_PARITY_LAYERS}
    first = build_runtime_parity_artifact(
        artifact_id="parity:simulation:001",
        run_manifest=manifest,
        effective_plan=plan,
        runner_environment="simulation",
        layer_payloads=_layer_payloads(),
        evidence_levels=levels,
        captured_at="2026-08-02T00:00:00Z",
    )
    second = build_runtime_parity_artifact(
        artifact_id="parity:simulation:001",
        run_manifest=manifest,
        effective_plan=plan,
        runner_environment="simulation",
        layer_payloads=_layer_payloads(),
        evidence_levels=levels,
        captured_at="2026-08-02T00:01:00Z",
    )

    assert first.artifact_hash == second.artifact_hash
    assert [item.layer for item in first.layers] == list(REQUIRED_PARITY_LAYERS)


def test_parity_comparison_separates_behavior_diff_from_evidence_gap() -> None:
    plan, manifest = _plan_and_manifest()
    reference = build_runtime_parity_artifact(
        artifact_id="parity:reference:001",
        run_manifest=manifest,
        effective_plan=plan,
        runner_environment="simulation",
        layer_payloads=_layer_payloads(),
        evidence_levels={layer: "exact" for layer in REQUIRED_PARITY_LAYERS},
        captured_at="2026-08-02T00:00:00Z",
    )
    candidate_payloads = deepcopy(_layer_payloads())
    candidate_payloads["signals"] = [{"action": "SELL", "timeframe": "5m"}]
    candidate_payloads["fills"] = None
    candidate_levels = {layer: "exact" for layer in REQUIRED_PARITY_LAYERS}
    candidate_levels["fills"] = "missing"
    candidate = build_runtime_parity_artifact(
        artifact_id="parity:candidate:001",
        run_manifest=manifest,
        effective_plan=plan,
        runner_environment="simulation",
        layer_payloads=candidate_payloads,
        evidence_levels=candidate_levels,
        captured_at="2026-08-02T00:00:00Z",
    )

    comparison = compare_runtime_parity_artifacts(reference, candidate)
    statuses = {item.layer: item.status for item in comparison.layer_diffs}

    assert comparison.identity_matches is True
    assert comparison.comparable is False
    assert comparison.behavior_matches is False
    assert statuses["signals"] == "BEHAVIOR_DIFF"
    assert statuses["fills"] == "EVIDENCE_GAP"
    assert statuses["features"] == "MATCH"


def test_projection_or_aggregate_evidence_never_claims_exact_parity() -> None:
    plan, manifest = _plan_and_manifest()
    payloads = _layer_payloads()
    levels = {layer: "projection" for layer in REQUIRED_PARITY_LAYERS}
    first = build_runtime_parity_artifact(
        artifact_id="parity:projection:001",
        run_manifest=manifest,
        effective_plan=plan,
        runner_environment="simulation",
        layer_payloads=payloads,
        evidence_levels=levels,
        captured_at="2026-08-02T00:00:00Z",
    )
    comparison = compare_runtime_parity_artifacts(first, first)

    assert comparison.comparable is False
    assert comparison.behavior_matches is False
    assert all(item.status == "EVIDENCE_GAP" for item in comparison.layer_diffs)
