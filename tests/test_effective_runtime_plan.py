from __future__ import annotations

from copy import deepcopy

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.effective_runtime_plan import (
    EffectiveRuntimePlanCompileRequestV1,
    EffectiveRuntimePlanV1,
    compile_effective_runtime_plan_shadow,
)
from ati_shared_sdk.common.schemas import UnifiedRuntimeContractError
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
