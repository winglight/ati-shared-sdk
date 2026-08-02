from __future__ import annotations

from copy import deepcopy

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.effective_runtime_plan import (
    EffectiveRuntimePlanCompileRequestV1,
    compile_effective_runtime_plan_shadow,
)
from ati_shared_sdk.common.factor_evidence_registry import (
    FactorModelDefinitionV1,
    StrategyExposureProfileV1,
    StrategyValidationEvidenceV1,
    ValidationStageEvidenceV1,
    build_factor_model_registry,
    build_strategy_exposure_profile,
    validate_factor_registry_against_risk_inputs,
)
from ati_shared_sdk.common.portfolio_risk_evaluator import PortfolioRiskModelInputsV1
from ati_shared_sdk.common.schemas import UnifiedRuntimeContractError
from unified_runtime_fixtures import effective_plan_request_payload

INSTRUMENT_ID = "future:MNQ:202609:CME"
HASH_D = "d" * 64
HASH_E = "e" * 64


def _plan():
    return compile_effective_runtime_plan_shadow(
        EffectiveRuntimePlanCompileRequestV1.model_validate(
            effective_plan_request_payload()
        )
    )


def _risk_inputs() -> PortfolioRiskModelInputsV1:
    return PortfolioRiskModelInputsV1.model_validate(
        {
            "schemaVersion": "portfolio-risk-model-inputs.v1",
            "covarianceModelVersion": "covariance.u6.v1",
            "factorModelVersion": "factor.u6.v1",
            "covarianceMatrixDecimal": {INSTRUMENT_ID: {INSTRUMENT_ID: "0.04"}},
            "factorLoadingsDecimal": {INSTRUMENT_ID: {"trend": "1", "carry": "0.2"}},
            "varQuantileDecimal": "1.65",
            "expectedShortfallMultiplierDecimal": "2.06",
            "asOf": "2026-08-02T07:00:00Z",
            "availableAt": "2026-08-02T07:01:00Z",
            "validThrough": "2026-08-03T07:01:00Z",
        }
    ).with_computed_hash()


def _model_payloads(risk_inputs: PortfolioRiskModelInputsV1) -> list[dict[str, object]]:
    common = {
        "schemaVersion": "factor-model-definition.v1",
        "methodologyVersion": "1",
        "coverageInstrumentIds": [INSTRUMENT_ID],
        "dataSnapshotHashes": [HASH_D],
        "riskModelInputsHash": risk_inputs.content_hash,
        "asOf": "2026-08-02T07:00:00Z",
        "availableAt": "2026-08-02T07:01:01Z",
        "validThrough": "2026-08-03T07:01:00Z",
    }
    return [
        {
            **common,
            "modelId": "model:factor:u6",
            "modelVersion": "factor.u6.v1",
            "modelType": "factor",
            "methodologyId": "methodology:factor:linear",
            "factorIds": ["trend", "carry"],
        },
        {
            **common,
            "modelId": "model:covariance:u6",
            "modelVersion": "covariance.u6.v1",
            "modelType": "covariance",
            "methodologyId": "methodology:covariance:sample",
        },
    ]


def _registry():
    risk_inputs = _risk_inputs()
    registry = build_factor_model_registry(
        registry_id="factor-model-registry:u6",
        registry_version=1,
        models=_model_payloads(risk_inputs),
        as_of="2026-08-02T07:01:01Z",
        available_at="2026-08-02T07:01:02Z",
    )
    return validate_factor_registry_against_risk_inputs(registry, risk_inputs)


def _stage(stage: str, *, status: str = "PASS") -> dict[str, object]:
    payload: dict[str, object] = {
        "schemaVersion": "validation-stage-evidence.v1",
        "stage": stage,
        "status": status,
        "availableAt": "2026-08-02T07:30:00Z",
        "metricsDecimal": {"score": "0.8"},
    }
    if status != "NOT_RUN":
        payload.update(
            {
                "artifactId": f"artifact:{stage}:u6",
                "artifactHash": HASH_E,
                "windowStart": "2026-01-01T00:00:00Z",
                "windowEnd": "2026-07-31T23:59:59Z",
            }
        )
    if stage == "purged_walk_forward":
        payload.update({"purged": True, "embargoSeconds": 86400})
    return payload


def _evidence(*, omit_stage: str | None = None, failed_stage: str | None = None):
    stages = [
        "data_quality",
        "purged_walk_forward",
        "cost_stress",
        "portfolio_risk",
        "simulation",
        "execution_shadow",
        "paper_stability",
        "live_canary",
    ]
    evidence = StrategyValidationEvidenceV1.model_validate(
        {
            "schemaVersion": "strategy-validation-evidence.v1",
            "evidenceId": "strategy-validation-evidence:u6:001",
            "strategyId": "strategy:u6:001",
            "workflowId": "workflow:single-asset",
            "workflowVersion": 3,
            "effectiveRuntimePlanHash": _plan().plan_hash,
            "stages": [
                _stage(stage, status="FAIL" if stage == failed_stage else "PASS")
                for stage in stages
                if stage != omit_stage
            ],
            "availableAt": "2026-08-02T07:31:00Z",
        }
    )
    return evidence.with_computed_hash()


