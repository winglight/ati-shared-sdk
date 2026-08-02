from __future__ import annotations

from copy import deepcopy

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.factor_evidence_registry import (
    build_factor_model_registry,
    build_strategy_exposure_profile,
    validate_factor_registry_against_risk_inputs,
)
from ati_shared_sdk.common.portfolio_recommendation import (
    CounterfactualPortfolioEvidenceV1,
    MarketOpportunitySnapshotV1,
    PortfolioRecommendationArtifactV1,
    PortfolioRecommendationCandidateV1,
    PortfolioRecommendationPolicyV1,
    evaluate_portfolio_recommendations,
)
from ati_shared_sdk.common.portfolio_roi import evaluate_portfolio_roi
from ati_shared_sdk.common.schemas import UnifiedRuntimeContractError
from test_u6_capital_allocation_roi import (
    _allocation_snapshot,
    _attribution_payload,
    _portfolio,
    _twr_periods,
)
from test_u6_factor_evidence_registry import (
    HASH_D,
    INSTRUMENT_ID,
    _evidence,
    _model_payloads,
    _plan,
    _risk_inputs,
)


def _registry():
    risk_inputs = _risk_inputs()
    models = _model_payloads(risk_inputs)
    models.append(
        {
            "schemaVersion": "factor-model-definition.v1",
            "modelId": "model:opportunity:u6",
            "modelVersion": "opportunity.u6.v1",
            "modelType": "opportunity",
            "methodologyId": "methodology:opportunity:deterministic",
            "methodologyVersion": "1",
            "coverageInstrumentIds": [INSTRUMENT_ID],
            "dataSnapshotHashes": [HASH_D],
            "asOf": "2026-08-02T07:00:00Z",
            "availableAt": "2026-08-02T07:01:01Z",
            "validThrough": "2026-08-03T07:01:00Z",
        }
    )
    registry = build_factor_model_registry(
        registry_id="factor-model-registry:u6:recommendation",
        registry_version=1,
        models=models,
        as_of="2026-08-02T07:01:01Z",
        available_at="2026-08-02T07:01:02Z",
    )
    return validate_factor_registry_against_risk_inputs(registry, risk_inputs)


def _profile():
    return build_strategy_exposure_profile(
        profile_id="strategy-exposure-profile:u6:recommendation",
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
        turnover_decimal="2",
        cost_sensitivity_decimal="0.2",
        capacity_decimal="100000",
        tail_risk_decimal="0.05",
        portfolio_marginal_contribution_decimal="0.01",
        as_of="2026-08-02T07:32:00Z",
        available_at="2026-08-02T07:32:01Z",
    )


def _allocation_and_roi():
    allocation = _allocation_snapshot()
    roi = evaluate_portfolio_roi(
        evaluation_id="portfolio-roi-evaluation:u6:recommendation",
        allocation_snapshot=allocation,
        attributions=[_attribution_payload()],
        twr_periods=_twr_periods(),
        evaluated_at="2026-08-02T08:03:00Z",
    )
    return allocation, roi


def _opportunity(*, confidence: str = "0.9") -> MarketOpportunitySnapshotV1:
    registry = _registry()
    model = next(item for item in registry.models if item.model_type == "opportunity")
    return MarketOpportunitySnapshotV1.model_validate(
        {
            "schemaVersion": "market-opportunity-snapshot.v1",
            "snapshotId": "market-opportunity:u6:001",
            "modelRegistryHash": registry.registry_hash,
            "opportunityModelId": model.model_id,
            "opportunityModelVersion": model.model_version,
            "opportunityModelHash": model.content_hash,
            "instrumentIds": [INSTRUMENT_ID],
            "scoresDecimal": {
                "regime": "0.8",
                "trend": "0.9",
                "mean_reversion": "0.2",
                "carry": "0.4",
                "volatility": "0.5",
                "term_structure": "0.3",
                "dispersion": "0.4",
                "liquidity_capacity": "0.9",
                "confidence": confidence,
            },
            "asOf": "2026-08-02T08:03:00Z",
            "availableAt": "2026-08-02T08:03:01Z",
            "validThrough": "2026-08-02T09:03:01Z",
        }
    ).with_computed_hash()


