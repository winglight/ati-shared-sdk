from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from ati_shared_sdk.common.effective_runtime_plan import (
    EffectiveRuntimePlanCompileRequestV1,
    compile_effective_runtime_plan_shadow,
)
from ati_shared_sdk.common.runtime_parity import (
    REQUIRED_PARITY_LAYERS,
    RuntimeParityShadowInputV1,
    build_runtime_parity_artifact,
    canonicalize_runtime_feature_trace,
    canonicalize_runtime_fill_trace,
    canonicalize_runtime_order_trace,
    canonicalize_runtime_parity_value,
    canonicalize_runtime_risk_decision_trace,
    canonicalize_runtime_signal_trace,
    compare_runtime_parity_artifacts,
    compute_runtime_portfolio_risk_input_hash,
    project_runtime_portfolio_risk_shadow,
    project_runtime_fill_cost_attribution,
)
from ati_shared_sdk.common.spec_layering import compile_spec_ownership_migration_preview
from ati_shared_sdk.common.portfolio_projection import project_worst_case_portfolio
from ati_shared_sdk.common.portfolio_risk import (
    RiskSubjectRefV1,
    build_portfolio_risk_policy,
)
from ati_shared_sdk.common.portfolio_state import build_portfolio_state_snapshot
from ati_shared_sdk.common.runtime_profiles import build_runtime_model_profile_snapshot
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
            "costModelVersion": "cost:default:v1",
            "fillModelVersion": "fill:next-bar:v1",
            "executionModelVersion": "execution:sim:v1",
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