def test_u6_factor_registry_binds_u3_versions_coverage_and_hash() -> None:
    registry = _registry()

    assert registry.verify_registry_hash() is True
    assert [item.model_type for item in registry.models] == ["covariance", "factor"]
    assert all(item.content_hash for item in registry.models)


def test_u6_factor_registry_rejects_version_coverage_and_input_hash_drift() -> None:
    risk_inputs = _risk_inputs()
    wrong_version = _model_payloads(risk_inputs)
    wrong_version[0]["modelVersion"] = "factor.u6.v2"
    registry = build_factor_model_registry(
        registry_id="factor-model-registry:u6:wrong",
        registry_version=1,
        models=wrong_version,
        as_of="2026-08-02T07:01:01Z",
        available_at="2026-08-02T07:01:02Z",
    )
    with pytest.raises(UnifiedRuntimeContractError, match="version"):
        validate_factor_registry_against_risk_inputs(registry, risk_inputs)

    drifted = risk_inputs.model_copy(update={"content_hash": "f" * 64})
    with pytest.raises(UnifiedRuntimeContractError, match="hash-valid"):
        validate_factor_registry_against_risk_inputs(_registry(), drifted)


def test_u6_strategy_evidence_requires_purged_embargo_and_complete_research_chain() -> None:
    assert _evidence().research_eligible is True
    assert _evidence(omit_stage="cost_stress").research_eligible is False
    assert _evidence(failed_stage="execution_shadow").research_eligible is False

    invalid = _stage("purged_walk_forward")
    invalid.pop("embargoSeconds")
    with pytest.raises(ValidationError, match="embargoSeconds"):
        ValidationStageEvidenceV1.model_validate(invalid)


def test_u6_strategy_exposure_profile_binds_plan_registry_and_evidence() -> None:
    profile = build_strategy_exposure_profile(
        profile_id="strategy-exposure-profile:u6:001",
        strategy_id="strategy:u6:001",
        effective_plan=_plan(),
        registry=_registry(),
        validation_evidence=_evidence(),
        observation_instrument_ids=[INSTRUMENT_ID],
        execution_instrument_ids=[INSTRUMENT_ID],
        factor_loadings_decimal={"carry": "0.2", "trend": "0.8"},
        regime_oos_performance=[
            {
                "regimeId": "trend-up",
                "sampleCount": 30,
                "netReturnDecimal": "0.12",
                "maxDrawdownDecimal": "0.04",
            }
        ],
        turnover_decimal="2.5",
        cost_sensitivity_decimal="0.3",
        capacity_decimal="1000000",
        tail_risk_decimal="0.08",
        portfolio_marginal_contribution_decimal="0.01",
        as_of="2026-08-02T07:32:00Z",
        available_at="2026-08-02T07:32:01Z",
    )
    round_trip = StrategyExposureProfileV1.model_validate(
        profile.model_dump(by_alias=True, mode="json")
    )

    assert profile.research_eligible is True
    assert profile.profile_hash is not None
    assert round_trip == profile


def test_u6_strategy_profile_rejects_unregistered_factors_and_future_evidence() -> None:
    kwargs = {
        "profile_id": "strategy-exposure-profile:u6:invalid",
        "strategy_id": "strategy:u6:001",
        "effective_plan": _plan(),
        "registry": _registry(),
        "validation_evidence": _evidence(),
        "observation_instrument_ids": [INSTRUMENT_ID],
        "execution_instrument_ids": [INSTRUMENT_ID],
        "factor_loadings_decimal": {"trend": "1"},
        "regime_oos_performance": [],
        "turnover_decimal": "1",
        "cost_sensitivity_decimal": "0.1",
        "capacity_decimal": "1000",
        "tail_risk_decimal": "0.1",
        "portfolio_marginal_contribution_decimal": "0",
        "as_of": "2026-08-02T07:32:00Z",
        "available_at": "2026-08-02T07:32:01Z",
    }
    with pytest.raises(UnifiedRuntimeContractError, match="exactly cover"):
        build_strategy_exposure_profile(**kwargs)

    kwargs["factor_loadings_decimal"] = {"carry": "0", "trend": "1"}
    kwargs["as_of"] = "2026-08-02T07:00:00Z"
    with pytest.raises(UnifiedRuntimeContractError, match="cannot precede"):
        build_strategy_exposure_profile(**kwargs)


def test_u6_registry_and_evidence_reject_unknown_fields_and_binary_float() -> None:
    model = _model_payloads(_risk_inputs())[0]
    model["promotionAuthorized"] = True
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        FactorModelDefinitionV1.model_validate(model)

    stage = deepcopy(_stage("cost_stress"))
    stage["metricsDecimal"] = {"score": 0.8}
    with pytest.raises(ValidationError, match="float"):
        ValidationStageEvidenceV1.model_validate(stage)
