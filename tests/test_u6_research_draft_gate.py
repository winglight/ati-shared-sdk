from __future__ import annotations

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.research_draft_gate import (
    ResearchDraftGateDecisionV1,
    evaluate_research_draft_gate,
)
from test_u6_portfolio_recommendation import _candidate, _evaluate, _opportunity


def _gate(recommendation, selected_candidate):
    return evaluate_research_draft_gate(
        decision_id="research-draft-gate:u6:001",
        recommendation=recommendation,
        selected_candidate=selected_candidate,
        decision_at="2026-08-02T08:05:00Z",
    )


def test_u6_strategy_recommendation_allows_only_research_draft() -> None:
    candidate = _candidate()
    decision = _gate(_evaluate([candidate]), candidate)
    round_trip = ResearchDraftGateDecisionV1.model_validate(
        decision.model_dump(by_alias=True, mode="json")
    )

    assert decision.decision == "ALLOW_RESEARCH_DRAFT"
    assert decision.draft_type == "strategy"
    assert decision.allowed_actions == ["CREATE_RESEARCH_DRAFT"]
    assert decision.completed_stages == [
        "data_quality",
        "purged_walk_forward",
        "cost_stress",
        "portfolio_risk",
        "simulation",
        "execution_shadow",
        "paper_stability",
        "live_canary",
    ]
    assert decision.missing_stages == []
    assert decision.promotion_authorized is False
    assert decision.allocation_authorized is False
    assert decision.deployment_authorized is False
    assert decision.order_submission_authorized is False
    assert decision.verify_decision_hash() is True
    assert round_trip == decision


def test_u6_factor_recommendation_allows_factor_research_without_candidate() -> None:
    blocked = _candidate(sampleCount=2, netReturnDecimal="-0.1")
    recommendation = _evaluate([blocked])

    decision = _gate(recommendation, None)

    assert recommendation.recommendation_type == "FACTOR_RESEARCH_RECOMMENDATION"
    assert decision.decision == "RESEARCH_REQUIRED"
    assert decision.draft_type == "factor"
    assert decision.target_candidate_id is None
    assert decision.completed_stages == []
    assert len(decision.missing_stages) == 8


def test_u6_no_recommendation_and_candidate_mismatch_fail_closed() -> None:
    blocked = _candidate(sampleCount=2, netReturnDecimal="-0.1")
    no_recommendation = _evaluate(
        [blocked],
        opportunity=_opportunity(confidence="0.2"),
    )
    mismatch = _candidate(candidate_id="candidate:u6:other")

    no_recommendation_decision = _gate(no_recommendation, None)
    mismatch_decision = _gate(_evaluate([_candidate()]), mismatch)

    assert no_recommendation_decision.decision == "BLOCKED"
    assert no_recommendation_decision.gate_codes == ["no_recommendation"]
    assert no_recommendation_decision.allowed_actions == []
    assert mismatch_decision.decision == "BLOCKED"
    assert mismatch_decision.gate_codes == ["selected_candidate_mismatch"]


def test_u6_gate_rejects_hash_drift_and_authority_override() -> None:
    candidate = _candidate()
    recommendation = _evaluate([candidate])
    drifted = recommendation.model_copy(update={"artifact_hash": "f" * 64})

    with pytest.raises(ValueError, match="hash-valid"):
        _gate(drifted, candidate)

    payload = _gate(recommendation, candidate).model_dump(by_alias=True, mode="json")
    payload["promotionAuthorized"] = True
    with pytest.raises(ValidationError, match="literal_error"):
        ResearchDraftGateDecisionV1.model_validate(payload)