def _portfolio_risk_bundle() -> dict:
    snapshot = build_portfolio_state_snapshot(
        snapshot_id="portfolio-snapshot:parity:1",
        state_version=1,
        account_id="account:paper:parity",
        base_currency="USD",
        cash="100000",
        equity="100000",
        buying_power="200000",
        margin_used="0",
        physical_positions=[],
        strategy_allocations=[],
        position_groups=[],
        as_of="2026-08-02T00:00:00Z",
        available_at="2026-08-02T00:00:01Z",
    )
    projection = project_worst_case_portfolio(
        projection_id="projection:parity:1",
        snapshot=snapshot,
        requested_exposures=[
            {
                "schemaVersion": "portfolio-requested-exposure.v1",
                "requestId": "request:parity:1",
                "strategyIntentId": "strategy-intent:parity:1",
                "deploymentId": "deployment:parity:1",
                "positionGroupId": "position-group:parity:1",
                "instrumentId": "future:MNQ:202609:CME",
                "side": "BUY",
                "quantityDecimal": "1",
                "worstCasePriceDecimal": "100",
                "priceMultiplierDecimal": "1",
                "marginRequirementDecimal": "10",
                "reduceOnly": False,
            }
        ],
    )
    policy = build_portfolio_risk_policy(
        policy_id="portfolio-risk:parity:1",
        version="1",
        rules=[
            {
                "schemaVersion": "portfolio-risk-rule.v1",
                "ruleId": "rule:parity:gross",
                "ruleType": "max_gross_exposure",
                "subjectScope": "account_portfolio",
                "phase": "pre_trade",
                "action": "block",
                "hardConstraint": True,
                "params": {"limitDecimal": "50"},
                "sourcePolicyId": "portfolio-risk:parity:1",
                "sourcePolicyVersion": "1",
            }
        ],
    )
    subject = RiskSubjectRefV1(
        schemaVersion="risk-subject-ref.v1",
        subjectScope="account_portfolio",
        subjectId="account-portfolio:parity:1",
        accountId="account:paper:parity",
    )
    return {
        "portfolioStateSnapshot": snapshot.model_dump(
            mode="json", by_alias=True, exclude_none=True
        ),
        "projectedPortfolio": projection.model_dump(
            mode="json", by_alias=True, exclude_none=True
        ),
        "portfolioRiskPolicy": policy.model_dump(
            mode="json", by_alias=True, exclude_none=True
        ),
        "portfolioRiskSubject": subject.model_dump(
            mode="json", by_alias=True, exclude_none=True
        ),
        "portfolioRiskPhase": "pre_trade",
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


def test_parity_artifact_exposes_bound_spec_ownership_preview_hash() -> None:
    request_payload = effective_plan_request_payload()
    preview = compile_spec_ownership_migration_preview(
        {
            "schemaVersion": "workflow-spec-layering-input.v1",
            "workflowId": request_payload["workflowId"],
            "workflowVersion": request_payload["workflowVersion"],
            "layeringMode": "legacy_v2",
            "riskSpec": {},
            "eeSpec": {},
            "orderSpec": {},
            "simulationSpec": {},
        }
    )
    request_payload["specOwnershipPreview"] = preview.model_dump(
        by_alias=True, mode="json"
    )
    plan = compile_effective_runtime_plan_shadow(
        EffectiveRuntimePlanCompileRequestV1.model_validate(request_payload)
    )
    _, manifest = _plan_and_manifest()
    manifest = manifest.model_copy(
        update={
            "effective_runtime_plan_id": plan.plan_id,
            "effective_runtime_plan_hash": plan.plan_hash,
        }
    )
    manifest = manifest.model_copy(
        update={"manifest_hash": manifest.compute_manifest_hash()}
    )

    artifact = build_runtime_parity_artifact(
        artifact_id="parity:simulation:u4",
        run_manifest=manifest,
        effective_plan=plan,
        runner_environment="simulation",
        layer_payloads=_layer_payloads(),
        evidence_levels={layer: "exact" for layer in REQUIRED_PARITY_LAYERS},
        captured_at="2026-08-02T00:00:00Z",
    )

    assert artifact.spec_ownership_preview_hash == preview.preview_hash


def test_shadow_input_requires_one_verified_matching_manifest_and_plan() -> None:
    plan, manifest = _plan_and_manifest()
    parsed = RuntimeParityShadowInputV1.model_validate(
        {
            "schemaVersion": "unified-runtime-shadow-input.v1",
            "runManifest": manifest.model_dump(mode="json", by_alias=True, exclude_none=True),
            "effectiveRuntimePlan": plan.model_dump(mode="json", by_alias=True, exclude_none=True),
        }
    )

    assert parsed.run_manifest.run_id == manifest.run_id
    assert parsed.effective_runtime_plan.plan_hash == plan.plan_hash


def test_shadow_input_evaluates_versioned_u3_portfolio_risk_bundle_exactly() -> None:
    plan, manifest = _plan_and_manifest()
    parsed = RuntimeParityShadowInputV1.model_validate(
        {
            "schemaVersion": "unified-runtime-shadow-input.v1",
            "runManifest": manifest.model_dump(mode="json", by_alias=True),
            "effectiveRuntimePlan": plan.model_dump(mode="json", by_alias=True),
            **_portfolio_risk_bundle(),
        }
    )

    payload = project_runtime_portfolio_risk_shadow(parsed)
    assert payload is not None
    assert payload[0]["overallOutcome"] == "BLOCK"
    assert payload[0]["shadow"] is True
    assert payload[0]["enforced"] is False
    assert compute_runtime_portfolio_risk_input_hash(parsed) is not None


def test_shadow_input_binds_u2a_observations_without_expanding_execution() -> None:
    request_payload = effective_plan_request_payload()
    primary = request_payload["instruments"][0]
    request_payload["instruments"].append(
        {
            **primary,
            "instrumentId": "future:MES:202609:CME",
            "displaySymbol": "MESU6",
            "rootSymbol": "MES",
            "contractMultiplier": "5",
        }
    )
    primary_binding = request_payload["bindingSnapshots"][0]
    request_payload["bindingSnapshots"].append(
        {
            **primary_binding,
            "bindingId": "binding:mes:simulation:v1",
            "instrumentId": "future:MES:202609:CME",
            "brokerSymbol": "MESU6",
        }
    )
    request = EffectiveRuntimePlanCompileRequestV1.model_validate(request_payload)
    plan = compile_effective_runtime_plan_shadow(request)
    _, base_manifest = _plan_and_manifest()
    manifest = base_manifest.model_copy(
        update={
            "effective_runtime_plan_id": plan.plan_id,
            "effective_runtime_plan_hash": plan.plan_hash,
            "instrument_metadata_versions": {
                "future:MNQ:202609:CME": 4,
                "future:MES:202609:CME": 4,
            },
        }
    )
    manifest = manifest.model_copy(update={"manifest_hash": manifest.compute_manifest_hash()})
    subscriptions = [
        {
            "schemaVersion": "market-data-subscription.v2",
            "subscriptionId": "bars:mnq:5m",
            "instrumentId": "future:MNQ:202609:CME",
            "role": "primary",
            "dataType": "bars",
            "timeframe": "5m",
            "priceField": "trade",
            "calendarId": "CME_EQUITY_INDEX",
            "realtimeRequired": True,
            "freshnessLimit": "10m",
            "alignmentPolicy": "primary_clock",
        },
        {
            "schemaVersion": "market-data-subscription.v2",
            "subscriptionId": "bars:mes:1h",
            "instrumentId": "future:MES:202609:CME",
            "role": "reference",
            "dataType": "bars",
            "timeframe": "1h",
            "priceField": "trade",
            "calendarId": "CME_EQUITY_INDEX",
            "realtimeRequired": True,
            "freshnessLimit": "2h",
            "alignmentPolicy": "last_closed_bar",
        },
    ]
    payload = {
        "schemaVersion": "unified-runtime-shadow-input.v1",
        "runManifest": manifest.model_dump(mode="json", by_alias=True, exclude_none=True),
        "effectiveRuntimePlan": plan.model_dump(mode="json", by_alias=True, exclude_none=True),
        "instrumentRefs": [
            item.model_dump(mode="json", by_alias=True, exclude_none=True)
            for item in request.instruments
        ],
        "multiAssetDataPlan": {
            "schemaVersion": "multi-asset-data-plan.v2",
            "universe": {
                "schemaVersion": "strategy-universe.v2",
                "observationUniverse": ["future:MNQ:202609:CME", "future:MES:202609:CME"],
                "decisionUniverse": ["future:MNQ:202609:CME"],
                "executionUniverse": ["future:MNQ:202609:CME"],
            },
            "subscriptions": subscriptions,
        },
    }

    parsed = RuntimeParityShadowInputV1.model_validate(payload)
    assert parsed.multi_asset_data_plan is not None
    assert parsed.multi_asset_data_plan.universe.execution_universe == ["future:MNQ:202609:CME"]
    artifact = build_runtime_parity_artifact(
        artifact_id="parity:simulation:u2a",
        run_manifest=manifest,
        effective_plan=plan,
        runner_environment="simulation",
        layer_payloads=_layer_payloads(),
        evidence_levels={layer: "exact" for layer in REQUIRED_PARITY_LAYERS},
        captured_at="2026-08-02T00:00:00Z",
        multi_asset_data_plan=parsed.multi_asset_data_plan,
    )
    assert artifact.multi_asset_data_plan_hash is not None
    legacy_identity_artifact = build_runtime_parity_artifact(
        artifact_id="parity:simulation:u2a-legacy-identity",
        run_manifest=manifest,
        effective_plan=plan,
        runner_environment="simulation",
        layer_payloads=_layer_payloads(),
        evidence_levels={layer: "exact" for layer in REQUIRED_PARITY_LAYERS},
        captured_at="2026-08-02T00:00:00Z",
    )
    assert artifact.parity_input_hash != legacy_identity_artifact.parity_input_hash

    reference_order = deepcopy(payload)
    reference_order["orderIntents"] = [
        {
            "schemaVersion": "order-intent.v2",
            "intentId": "order-intent:mes:entry",
            "commandId": "command:mes:entry",
            "clientOrderId": "client-order:mes:entry",
            "strategyIntentId": "strategy-intent:mes:entry",
            "positionGroupId": "position-group:mes",
            "instrumentId": "future:MES:202609:CME",
            "executionTargetId": "execution-target:simulation:001",
            "side": "BUY",
            "quantityDecimal": "1",
            "orderType": "MARKET",
            "timeInForce": "DAY",
            "reduceOnly": False,
            "riskDecisionId": "risk-decision:mes:entry",
            "executionPolicyId": "execution-policy:simulation:001",
            "effectiveRuntimePlanHash": plan.plan_hash,
            "eventTime": "2026-08-02T00:00:01Z",
            "availableAt": "2026-08-02T00:00:01Z",
        }
    ]
    with pytest.raises(ValueError, match="outside executionUniverse"):
        RuntimeParityShadowInputV1.model_validate(reference_order)

    missing_refs = deepcopy(payload)
    missing_refs["instrumentRefs"] = missing_refs["instrumentRefs"][:1]
    with pytest.raises(ValueError, match="missing InstrumentRef.*MES"):
        RuntimeParityShadowInputV1.model_validate(missing_refs)

    missing_manifest_metadata = deepcopy(payload)
    missing_manifest_metadata["runManifest"]["instrumentMetadataVersions"].pop(
        "future:MES:202609:CME"
    )
    missing_manifest_metadata["runManifest"].pop("manifestHash")
    changed_manifest = RunManifestV1.model_validate(
        missing_manifest_metadata["runManifest"]
    ).with_computed_hash()
    missing_manifest_metadata["runManifest"] = changed_manifest.model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    with pytest.raises(ValueError, match="absent or drifted in RunManifest metadata"):
        RuntimeParityShadowInputV1.model_validate(missing_manifest_metadata)


def test_shadow_input_binds_mark_to_manifest_snapshot_and_instrument() -> None:
    plan, manifest = _plan_and_manifest()
    payload = {
        "schemaVersion": "unified-runtime-shadow-input.v1",
        "runManifest": manifest.model_dump(mode="json", by_alias=True, exclude_none=True),
        "effectiveRuntimePlan": plan.model_dump(mode="json", by_alias=True, exclude_none=True),
        "markObservation": {
            "schemaVersion": "runtime-mark-observation.v1",
            "instrumentId": "future:MNQ:202609:CME",
            "datasetSnapshotId": "snapshot:mnq:5m:v1",
            "markPriceDecimal": "103",
            "priceMultiplierDecimal": "2",
            "eventTime": "2026-08-02T00:05:00Z",
            "availableAt": "2026-08-02T00:05:01Z",
        },
    }

    parsed = RuntimeParityShadowInputV1.model_validate(payload)
    assert parsed.mark_observation is not None
    assert parsed.mark_observation.dataset_snapshot_id == "snapshot:mnq:5m:v1"

    outside_snapshot = deepcopy(payload)
    outside_snapshot["markObservation"]["datasetSnapshotId"] = "snapshot:mnq:1d:v1"
    with pytest.raises(ValueError, match="outside the RunManifest"):
        RuntimeParityShadowInputV1.model_validate(outside_snapshot)

    outside_instrument = deepcopy(payload)
    outside_instrument["markObservation"]["instrumentId"] = "future:ES:202609:CME"
    with pytest.raises(ValueError, match="outside RunManifest metadata"):
        RuntimeParityShadowInputV1.model_validate(outside_instrument)


def test_shadow_input_validates_optional_order_intents_against_effective_plan() -> None:
    plan, manifest = _plan_and_manifest()
    intent = {
        "schemaVersion": "order-intent.v2",
        "intentId": "order-intent:entry",
        "commandId": "command:entry",
        "clientOrderId": "client-order:entry",
        "strategyIntentId": "strategy-intent:entry",
        "positionGroupId": "position-group:mnq",
        "instrumentId": "future:MNQ:202609:CME",
        "executionTargetId": "execution-target:simulation:001",
        "side": "BUY",
        "quantityDecimal": "1",
        "orderType": "MARKET",
        "timeInForce": "DAY",
        "reduceOnly": False,
        "riskDecisionId": "risk-decision:entry",
        "executionPolicyId": "execution-policy:simulation:001",
        "effectiveRuntimePlanHash": plan.plan_hash,
        "eventTime": "2026-08-02T00:00:01Z",
        "availableAt": "2026-08-02T00:00:01Z",
    }
    payload = {
        "schemaVersion": "unified-runtime-shadow-input.v1",
        "runManifest": manifest.model_dump(mode="json", by_alias=True, exclude_none=True),
        "effectiveRuntimePlan": plan.model_dump(mode="json", by_alias=True, exclude_none=True),
        "orderIntents": [intent],
    }

    parsed = RuntimeParityShadowInputV1.model_validate(payload)
    assert parsed.order_intents[0].command_id == "command:entry"

    payload["fillCostObservations"] = [
        {
            "schemaVersion": "runtime-fill-cost-observation.v1",
            "commandId": "command:entry",
            "clientOrderId": "client-order:entry",
            "instrumentId": "future:MNQ:202609:CME",
            "costProfileId": "cost:default:v1",
            "fillOrdinal": 0,
            "side": "BUY",
            "quantityDecimal": "1",
            "referencePriceDecimal": "100",
            "fillPriceDecimal": "100.25",
            "priceMultiplierDecimal": "2",
            "benchmarkType": "model_reference",
            "eventTime": "2026-08-02T00:00:02Z",
            "availableAt": "2026-08-02T00:00:02Z",
        }
    ]
    parsed = RuntimeParityShadowInputV1.model_validate(payload)
    assert parsed.fill_cost_observations[0].fill_ordinal == 0

    drifted_cost = deepcopy(payload)
    drifted_cost["fillCostObservations"][0]["costProfileId"] = "cost:other:v1"
    with pytest.raises(ValueError, match="does not match EffectiveRuntimePlan"):
        RuntimeParityShadowInputV1.model_validate(drifted_cost)

    payload["orderIntents"] = [
        intent,
        {
            **intent,
            "intentId": "order-intent:second",
            "commandId": "command:second",
            "clientOrderId": "client-order:second",
        },
    ]
    with pytest.raises(ValueError, match="identities must be unique"):
        RuntimeParityShadowInputV1.model_validate(payload)

    payload["orderIntents"] = [{**intent, "executionTargetId": "execution-target:other"}]
    with pytest.raises(ValueError, match="absent from EffectiveRuntimePlan"):
        RuntimeParityShadowInputV1.model_validate(payload)


def test_shadow_input_rejects_manifest_profile_drift_from_effective_plan() -> None:
    plan, manifest = _plan_and_manifest()
    drifted = manifest.model_copy(update={"fill_model_version": "fill:other:v1"})
    drifted = drifted.model_copy(
        update={"manifest_hash": drifted.compute_manifest_hash()}
    )

    with pytest.raises(ValueError, match="fill profile does not match"):
        RuntimeParityShadowInputV1.model_validate(
            {
                "schemaVersion": "unified-runtime-shadow-input.v1",
                "runManifest": drifted.model_dump(
                    mode="json", by_alias=True, exclude_none=True
                ),
                "effectiveRuntimePlan": plan.model_dump(
                    mode="json", by_alias=True, exclude_none=True
                ),
            }
        )


def test_shadow_input_verifies_all_profile_snapshot_content_against_plan_refs() -> None:
    snapshots = [
        build_runtime_model_profile_snapshot(
            kind=kind,
            profile_id=profile_id,
            version="1",
            config=config,
        )
        for kind, profile_id, config in (
            ("fee", "fee:ibkr:v1", {"commissionModel": "IBKR_DEFAULT"}),
            ("cost", "cost:default:v1", {"slippageTicks": [0, 1, 2]}),
            ("fill", "fill:next-bar:v1", {"fillModel": "next_bar_open"}),
            ("execution", "execution:sim:v1", {"defaultQuantity": 1}),
        )
    ]
    request_payload = effective_plan_request_payload()
    request_payload["profileRefs"] = [
        snapshot.to_ref().model_dump(mode="json", by_alias=True)
        for snapshot in snapshots
    ]
    plan = compile_effective_runtime_plan_shadow(
        EffectiveRuntimePlanCompileRequestV1.model_validate(request_payload)
    )
    _, manifest = _plan_and_manifest()
    manifest = manifest.model_copy(
        update={"effective_runtime_plan_hash": plan.plan_hash}
    )
    manifest = manifest.model_copy(
        update={"manifest_hash": manifest.compute_manifest_hash()}
    )
    payload = {
        "schemaVersion": "unified-runtime-shadow-input.v1",
        "runManifest": manifest.model_dump(mode="json", by_alias=True, exclude_none=True),
        "effectiveRuntimePlan": plan.model_dump(mode="json", by_alias=True, exclude_none=True),
        "profileSnapshots": [
            snapshot.model_dump(mode="json", by_alias=True, exclude_none=True)
            for snapshot in snapshots
        ],
    }

    parsed = RuntimeParityShadowInputV1.model_validate(payload)
    assert {snapshot.kind for snapshot in parsed.profile_snapshots} == {
        "fee",
        "cost",
        "fill",
        "execution",
    }

    payload["profileSnapshots"] = payload["profileSnapshots"][:-1]
    with pytest.raises(ValueError, match="must contain fee, cost, fill, and execution"):
        RuntimeParityShadowInputV1.model_validate(payload)


def test_shadow_input_rejects_unknown_fields_and_cross_environment_pair() -> None:
    plan, manifest = _plan_and_manifest()
    payload = {
        "schemaVersion": "unified-runtime-shadow-input.v1",
        "runManifest": manifest.model_dump(mode="json", by_alias=True, exclude_none=True),
        "effectiveRuntimePlan": plan.model_dump(mode="json", by_alias=True, exclude_none=True),
        "fallback": True,
    }
    with pytest.raises(ValueError, match="extra_forbidden"):
        RuntimeParityShadowInputV1.model_validate(payload)

    mismatched_manifest = manifest.model_copy(update={"environment": "backtest"})
    mismatched_manifest = mismatched_manifest.model_copy(
        update={"manifest_hash": mismatched_manifest.compute_manifest_hash()}
    )
    payload.pop("fallback")
    payload["runManifest"] = mismatched_manifest.model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    with pytest.raises(ValueError, match="environments do not match"):
        RuntimeParityShadowInputV1.model_validate(payload)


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


def test_parity_comparison_matches_runner_neutral_input_across_environments() -> None:
    simulation_plan, simulation_manifest = _plan_and_manifest()
    paper_request = deepcopy(effective_plan_request_payload())
    paper_request.update(
        {
            "planId": "runtime-plan:paper:001",
            "environment": "paper",
            "deploymentId": "deployment:paper:001",
            "accountId": "account:paper:001",
        }
    )
    paper_request["bindingSnapshots"][0].update(
        {
            "bindingId": "binding:mnq:paper:v1",
            "executionTargetId": "execution-target:paper:001",
            "marketDataTargetId": "market-data-target:paper:001",
            "adapterId": "adapter:paper:v1",
        }
    )
    paper_profile_ids = {
        "fee": "fee:paper:v1",
        "cost": "cost:paper:v1",
        "fill": "fill:paper:v1",
        "execution": "execution:paper:v1",
    }
    for profile in paper_request["profileRefs"]:
        profile["profileId"] = paper_profile_ids[profile["kind"]]
    paper_plan = compile_effective_runtime_plan_shadow(
        EffectiveRuntimePlanCompileRequestV1.model_validate(paper_request)
    )
    paper_manifest_payload = simulation_manifest.model_dump(
        mode="json", by_alias=True, exclude_none=True
    )
    paper_manifest_payload.pop("manifestHash")
    paper_manifest_payload.update(
        {
            "runId": "run:parity:paper:001",
            "environment": "paper",
            "clockMode": "wall_clock",
            "effectiveRuntimePlanId": paper_plan.plan_id,
            "effectiveRuntimePlanHash": paper_plan.plan_hash,
            "feeProfileRef": paper_profile_ids["fee"],
            "costModelVersion": paper_profile_ids["cost"],
            "fillModelVersion": paper_profile_ids["fill"],
            "executionModelVersion": paper_profile_ids["execution"],
        }
    )
    paper_manifest = RunManifestV1.model_validate(
        paper_manifest_payload
    ).with_computed_hash()
    levels = {layer: "native_trace" for layer in REQUIRED_PARITY_LAYERS}
    simulation = build_runtime_parity_artifact(
        artifact_id="parity:simulation:runner-neutral",
        run_manifest=simulation_manifest,
        effective_plan=simulation_plan,
        runner_environment="simulation",
        layer_payloads=_layer_payloads(),
        evidence_levels=levels,
        captured_at="2026-08-02T00:00:00Z",
    )
    paper = build_runtime_parity_artifact(
        artifact_id="parity:paper:runner-neutral",
        run_manifest=paper_manifest,
        effective_plan=paper_plan,
        runner_environment="paper",
        layer_payloads=_layer_payloads(),
        evidence_levels=levels,
        captured_at="2026-08-02T00:00:00Z",
    )

    comparison = compare_runtime_parity_artifacts(simulation, paper)

    assert simulation.run_manifest_hash != paper.run_manifest_hash
    assert simulation.effective_runtime_plan_hash != paper.effective_runtime_plan_hash
    assert simulation.parity_input_hash == paper.parity_input_hash
    assert comparison.identity_matches is True
    assert comparison.comparable is True
    assert comparison.behavior_matches is True
    assert all(item.status == "MATCH" for item in comparison.layer_diffs)

    drifted_input = paper.model_copy(
        update={"parity_input_hash": "f" * 64, "artifact_hash": None}
    ).with_computed_hash()
    drifted_comparison = compare_runtime_parity_artifacts(
        simulation,
        drifted_input,
    )
    assert drifted_comparison.identity_matches is False
    assert drifted_comparison.comparable is False
    assert drifted_comparison.behavior_matches is False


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


def test_runner_parity_value_canonicalizes_decimal_float_time_and_key_order() -> None:
    first = canonicalize_runtime_parity_value(
        {
            "z": 1.2500,
            "at": datetime(2026, 8, 2, 8, 30, tzinfo=UTC),
            "nested": {"quantity": Decimal("1.000"), "active": True},
        }
    )
    second = canonicalize_runtime_parity_value(
        {
            "nested": {"active": True, "quantity": Decimal("1")},
            "at": "2026-08-02T08:30:00Z",
            "z": Decimal("1.25"),
        }
    )

    assert first == second
    assert list(first) == ["at", "nested", "z"]


def test_runtime_feature_trace_keeps_mtf_outputs_but_removes_run_timing() -> None:
    first = canonicalize_runtime_feature_trace(
        [
            {
                "nodeId": "features_1h",
                "nodeType": "feature.indicator_pack",
                "output": {
                    "timeframe": "1h",
                    "data": [{"timestamp": "2026-08-02T00:00:00Z", "rsi": 55.0}],
                },
                "durationMs": 99,
                "cacheHit": False,
            },
            {
                "nodeId": "features_5m",
                "nodeType": "feature.indicator_pack",
                "output": {"timeframe": "5m", "data": [{"rsi": Decimal("50")}]},
            },
        ]
    )
    second = canonicalize_runtime_feature_trace(
        [
            {
                "nodeId": "features_5m",
                "nodeType": "feature.indicator_pack",
                "output": {"data": [{"rsi": 50.0}], "timeframe": "5m"},
            },
            {
                "nodeId": "features_1h",
                "nodeType": "feature.indicator_pack",
                "output": {
                    "data": [{"rsi": Decimal("55"), "timestamp": "2026-08-02T00:00:00Z"}],
                    "timeframe": "1h",
                },
            },
        ]
    )

    assert first == second
    assert [item["nodeId"] for item in first] == ["features_1h", "features_5m"]

    with pytest.raises(ValueError, match="node identity must be unique"):
        canonicalize_runtime_feature_trace([first[0], first[0]])


def test_runtime_feature_trace_merges_chunk_rows_and_rejects_conflicts() -> None:
    def observation(rows: list[dict]) -> dict:
        return {
            "nodeId": "features_1h",
            "nodeType": "feature.indicator_pack",
            "output": {
                "type": "feature_set",
                "data": {
                    "featureRows": rows,
                    "latest": rows[-1],
                    "rows": len(rows),
                },
                "meta": {"featureNames": ["rsi"], "indicatorConfig": {"timeframe": "1h"}},
                "artifacts": {"bars": [{"ignoredByFeatureParity": True}]},
                "stats": {"rows": len(rows)},
            },
        }

    first_row = {
        "timestamp": "2026-08-02T00:00:00Z",
        "symbol": "MNQ",
        "timeframe": "1h",
        "rsi": 50.0,
    }
    second_row = {
        "timestamp": "2026-08-02T01:00:00Z",
        "symbol": "MNQ",
        "timeframe": "1h",
        "rsi": Decimal("55"),
    }
    full = canonicalize_runtime_feature_trace(
        [observation([first_row, second_row])]
    )
    chunked = canonicalize_runtime_feature_trace(
        [observation([second_row]), observation([first_row, second_row])]
    )

    assert full == chunked
    assert full[0]["output"]["data"]["featureRows"] == [
        {**first_row, "rsi": "50"},
        {**second_row, "rsi": "55"},
    ]
    assert "artifacts" not in full[0]["output"]

    conflicting = {**second_row, "rsi": 60}
    with pytest.raises(ValueError, match="conflict at the same semantic identity"):
        canonicalize_runtime_feature_trace(
            [observation([second_row]), observation([conflicting])]
        )


def test_runtime_order_trace_normalizes_simulation_and_paper_envelopes() -> None:
    identity = {
        "intentId": "order-intent:entry",
        "commandId": "command:entry",
        "clientOrderId": "client-order:entry",
        "strategyIntentId": "strategy-intent:entry",
        "instrumentId": "future:MNQ:202609:CME",
        "side": "BUY",
        "quantityDecimal": "1",
        "reduceOnly": False,
    }
    simulation = canonicalize_runtime_order_trace(
        [
            {
                **identity,
                "eventId": "simulation-order:123",
                "executionTargetId": "execution-target:simulation:001",
                "status": "simulated",
                "timestamp": "2026-08-02T00:00:01.500000Z",
            }
        ]
    )
    paper = canonicalize_runtime_order_trace(
        [
            {
                **identity,
                "adapterOrderId": "ibkr-order:456",
                "executionTargetId": "execution-target:paper:001",
                "status": "Filled",
                "orderTimestamp": "2026-08-02T00:00:01.500000+00:00",
            }
        ]
    )

    assert simulation == paper
    assert simulation[0]["status"] == "ACCEPTED"
    assert "eventId" not in simulation[0]
    assert "executionTargetId" not in simulation[0]

    with pytest.raises(ValueError, match="command/client identity must be unique"):
        canonicalize_runtime_order_trace([simulation[0], simulation[0]])


def test_runtime_fill_trace_normalizes_runner_execution_envelopes() -> None:
    identity = {
        "intentId": "order-intent:entry",
        "commandId": "command:entry",
        "clientOrderId": "client-order:entry",
        "strategyIntentId": "strategy-intent:entry",
        "instrumentId": "future:MNQ:202609:CME",
        "side": "BUY",
        "reduceOnly": False,
    }
    simulation = canonicalize_runtime_fill_trace(
        [
            {
                **identity,
                "fillId": "simulation-fill:123",
                "tradeId": "simulation-trade:123",
                "executionTargetId": "execution-target:simulation:001",
                "quantity": 1.0,
                "price": 100.0,
                "commission": 0.62,
                "pointValue": 2,
                "timestamp": "2026-08-02T00:00:02Z",
            }
        ]
    )
    paper = canonicalize_runtime_fill_trace(
        [
            {
                **identity,
                "fillId": "ibkr-execution:456",
                "orderId": 99,
                "adapterId": "ibkr_paper",
                "quantityDecimal": "1",
                "priceDecimal": "100.00",
                "feeDecimal": "0.620",
                "priceMultiplierDecimal": "2.0",
                "eventTime": "2026-08-02T00:00:02+00:00",
            }
        ]
    )

    assert simulation == paper
    assert simulation[0]["priceDecimal"] == "100"
    assert "fillId" not in simulation[0]
    assert "executionTargetId" not in simulation[0]

    with pytest.raises(ValueError, match="complete V2 logical identity"):
        canonicalize_runtime_fill_trace(
            [{key: value for key, value in simulation[0].items() if key != "commandId"}]
        )


def test_fill_cost_attribution_reconciles_explicit_benchmark_evidence() -> None:
    fill = {
        "intentId": "order-intent:entry",
        "commandId": "command:entry",
        "clientOrderId": "client-order:entry",
        "strategyIntentId": "strategy-intent:entry",
        "instrumentId": "future:MNQ:202609:CME",
        "side": "BUY",
        "reduceOnly": False,
        "quantityDecimal": "1",
        "priceDecimal": "100.25",
        "feeDecimal": "0.62",
        "priceMultiplierDecimal": "2",
        "eventTime": "2026-08-02T00:00:02Z",
    }
    observation = {
        "schemaVersion": "runtime-fill-cost-observation.v1",
        "commandId": "command:entry",
        "clientOrderId": "client-order:entry",
        "instrumentId": "future:MNQ:202609:CME",
        "costProfileId": "cost:default:v1",
        "fillOrdinal": 0,
        "side": "BUY",
        "quantityDecimal": "1",
        "referencePriceDecimal": "100",
        "fillPriceDecimal": "100.25",
        "priceMultiplierDecimal": "2",
        "benchmarkType": "model_reference",
        "eventTime": "2026-08-02T00:00:02Z",
        "availableAt": "2026-08-02T00:00:02Z",
    }

    result = project_runtime_fill_cost_attribution([observation], fills=[fill])

    assert result["slippageEvidence"] == "native_trace"
    assert result["marketImpactEvidence"] == "missing"
    assert result["totalSlippageCostDecimal"] == "0.5"
    assert result["fills"][0]["adverseSlippagePriceDecimal"] == "0.25"

    with_impact = project_runtime_fill_cost_attribution(
        [{**observation, "marketImpactCostDecimal": "0"}],
        fills=[fill],
    )
    assert with_impact["marketImpactEvidence"] == "native_trace"
    assert with_impact["totalMarketImpactCostDecimal"] == "0"

    drifted = {**observation, "fillPriceDecimal": "100.5"}
    with pytest.raises(ValueError, match="does not reconcile"):
        project_runtime_fill_cost_attribution([drifted], fills=[fill])
    with pytest.raises(ValueError, match="at least one explicit observation"):
        project_runtime_fill_cost_attribution([], fills=[])


def test_shadow_input_expected_feature_nodes_are_strict_and_unique() -> None:
    plan, manifest = _plan_and_manifest()
    payload = {
        "schemaVersion": "unified-runtime-shadow-input.v1",
        "runManifest": manifest.model_dump(mode="json", by_alias=True, exclude_none=True),
        "effectiveRuntimePlan": plan.model_dump(
            mode="json", by_alias=True, exclude_none=True
        ),
    }
    payload["expectedFeatureNodes"] = [
        {"nodeId": "feature:fast", "nodeType": "feature.indicator_pack"}
    ]

    parsed = RuntimeParityShadowInputV1.model_validate(payload)

    assert parsed.expected_feature_nodes[0].node_id == "feature:fast"

    payload["expectedFeatureNodes"].append(dict(payload["expectedFeatureNodes"][0]))
    with pytest.raises(ValueError, match="must be unique"):
        RuntimeParityShadowInputV1.model_validate(payload)

    payload["expectedFeatureNodes"] = [
        {"nodeId": "decision:entry", "nodeType": "decision.signal_rule"}
    ]
    with pytest.raises(ValueError, match=r"feature\.\*"):
        RuntimeParityShadowInputV1.model_validate(payload)


def test_runtime_signal_trace_removes_only_runner_identity_and_preserves_mtf() -> None:
    backtest = canonicalize_runtime_signal_trace(
        [
            {
                "timestamp": "2026-08-01T14:30:00Z",
                "symbol": "MNQ",
                "timeframe": "1h",
                "action": "BUY",
                "score": 0.75,
                "quantity": 1,
            }
        ]
    )
    simulation = canonicalize_runtime_signal_trace(
        [
            {
                "replaySource": "optimized_strategy_replay",
                "experimentId": "baseline",
                "action": "BUY",
                "score": Decimal("0.75"),
                "quantity": 1.0,
                "symbol": "MNQ",
                "timeframe": "1h",
                "timestamp": "2026-08-01T14:30:00Z",
                "_runnerInternal": "ignored",
            }
        ]
    )

    assert backtest == simulation
    assert backtest[0]["timeframe"] == "1h"
    assert backtest[0]["timestamp"] == "2026-08-01T14:30:00Z"
    assert backtest[0]["quantity"] == "1"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), object()])
