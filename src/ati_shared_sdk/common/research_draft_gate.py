"""U6 fail-closed gate from portfolio recommendations to research drafts."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from .portfolio_recommendation import (
    PortfolioRecommendationArtifactV1,
    PortfolioRecommendationCandidateV1,
)
from .schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
    parse_utc_datetime,
)

ValidationStageName = Literal[
    "data_quality",
    "purged_walk_forward",
    "cost_stress",
    "portfolio_risk",
    "simulation",
    "execution_shadow",
    "paper_stability",
    "live_canary",
]

_VALIDATION_STAGES: tuple[ValidationStageName, ...] = (
    "data_quality",
    "purged_walk_forward",
    "cost_stress",
    "portfolio_risk",
    "simulation",
    "execution_shadow",
    "paper_stability",
    "live_canary",
)


class ResearchDraftGateDecisionV1(UnifiedRuntimeModel):
    """A research-only decision that can never authorize runtime mutations."""

    schema_version: Literal["research-draft-gate-decision.v1"] = Field(
        alias="schemaVersion"
    )
    decision_id: str = Field(alias="decisionId")
    recommendation_artifact_hash: str = Field(alias="recommendationArtifactHash")
    recommendation_type: Literal[
        "STRATEGY_ALLOCATION_RECOMMENDATION",
        "FACTOR_RESEARCH_RECOMMENDATION",
        "NO_RECOMMENDATION",
    ] = Field(alias="recommendationType")
    decision: Literal["ALLOW_RESEARCH_DRAFT", "RESEARCH_REQUIRED", "BLOCKED"]
    draft_type: Literal["strategy", "factor", "none"] = Field(alias="draftType")
    target_candidate_id: str | None = Field(default=None, alias="targetCandidateId")
    gate_codes: list[str] = Field(alias="gateCodes")
    completed_stages: list[ValidationStageName] = Field(alias="completedStages")
    missing_stages: list[ValidationStageName] = Field(alias="missingStages")
    failed_stages: list[ValidationStageName] = Field(alias="failedStages")
    allowed_actions: list[Literal["CREATE_RESEARCH_DRAFT"]] = Field(
        alias="allowedActions"
    )
    shadow: Literal[True] = True
    promotion_authorized: Literal[False] = Field(
        default=False, alias="promotionAuthorized"
    )
    allocation_authorized: Literal[False] = Field(
        default=False, alias="allocationAuthorized"
    )
    deployment_authorized: Literal[False] = Field(
        default=False, alias="deploymentAuthorized"
    )
    order_submission_authorized: Literal[False] = Field(
        default=False, alias="orderSubmissionAuthorized"
    )
    decision_at: str = Field(alias="decisionAt")
    decision_hash: str | None = Field(default=None, alias="decisionHash")

    @field_validator("decision_id", "target_candidate_id")
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        return None if value is None else _require_identifier(value, info.field_name)

    @field_validator("recommendation_artifact_hash", "decision_hash", mode="before")
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @field_validator("gate_codes")
    @classmethod
    def _normalize_gate_codes(cls, value: list[str]) -> list[str]:
        normalized = sorted(_require_identifier(item, "gateCodes") for item in value)
        if len(set(normalized)) != len(normalized):
            raise UnifiedRuntimeContractError("gateCodes must be unique")
        return normalized

    @field_validator("completed_stages", "missing_stages", "failed_stages")
    @classmethod
    def _normalize_stages(
        cls, value: list[ValidationStageName]
    ) -> list[ValidationStageName]:
        return [stage for stage in _VALIDATION_STAGES if stage in value]

    @field_validator("decision_at", mode="before")
    @classmethod
    def _normalize_decision_at(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_decision(self) -> "ResearchDraftGateDecisionV1":
        stage_sets = (
            set(self.completed_stages),
            set(self.missing_stages),
            set(self.failed_stages),
        )
        if any(stage_sets[index] & stage_sets[other] for index in range(3) for other in range(index + 1, 3)):
            raise UnifiedRuntimeContractError("validation stage outcomes must not overlap")
        if self.draft_type == "strategy" and set().union(*stage_sets) != set(
            _VALIDATION_STAGES
        ):
            raise UnifiedRuntimeContractError(
                "strategy research decisions must classify every validation stage"
            )
        if self.decision in {"ALLOW_RESEARCH_DRAFT", "RESEARCH_REQUIRED"}:
            if self.allowed_actions != ["CREATE_RESEARCH_DRAFT"] or self.gate_codes:
                raise UnifiedRuntimeContractError(
                    "research draft decisions require one research action and no gates"
                )
            if self.draft_type == "none":
                raise UnifiedRuntimeContractError("research draft decision requires draftType")
        elif self.allowed_actions or not self.gate_codes or self.draft_type != "none":
            raise UnifiedRuntimeContractError(
                "blocked decisions require gates, no action, and draftType none"
            )
        if (self.draft_type == "strategy") != (self.target_candidate_id is not None):
            raise UnifiedRuntimeContractError(
                "targetCandidateId is required only for strategy research drafts"
            )
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"decisionAt", "decisionHash"},
        )
        if self.decision_hash is not None and self.decision_hash != expected_hash:
            raise UnifiedRuntimeContractError(
                "decisionHash does not match research draft gate decision"
            )
        return self

    def verify_decision_hash(self) -> bool:
        return self.decision_hash is not None and self.decision_hash == compute_runtime_contract_hash(
            self,
            exclude_root_fields={"decisionAt", "decisionHash"},
        )


def _decision(
    *,
    decision_id: str,
    artifact: PortfolioRecommendationArtifactV1,
    decision: Literal["ALLOW_RESEARCH_DRAFT", "RESEARCH_REQUIRED", "BLOCKED"],
    draft_type: Literal["strategy", "factor", "none"],
    target_candidate_id: str | None,
    gate_codes: list[str],
    completed_stages: list[ValidationStageName],
    missing_stages: list[ValidationStageName],
    failed_stages: list[ValidationStageName],
    decision_at: Any,
) -> ResearchDraftGateDecisionV1:
    result = ResearchDraftGateDecisionV1(
        schemaVersion="research-draft-gate-decision.v1",
        decisionId=decision_id,
        recommendationArtifactHash=artifact.artifact_hash,
        recommendationType=artifact.recommendation_type,
        decision=decision,
        draftType=draft_type,
        targetCandidateId=target_candidate_id,
        gateCodes=gate_codes,
        completedStages=completed_stages,
        missingStages=missing_stages,
        failedStages=failed_stages,
        allowedActions=(
            ["CREATE_RESEARCH_DRAFT"]
            if decision != "BLOCKED"
            else []
        ),
        decisionAt=decision_at,
    )
    return result.model_copy(
        update={
            "decision_hash": compute_runtime_contract_hash(
                result,
                exclude_root_fields={"decisionAt", "decisionHash"},
            )
        }
    )


def evaluate_research_draft_gate(
    *,
    decision_id: str,
    recommendation: PortfolioRecommendationArtifactV1,
    selected_candidate: PortfolioRecommendationCandidateV1 | None,
    decision_at: Any,
) -> ResearchDraftGateDecisionV1:
    """Allow only creation of a research draft from hash-valid U6 evidence."""

    if not recommendation.verify_artifact_hash():
        raise UnifiedRuntimeContractError(
            "research draft gate requires hash-valid recommendation artifact"
        )
    if parse_utc_datetime(canonical_utc_timestamp(decision_at)) < parse_utc_datetime(
        recommendation.decision_at
    ):
        raise UnifiedRuntimeContractError(
            "research draft gate decisionAt cannot precede recommendation decisionAt"
        )
    if recommendation.recommendation_type == "NO_RECOMMENDATION":
        return _decision(
            decision_id=decision_id,
            artifact=recommendation,
            decision="BLOCKED",
            draft_type="none",
            target_candidate_id=None,
            gate_codes=["no_recommendation"],
            completed_stages=[],
            missing_stages=list(_VALIDATION_STAGES),
            failed_stages=[],
            decision_at=decision_at,
        )
    if recommendation.recommendation_type == "FACTOR_RESEARCH_RECOMMENDATION":
        if selected_candidate is not None:
            return _decision(
                decision_id=decision_id,
                artifact=recommendation,
                decision="BLOCKED",
                draft_type="none",
                target_candidate_id=None,
                gate_codes=["factor_research_must_not_select_candidate"],
                completed_stages=[],
                missing_stages=list(_VALIDATION_STAGES),
                failed_stages=[],
                decision_at=decision_at,
            )
        return _decision(
            decision_id=decision_id,
            artifact=recommendation,
            decision="RESEARCH_REQUIRED",
            draft_type="factor",
            target_candidate_id=None,
            gate_codes=[],
            completed_stages=[],
            missing_stages=list(_VALIDATION_STAGES),
            failed_stages=[],
            decision_at=decision_at,
        )
    if (
        selected_candidate is None
        or selected_candidate.candidate_id != recommendation.selected_candidate_id
    ):
        return _decision(
            decision_id=decision_id,
            artifact=recommendation,
            decision="BLOCKED",
            draft_type="none",
            target_candidate_id=None,
            gate_codes=["selected_candidate_mismatch"],
            completed_stages=[],
            missing_stages=list(_VALIDATION_STAGES),
            failed_stages=[],
            decision_at=decision_at,
        )
    plan = selected_candidate.effective_plan
    profile = selected_candidate.strategy_profile
    evidence = selected_candidate.validation_evidence
    counterfactual = selected_candidate.counterfactual_evidence
    assessment = next(
        (
            item
            for item in recommendation.assessments
            if item.candidate_id == selected_candidate.candidate_id
        ),
        None,
    )
    gates: list[str] = []
    if not plan.verify_plan_hash():
        gates.append("effective_plan_hash_invalid")
    if not profile.verify_profile_hash():
        gates.append("strategy_profile_hash_invalid")
    if not evidence.verify_evidence_hash():
        gates.append("strategy_evidence_hash_invalid")
    if not counterfactual.verify_evidence_hash():
        gates.append("counterfactual_evidence_hash_invalid")
    if not profile.research_eligible or not evidence.research_eligible:
        gates.append("strategy_research_evidence_incomplete")
    if assessment is None or assessment.verdict != "ELIGIBLE" or assessment.rank != 1:
        gates.append("selected_assessment_not_eligible_rank_one")
    elif (
        assessment.strategy_id != profile.strategy_id
        or assessment.counterfactual_evidence_hash != counterfactual.evidence_hash
    ):
        gates.append("selected_assessment_evidence_mismatch")
    if (
        profile.effective_runtime_plan_hash != plan.plan_hash
        or evidence.effective_runtime_plan_hash != plan.plan_hash
        or counterfactual.effective_runtime_plan_hash != plan.plan_hash
    ):
        gates.append("effective_plan_binding_mismatch")
    if (
        profile.workflow_id != plan.workflow_id
        or profile.workflow_version != plan.workflow_version
        or evidence.workflow_id != plan.workflow_id
        or evidence.workflow_version != plan.workflow_version
    ):
        gates.append("workflow_identity_mismatch")
    if (
        profile.strategy_id != evidence.strategy_id
        or profile.strategy_id != counterfactual.strategy_id
        or profile.validation_evidence_hash != evidence.evidence_hash
        or counterfactual.strategy_profile_hash != profile.profile_hash
    ):
        gates.append("candidate_identity_mismatch")
    if (
        profile.model_registry_hash != recommendation.model_registry_hash
        or counterfactual.portfolio_state_snapshot_hash
        != recommendation.portfolio_state_snapshot_hash
        or counterfactual.capital_allocation_snapshot_hash
        != recommendation.capital_allocation_snapshot_hash
        or counterfactual.portfolio_roi_evaluation_hash
        != recommendation.portfolio_roi_evaluation_hash
        or counterfactual.model_registry_hash != recommendation.model_registry_hash
        or counterfactual.opportunity_snapshot_hash
        != recommendation.opportunity_snapshot_hash
    ):
        gates.append("recommendation_dependency_mismatch")
    status_by_stage = {item.stage: item.status for item in evidence.stages}
    completed = [stage for stage in _VALIDATION_STAGES if status_by_stage.get(stage) == "PASS"]
    failed = [stage for stage in _VALIDATION_STAGES if status_by_stage.get(stage) == "FAIL"]
    missing = [stage for stage in _VALIDATION_STAGES if status_by_stage.get(stage) == "NOT_RUN" or stage not in status_by_stage]
    if gates:
        return _decision(
            decision_id=decision_id,
            artifact=recommendation,
            decision="BLOCKED",
            draft_type="none",
            target_candidate_id=None,
            gate_codes=sorted(set(gates)),
            completed_stages=completed,
            missing_stages=missing,
            failed_stages=failed,
            decision_at=decision_at,
        )
    research_complete = not missing and not failed
    return _decision(
        decision_id=decision_id,
        artifact=recommendation,
        decision=("ALLOW_RESEARCH_DRAFT" if research_complete else "RESEARCH_REQUIRED"),
        draft_type="strategy",
        target_candidate_id=selected_candidate.candidate_id,
        gate_codes=[],
        completed_stages=completed,
        missing_stages=missing,
        failed_stages=failed,
        decision_at=decision_at,
    )


__all__ = ["ResearchDraftGateDecisionV1", "evaluate_research_draft_gate"]