def _policy() -> PortfolioRecommendationPolicyV1:
    return PortfolioRecommendationPolicyV1.model_validate(
        {
            "schemaVersion": "portfolio-recommendation-policy.v1",
            "policyId": "portfolio-recommendation-policy:u6",
            "policyVersion": "1",
            "minimumSampleCount": 20,
            "minimumNetReturnDecimal": "0.02",
            "maximumDrawdownDecimal": "0.15",
            "maximumTailRiskDecimal": "0.2",
            "maximumCostSensitivityDecimal": "0.5",
            "minimumDiversificationBenefitDecimal": "0.01",
            "returnNormalizationDecimal": "0.2",
            "diversificationNormalizationDecimal": "0.1",
            "factorResearchMinimumConfidenceDecimal": "0.8",
            "weightsDecimal": {
                "return": "0.3",
                "diversification": "0.25",
                "cost_resilience": "0.15",
                "capacity": "0.15",
                "tail_risk": "0.15",
            },
        }
    ).with_computed_hash()


def _counterfactual(**updates) -> CounterfactualPortfolioEvidenceV1:
    allocation, roi = _allocation_and_roi()
    payload = {
        "schemaVersion": "counterfactual-portfolio-evidence.v1",
        "evidenceId": "counterfactual:u6:001",
        "strategyId": "strategy:u6:001",
        "strategyProfileHash": _profile().profile_hash,
        "effectiveRuntimePlanHash": _plan().plan_hash,
        "portfolioStateSnapshotHash": _portfolio().snapshot_hash,
        "capitalAllocationSnapshotHash": allocation.snapshot_hash,
        "portfolioRoiEvaluationHash": roi.evaluation_hash,
        "modelRegistryHash": _registry().registry_hash,
        "opportunitySnapshotHash": _opportunity().snapshot_hash,
        "methodologyId": "counterfactual:portfolio:pit",
        "methodologyVersion": "1",
        "sampleCount": 50,
        "proposedCapitalDecimal": "10000",
        "netReturnDecimal": "0.1",
        "maxDrawdownDecimal": "0.05",
        "diversificationBenefitDecimal": "0.08",
        "windowStart": "2026-01-01T00:00:00Z",
        "windowEnd": "2026-07-31T23:59:59Z",
        "availableAt": "2026-08-02T08:03:02Z",
    }
    payload.update(updates)
    return CounterfactualPortfolioEvidenceV1.model_validate(payload).with_computed_hash()


def _candidate(*, candidate_id: str = "candidate:u6:001", **counterfactual_updates):
    return PortfolioRecommendationCandidateV1(
        schemaVersion="portfolio-recommendation-candidate.v1",
        candidateId=candidate_id,
        effectivePlan=_plan(),
        strategyProfile=_profile(),
        validationEvidence=_evidence(),
        counterfactualEvidence=_counterfactual(**counterfactual_updates),
    )


def _evaluate(candidates, *, opportunity=None, decision_at="2026-08-02T08:04:00Z"):
    allocation, roi = _allocation_and_roi()
    return evaluate_portfolio_recommendations(
        artifact_id="portfolio-recommendation:u6:001",
        portfolio_snapshot=_portfolio(),
        allocation_snapshot=allocation,
        roi_evaluation=roi,
        registry=_registry(),
        opportunity=opportunity or _opportunity(),
        policy=_policy(),
        candidates=candidates,
        decision_at=decision_at,
    )


def test_u6_recommendation_selects_only_eligible_rank_one_without_authority() -> None:
    artifact = _evaluate([_candidate()])
    round_trip = PortfolioRecommendationArtifactV1.model_validate(
        artifact.model_dump(by_alias=True, mode="json")
    )

    assert artifact.recommendation_type == "STRATEGY_ALLOCATION_RECOMMENDATION"
    assert artifact.selected_candidate_id == "candidate:u6:001"
    assert artifact.assessments[0].verdict == "ELIGIBLE"
    assert artifact.assessments[0].rank == 1
    assert artifact.shadow is True
    assert artifact.allocation_authorized is False
    assert artifact.deployment_authorized is False
    assert artifact.verify_artifact_hash() is True
    assert round_trip == artifact


