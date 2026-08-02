from __future__ import annotations

from copy import deepcopy

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.effective_runtime_plan import (
    EffectiveRuntimePlanCompileRequestV1,
    EffectiveRuntimePlanV1,
    compile_effective_runtime_plan_shadow,
    validate_u2a_multi_asset_data_plan,
)
from ati_shared_sdk.common.spec_layering import compile_spec_ownership_migration_preview
from ati_shared_sdk.common.schemas import (
    InstrumentRefV1,
    MultiAssetDataPlanV2,
    UnifiedRuntimeContractError,
)
from unified_runtime_fixtures import HASH_A, effective_plan_request_payload


def _request_payload() -> dict[str, object]:
    return effective_plan_request_payload()


def test_shadow_compiler_outputs_public_binding_profile_and_source_trace() -> None:
    request = EffectiveRuntimePlanCompileRequestV1.model_validate(_request_payload())

    plan = compile_effective_runtime_plan_shadow(request)

    assert plan.authority_mode == "shadow"
    assert plan.verify_plan_hash() is True
    assert plan.instrument_bindings[0].execution_target_id == "execution-target:simulation:001"
    assert plan.instrument_bindings[0].market_data_target_id == "market-data-target:cloud:001"
    assert [item.kind for item in plan.profile_refs] == ["cost", "execution", "fee", "fill"]
    assert {item.source_type for item in plan.source_trace} == {
        "workflow",
        "deployment_binding",
        "instrument_catalog",
        "instrument_binding",
        "policy_registry",
        "profile_registry",
    }
    rendered = plan.model_dump(by_alias=True, exclude_none=True)
    assert "secret" not in str(rendered).lower()
    assert "nativeParams" not in rendered


def test_shadow_plan_hash_is_order_independent_and_excludes_compiled_time() -> None:
    first_payload = _request_payload()
    second_payload = deepcopy(first_payload)
    second_payload["policyRefs"] = list(reversed(second_payload["policyRefs"]))
    second_payload["profileRefs"] = list(reversed(second_payload["profileRefs"]))
    second_payload["compiledAt"] = "2026-08-02T00:01:00Z"

    first = compile_effective_runtime_plan_shadow(
        EffectiveRuntimePlanCompileRequestV1.model_validate(first_payload)
    )
    second = compile_effective_runtime_plan_shadow(
        EffectiveRuntimePlanCompileRequestV1.model_validate(second_payload)
    )

    assert first.plan_hash == second.plan_hash


def _spec_ownership_preview(*, blocked: bool = False) -> dict[str, object]:
    request = _request_payload()
    preview = compile_spec_ownership_migration_preview(
        {
            "schemaVersion": "workflow-spec-layering-input.v1",
            "workflowId": request["workflowId"],
            "workflowVersion": request["workflowVersion"],
            "layeringMode": "legacy_v2",
            "riskSpec": {},
            "eeSpec": {},
            "orderSpec": {"unknownField": True} if blocked else {},
            "simulationSpec": {},
        }
    )
    return preview.model_dump(by_alias=True, mode="json")


def test_shadow_plan_binds_ready_spec_ownership_preview_with_source_trace() -> None:
    payload = _request_payload()
    payload["specOwnershipPreview"] = _spec_ownership_preview()

    plan = compile_effective_runtime_plan_shadow(
        EffectiveRuntimePlanCompileRequestV1.model_validate(payload)
    )

    assert plan.spec_ownership_preview is not None
    assert plan.spec_ownership_preview.status == "READY"
    trace = next(item for item in plan.source_trace if item.path == "specOwnershipPreview")
    assert trace.source_type == "workflow_spec_migration"
    assert trace.content_hash == plan.spec_ownership_preview.preview_hash


def test_effective_plan_rejects_blocked_spec_ownership_preview() -> None:
    payload = _request_payload()
    payload["specOwnershipPreview"] = _spec_ownership_preview(blocked=True)

    with pytest.raises(ValidationError, match="must be READY"):
        EffectiveRuntimePlanCompileRequestV1.model_validate(payload)


@pytest.mark.parametrize("missing_field", ["executionTargetId", "marketDataTargetId"])
def test_shadow_compiler_fails_closed_when_target_binding_is_incomplete(missing_field: str) -> None:
    payload = _request_payload()
    payload["bindingSnapshots"][0].pop(missing_field)
    request = EffectiveRuntimePlanCompileRequestV1.model_validate(payload)

    with pytest.raises(UnifiedRuntimeContractError, match="requires both"):
        compile_effective_runtime_plan_shadow(request)