def test_runner_parity_value_rejects_noncanonical_values(value: object) -> None:
    with pytest.raises(ValueError, match="finite|unsupported"):
        canonicalize_runtime_parity_value(value)


def test_runner_parity_value_rejects_naive_datetime() -> None:
    with pytest.raises(ValueError, match="UTC offset"):
        canonicalize_runtime_parity_value(datetime(2026, 8, 2, 8, 30))


def test_simulation_and_paper_risk_envelopes_have_same_canonical_trace() -> None:
    simulation = canonicalize_runtime_risk_decision_trace(
        [
            {
                "experimentId": "baseline",
                "timestamp": "2026-08-01T14:30:00Z",
                "symbol": "MNQ",
                "side": "BUY",
                "decision": "block",
                "reasons": ["daily trade limit reached"],
                "ruleResults": [
                    {
                        "ruleId": "max_daily_trades",
                        "decision": "block",
                        "reasons": ["daily trade limit reached"],
                        "metrics": {"currentTrades": 3, "maxTradesPerDay": 3},
                    }
                ],
                "signal": {"quantity": 1.0},
            }
        ]
    )
    paper = canonicalize_runtime_risk_decision_trace(
        [
            {
                "event_name": "risk.checked",
                "occurred_at": "2026-08-01T14:30:01Z",
                "payload": {
                    "timestamp": "2026-08-01T14:30:00+00:00",
                    "symbol": "mnq",
                    "side": "buy",
                    "quantity": Decimal("1"),
                    "riskDecision": "BLOCK",
                    "reason": "daily trade limit reached",
                    "events": [
                        {
                            "id": "max_daily_trades",
                            "message": "daily trade limit reached",
                            "metrics": {
                                "maxTradesPerDay": 3,
                                "currentTrades": 3,
                                "workflowId": "paper-runner-only",
                                "decisionTraceId": "trace:paper:001",
                            },
                        }
                    ],
                },
            }
        ]
    )

    assert simulation == paper
    assert simulation[0]["timestamp"] == "2026-08-01T14:30:00Z"