def test_u6_ranking_is_order_independent_and_uses_stable_candidate_tie_break() -> None:
    first = _candidate(candidate_id="candidate:u6:b")
    second = _candidate(candidate_id="candidate:u6:a")

    forward = _evaluate([first, second])
    reverse = _evaluate([second, first])

    assert forward.selected_candidate_id == "candidate:u6:a"
    assert reverse.selected_candidate_id == "candidate:u6:a"
    assert forward.artifact_hash == reverse.artifact_hash


def test_u6_blocked_candidates_are_never_ranked_as_least_bad() -> None:
    blocked = _candidate(sampleCount=2, netReturnDecimal="-0.1")

    factor_research = _evaluate([blocked])
    no_recommendation = _evaluate(
        [blocked],
        opportunity=_opportunity(confidence="0.2"),
    )

    assert factor_research.recommendation_type == "FACTOR_RESEARCH_RECOMMENDATION"
    assert factor_research.selected_candidate_id is None
    assert factor_research.assessments[0].verdict == "BLOCKED"
    assert factor_research.assessments[0].score_decimal is None
    assert factor_research.assessments[0].rank is None
    assert no_recommendation.recommendation_type == "NO_RECOMMENDATION"
    assert no_recommendation.selected_candidate_id is None


def test_u6_recommendation_blocks_future_pit_and_non_active_portfolio() -> None:
    with pytest.raises(UnifiedRuntimeContractError, match="after decisionAt"):
        _evaluate([_candidate()], decision_at="2026-08-02T08:03:00Z")

    allocation, roi = _allocation_and_roi()
    halted = _portfolio().model_copy(
        update={"operating_state": "HALTED", "snapshot_hash": None}
    ).with_computed_hash()
    with pytest.raises(UnifiedRuntimeContractError, match="ACTIVE"):
        evaluate_portfolio_recommendations(
            artifact_id="portfolio-recommendation:u6:halted",
            portfolio_snapshot=halted,
            allocation_snapshot=allocation,
            roi_evaluation=roi,
            registry=_registry(),
            opportunity=_opportunity(),
            policy=_policy(),
            candidates=[_candidate()],
            decision_at="2026-08-02T08:04:00Z",
        )


def test_u6_candidate_dependency_drift_returns_stable_blocking_gate() -> None:
    candidate = _candidate()
    drifted_counterfactual = candidate.counterfactual_evidence.model_copy(
        update={"portfolio_roi_evaluation_hash": "f" * 64, "evidence_hash": None}
    ).with_computed_hash()
    candidate = candidate.model_copy(
        update={"counterfactual_evidence": drifted_counterfactual}
    )

    artifact = _evaluate([candidate], opportunity=_opportunity(confidence="0.2"))

    assert artifact.recommendation_type == "NO_RECOMMENDATION"
    assert "counterfactual_dependency_mismatch" in artifact.assessments[0].gate_codes


def test_u6_recommendation_contracts_reject_float_and_authority_override() -> None:
    counterfactual = _counterfactual().model_dump(by_alias=True, mode="json")
    counterfactual["netReturnDecimal"] = 0.1
    with pytest.raises(ValidationError, match="float"):
        CounterfactualPortfolioEvidenceV1.model_validate(counterfactual)

    artifact = _evaluate([_candidate()]).model_dump(by_alias=True, mode="json")
    artifact["allocationAuthorized"] = True
    with pytest.raises(ValidationError, match="literal_error"):
        PortfolioRecommendationArtifactV1.model_validate(artifact)

    unknown = deepcopy(_policy().model_dump(by_alias=True, mode="json"))
    unknown["llmScore"] = "1"
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        PortfolioRecommendationPolicyV1.model_validate(unknown)