def test_shadow_compiler_fails_closed_when_profile_is_missing() -> None:
    payload = _request_payload()
    payload["profileRefs"].pop()

    with pytest.raises(ValidationError, match="at least 4 items"):
        EffectiveRuntimePlanCompileRequestV1.model_validate(payload)


def test_shadow_compiler_fails_closed_when_policy_layer_is_missing() -> None:
    payload = _request_payload()
    payload["policyRefs"] = [
        item for item in payload["policyRefs"] if item["policyType"] != "asset_risk"
    ]
    request = EffectiveRuntimePlanCompileRequestV1.model_validate(payload)

    with pytest.raises(UnifiedRuntimeContractError, match="asset_risk"):
        compile_effective_runtime_plan_shadow(request)


def test_effective_plan_rejects_incorrect_declared_hash() -> None:
    plan = compile_effective_runtime_plan_shadow(
        EffectiveRuntimePlanCompileRequestV1.model_validate(_request_payload())
    )
    payload = plan.model_dump(by_alias=True, mode="json")
    payload["planHash"] = HASH_A

    with pytest.raises(ValidationError, match="planHash does not match"):
        EffectiveRuntimePlanV1.model_validate(payload)


def _u2a_compile_payload() -> dict[str, object]:
    payload = _request_payload()
    primary = payload["instruments"][0]
    reference = {
        **primary,
        "instrumentId": "future:MES:202609:CME",
        "displaySymbol": "MESU6",
        "rootSymbol": "MES",
        "contractMultiplier": "5",
    }
    payload["instruments"].append(reference)
    binding = payload["bindingSnapshots"][0]
    payload["bindingSnapshots"].append(
        {
            **binding,
            "bindingId": "binding:mes:simulation:v1",
            "instrumentId": "future:MES:202609:CME",
            "brokerSymbol": "MESU6",
        }
    )
    return payload


def _u2a_data_plan() -> MultiAssetDataPlanV2:
    common = {
        "schemaVersion": "market-data-subscription.v2",
        "dataType": "bars",
        "priceField": "trade",
        "calendarId": "CME_EQUITY_INDEX",
        "realtimeRequired": True,
        "freshnessLimit": "10m",
        "alignmentPolicy": "last_closed_bar",
    }
    return MultiAssetDataPlanV2.model_validate(
        {
            "schemaVersion": "multi-asset-data-plan.v2",
            "universe": {
                "schemaVersion": "strategy-universe.v2",
                "observationUniverse": ["future:MNQ:202609:CME", "future:MES:202609:CME"],
                "decisionUniverse": ["future:MNQ:202609:CME"],
                "executionUniverse": ["future:MNQ:202609:CME"],
            },
            "subscriptions": [
                {
                    **common,
                    "subscriptionId": "bars:mnq:5m",
                    "instrumentId": "future:MNQ:202609:CME",
                    "role": "primary",
                    "timeframe": "5m",
                },
                {
                    **common,
                    "subscriptionId": "bars:mes:1h",
                    "instrumentId": "future:MES:202609:CME",
                    "role": "reference",
                    "timeframe": "1h",
                },
            ],
        }
    )


def test_u2a_data_plan_is_bound_to_instrument_metadata_and_runtime_targets() -> None:
    request = EffectiveRuntimePlanCompileRequestV1.model_validate(_u2a_compile_payload())
    effective_plan = compile_effective_runtime_plan_shadow(request)

    assert validate_u2a_multi_asset_data_plan(
        _u2a_data_plan(),
        effective_plan,
        request.instruments,
    ) is not None


def test_u2a_data_plan_fails_closed_when_observation_instrument_ref_is_missing() -> None:
    request = EffectiveRuntimePlanCompileRequestV1.model_validate(_u2a_compile_payload())
    effective_plan = compile_effective_runtime_plan_shadow(request)

    with pytest.raises(UnifiedRuntimeContractError, match="missing InstrumentRef.*MES"):
        validate_u2a_multi_asset_data_plan(
            _u2a_data_plan(),
            effective_plan,
            [request.instruments[0]],
        )


def test_u2a_data_plan_fails_closed_when_instrument_metadata_drifts() -> None:
    request = EffectiveRuntimePlanCompileRequestV1.model_validate(_u2a_compile_payload())
    effective_plan = compile_effective_runtime_plan_shadow(request)
    changed_reference = InstrumentRefV1.model_validate(
        {
            **request.instruments[1].model_dump(by_alias=True, mode="json"),
            "contractMultiplier": "10",
        }
    )

    with pytest.raises(UnifiedRuntimeContractError, match="hash does not match.*MES"):
        validate_u2a_multi_asset_data_plan(
            _u2a_data_plan(),
            effective_plan,
            [request.instruments[0], changed_reference],
        )
