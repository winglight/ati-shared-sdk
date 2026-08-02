"""U6 PIT counterfactual validation and deterministic portfolio recommendation ranking."""

from __future__ import annotations

from decimal import Decimal, localcontext
from typing import Any, Literal, Mapping, Sequence

from pydantic import Field, field_validator, model_validator

from .effective_runtime_plan import EffectiveRuntimePlanV1
from .factor_evidence_registry import (
    FactorModelRegistrySnapshotV1,
    StrategyExposureProfileV1,
    StrategyValidationEvidenceV1,
)
from .portfolio_roi import CapitalAllocationSnapshotV1, PortfolioRoiEvaluationV1
from .portfolio_state import PortfolioStateSnapshotV1
from .schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    canonical_decimal_string,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
    parse_utc_datetime,
)


def _decimal(value: Any) -> str:
    return canonical_decimal_string(value)


def _clamp_unit(value: Decimal) -> Decimal:
    return max(Decimal("0"), min(Decimal("1"), value))


class MarketOpportunitySnapshotV1(UnifiedRuntimeModel):
    schema_version: Literal["market-opportunity-snapshot.v1"] = Field(alias="schemaVersion")
    snapshot_id: str = Field(alias="snapshotId")
    model_registry_hash: str = Field(alias="modelRegistryHash")
    opportunity_model_id: str = Field(alias="opportunityModelId")
    opportunity_model_version: str = Field(alias="opportunityModelVersion")
    opportunity_model_hash: str = Field(alias="opportunityModelHash")
    instrument_ids: list[str] = Field(alias="instrumentIds", min_length=1)
    scores_decimal: dict[
        Literal[
            "regime",
            "trend",
            "mean_reversion",
            "carry",
            "volatility",
            "term_structure",
            "dispersion",
            "liquidity_capacity",
            "confidence",
        ],
        str,
    ] = Field(alias="scoresDecimal")
    as_of: str = Field(alias="asOf")
    available_at: str = Field(alias="availableAt")
    valid_through: str = Field(alias="validThrough")
    snapshot_hash: str | None = Field(default=None, alias="snapshotHash")

    @field_validator(
        "snapshot_id",
        "opportunity_model_id",
        "opportunity_model_version",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("instrument_ids")
    @classmethod
    def _validate_instruments(cls, value: list[str]) -> list[str]:
        normalized = sorted(_require_identifier(item, "instrumentIds") for item in value)
        if len(set(normalized)) != len(normalized):
            raise UnifiedRuntimeContractError("instrumentIds must be unique")
        return normalized

    @field_validator("scores_decimal", mode="before")
    @classmethod
    def _normalize_scores(cls, value: Mapping[str, Any]) -> dict[str, str]:
        return {str(key): _decimal(item) for key, item in sorted(value.items())}

    @field_validator(
        "model_registry_hash",
        "opportunity_model_hash",
        "snapshot_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @field_validator("as_of", "available_at", "valid_through", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_snapshot(self) -> "MarketOpportunitySnapshotV1":
        expected_scores = {
            "regime",
            "trend",
            "mean_reversion",
            "carry",
            "volatility",
            "term_structure",
            "dispersion",
            "liquidity_capacity",
            "confidence",
        }
        if set(self.scores_decimal) != expected_scores:
            raise UnifiedRuntimeContractError(
                "market opportunity scores must exactly cover the registered dimensions"
            )
        if any(
            not Decimal("0") <= Decimal(value) <= Decimal("1")
            for value in self.scores_decimal.values()
        ):
            raise UnifiedRuntimeContractError(
                "market opportunity scores must be between zero and one"
            )
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.as_of):
            raise UnifiedRuntimeContractError("opportunity availableAt must not precede asOf")
        if parse_utc_datetime(self.valid_through) < parse_utc_datetime(self.available_at):
            raise UnifiedRuntimeContractError(
                "opportunity validThrough must not precede availableAt"
            )
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"snapshotHash"},
        )
        if self.snapshot_hash is not None and self.snapshot_hash != expected_hash:
            raise UnifiedRuntimeContractError(
                "snapshotHash does not match market opportunity snapshot"
            )
        return self

    def with_computed_hash(self) -> "MarketOpportunitySnapshotV1":
        return self.model_copy(
            update={
                "snapshot_hash": compute_runtime_contract_hash(
                    self,
                    exclude_root_fields={"snapshotHash"},
                )
            }
        )

    def verify_snapshot_hash(self) -> bool:
        return self.snapshot_hash is not None and self.snapshot_hash == compute_runtime_contract_hash(
            self,
            exclude_root_fields={"snapshotHash"},
        )


class CounterfactualPortfolioEvidenceV1(UnifiedRuntimeModel):
    schema_version: Literal["counterfactual-portfolio-evidence.v1"] = Field(alias="schemaVersion")
    evidence_id: str = Field(alias="evidenceId")
    strategy_id: str = Field(alias="strategyId")
    strategy_profile_hash: str = Field(alias="strategyProfileHash")
    effective_runtime_plan_hash: str = Field(alias="effectiveRuntimePlanHash")
    portfolio_state_snapshot_hash: str = Field(alias="portfolioStateSnapshotHash")
    capital_allocation_snapshot_hash: str = Field(alias="capitalAllocationSnapshotHash")
    portfolio_roi_evaluation_hash: str = Field(alias="portfolioRoiEvaluationHash")
    model_registry_hash: str = Field(alias="modelRegistryHash")
    opportunity_snapshot_hash: str = Field(alias="opportunitySnapshotHash")
    methodology_id: str = Field(alias="methodologyId")
    methodology_version: str = Field(alias="methodologyVersion")
    sample_count: int = Field(alias="sampleCount", ge=1)
    proposed_capital_decimal: str = Field(alias="proposedCapitalDecimal")
    net_return_decimal: str = Field(alias="netReturnDecimal")
    max_drawdown_decimal: str = Field(alias="maxDrawdownDecimal")
    diversification_benefit_decimal: str = Field(alias="diversificationBenefitDecimal")
    window_start: str = Field(alias="windowStart")
    window_end: str = Field(alias="windowEnd")
    available_at: str = Field(alias="availableAt")
    evidence_hash: str | None = Field(default=None, alias="evidenceHash")

    @field_validator(
        "evidence_id",
        "strategy_id",
        "methodology_id",
        "methodology_version",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "strategy_profile_hash",
        "effective_runtime_plan_hash",
        "portfolio_state_snapshot_hash",
        "capital_allocation_snapshot_hash",
        "portfolio_roi_evaluation_hash",
        "model_registry_hash",
        "opportunity_snapshot_hash",
        "evidence_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @field_validator(
        "proposed_capital_decimal",
        "net_return_decimal",
        "max_drawdown_decimal",
        "diversification_benefit_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return _decimal(value)

    @field_validator("window_start", "window_end", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_evidence(self) -> "CounterfactualPortfolioEvidenceV1":
        if Decimal(self.proposed_capital_decimal) <= 0:
            raise UnifiedRuntimeContractError("proposedCapitalDecimal must be positive")
        if Decimal(self.max_drawdown_decimal) < 0:
            raise UnifiedRuntimeContractError("maxDrawdownDecimal must not be negative")
        if parse_utc_datetime(self.window_end) <= parse_utc_datetime(self.window_start):
            raise UnifiedRuntimeContractError("windowEnd must be later than windowStart")
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.window_end):
            raise UnifiedRuntimeContractError(
                "counterfactual availableAt must not precede windowEnd"
            )
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"evidenceHash"},
        )
        if self.evidence_hash is not None and self.evidence_hash != expected_hash:
            raise UnifiedRuntimeContractError(
                "evidenceHash does not match counterfactual evidence"
            )
        return self

    def with_computed_hash(self) -> "CounterfactualPortfolioEvidenceV1":
        return self.model_copy(
            update={
                "evidence_hash": compute_runtime_contract_hash(
                    self,
                    exclude_root_fields={"evidenceHash"},
                )
            }
        )

    def verify_evidence_hash(self) -> bool:
        return self.evidence_hash is not None and self.evidence_hash == compute_runtime_contract_hash(
            self,
            exclude_root_fields={"evidenceHash"},
        )


class PortfolioRecommendationPolicyV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-recommendation-policy.v1"] = Field(alias="schemaVersion")
    policy_id: str = Field(alias="policyId")
    policy_version: str = Field(alias="policyVersion")
    minimum_sample_count: int = Field(alias="minimumSampleCount", ge=1)
    minimum_net_return_decimal: str = Field(alias="minimumNetReturnDecimal")
    maximum_drawdown_decimal: str = Field(alias="maximumDrawdownDecimal")
    maximum_tail_risk_decimal: str = Field(alias="maximumTailRiskDecimal")
    maximum_cost_sensitivity_decimal: str = Field(alias="maximumCostSensitivityDecimal")
    minimum_diversification_benefit_decimal: str = Field(
        alias="minimumDiversificationBenefitDecimal"
    )
    return_normalization_decimal: str = Field(alias="returnNormalizationDecimal")
    diversification_normalization_decimal: str = Field(
        alias="diversificationNormalizationDecimal"
    )
    factor_research_minimum_confidence_decimal: str = Field(
        alias="factorResearchMinimumConfidenceDecimal"
    )
    weights_decimal: dict[
        Literal[
            "return",
            "diversification",
            "cost_resilience",
            "capacity",
            "tail_risk",
        ],
        str,
    ] = Field(alias="weightsDecimal")
    content_hash: str | None = Field(default=None, alias="contentHash")

    @field_validator("policy_id", "policy_version")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "minimum_net_return_decimal",
        "maximum_drawdown_decimal",
        "maximum_tail_risk_decimal",
        "maximum_cost_sensitivity_decimal",
        "minimum_diversification_benefit_decimal",
        "return_normalization_decimal",
        "diversification_normalization_decimal",
        "factor_research_minimum_confidence_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return _decimal(value)

    @field_validator("weights_decimal", mode="before")
    @classmethod
    def _normalize_weights(cls, value: Mapping[str, Any]) -> dict[str, str]:
        return {str(key): _decimal(item) for key, item in sorted(value.items())}

    @field_validator("content_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str | None:
        return None if value is None else _require_sha256(value, "contentHash")

    @model_validator(mode="after")
    def _validate_policy(self) -> "PortfolioRecommendationPolicyV1":
        if set(self.weights_decimal) != {
            "return",
            "diversification",
            "cost_resilience",
            "capacity",
            "tail_risk",
        }:
            raise UnifiedRuntimeContractError(
                "recommendation weights must exactly cover scoring dimensions"
            )
        if any(Decimal(value) < 0 for value in self.weights_decimal.values()) or sum(
            (Decimal(value) for value in self.weights_decimal.values()),
            Decimal("0"),
        ) != Decimal("1"):
            raise UnifiedRuntimeContractError(
                "recommendation weights must be non-negative and sum to one"
            )
        positive_fields = (
            self.maximum_drawdown_decimal,
            self.maximum_tail_risk_decimal,
            self.maximum_cost_sensitivity_decimal,
            self.return_normalization_decimal,
            self.diversification_normalization_decimal,
        )
        if any(Decimal(value) <= 0 for value in positive_fields):
            raise UnifiedRuntimeContractError(
                "recommendation policy limits/normalizers must be positive"
            )
        if not Decimal("0") <= Decimal(
            self.factor_research_minimum_confidence_decimal
        ) <= Decimal("1"):
            raise UnifiedRuntimeContractError(
                "factor research confidence threshold must be between zero and one"
            )
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"contentHash"},
        )
        if self.content_hash is not None and self.content_hash != expected_hash:
            raise UnifiedRuntimeContractError("contentHash does not match recommendation policy")
        return self

    def with_computed_hash(self) -> "PortfolioRecommendationPolicyV1":
        return self.model_copy(
            update={
                "content_hash": compute_runtime_contract_hash(
                    self,
                    exclude_root_fields={"contentHash"},
                )
            }
        )


class PortfolioRecommendationCandidateV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-recommendation-candidate.v1"] = Field(alias="schemaVersion")
    candidate_id: str = Field(alias="candidateId")
    effective_plan: EffectiveRuntimePlanV1 = Field(alias="effectivePlan")
    strategy_profile: StrategyExposureProfileV1 = Field(alias="strategyProfile")
    validation_evidence: StrategyValidationEvidenceV1 = Field(alias="validationEvidence")
    counterfactual_evidence: CounterfactualPortfolioEvidenceV1 = Field(
        alias="counterfactualEvidence"
    )

    @field_validator("candidate_id")
    @classmethod
    def _validate_candidate_id(cls, value: str) -> str:
        return _require_identifier(value, "candidateId")


class CandidateRecommendationAssessmentV1(UnifiedRuntimeModel):
    candidate_id: str = Field(alias="candidateId")
    strategy_id: str = Field(alias="strategyId")
    verdict: Literal["ELIGIBLE", "BLOCKED"]
    gate_codes: list[str] = Field(alias="gateCodes")
    score_decimal: str | None = Field(default=None, alias="scoreDecimal")
    rank: int | None = Field(default=None, ge=1)
    counterfactual_evidence_hash: str = Field(alias="counterfactualEvidenceHash")

    @field_validator("candidate_id", "strategy_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("gate_codes")
    @classmethod
    def _validate_gate_codes(cls, value: list[str]) -> list[str]:
        normalized = sorted(_require_identifier(item, "gateCodes") for item in value)
        if len(set(normalized)) != len(normalized):
            raise UnifiedRuntimeContractError("gateCodes must be unique")
        return normalized

    @field_validator("score_decimal", mode="before")
    @classmethod
    def _normalize_score(cls, value: Any) -> str | None:
        return None if value is None else _decimal(value)

    @field_validator("counterfactual_evidence_hash", mode="before")
    @classmethod
    def _validate_evidence_hash(cls, value: Any) -> str:
        return _require_sha256(value, "counterfactualEvidenceHash")

    @model_validator(mode="after")
    def _validate_assessment(self) -> "CandidateRecommendationAssessmentV1":
        if self.verdict == "ELIGIBLE":
            if self.gate_codes or self.score_decimal is None:
                raise UnifiedRuntimeContractError(
                    "eligible candidates require score and no blocking gates"
                )
        elif not self.gate_codes or self.score_decimal is not None or self.rank is not None:
            raise UnifiedRuntimeContractError(
                "blocked candidates require gates and no score/rank"
            )
        return self


class PortfolioRecommendationArtifactV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-recommendation-artifact.v1"] = Field(alias="schemaVersion")
    artifact_id: str = Field(alias="artifactId")
    recommendation_type: Literal[
        "STRATEGY_ALLOCATION_RECOMMENDATION",
        "FACTOR_RESEARCH_RECOMMENDATION",
        "NO_RECOMMENDATION",
    ] = Field(alias="recommendationType")
    selected_candidate_id: str | None = Field(default=None, alias="selectedCandidateId")
    portfolio_state_snapshot_hash: str = Field(alias="portfolioStateSnapshotHash")
    capital_allocation_snapshot_hash: str = Field(alias="capitalAllocationSnapshotHash")
    portfolio_roi_evaluation_hash: str = Field(alias="portfolioRoiEvaluationHash")
    model_registry_hash: str = Field(alias="modelRegistryHash")
    opportunity_snapshot_hash: str = Field(alias="opportunitySnapshotHash")
    recommendation_policy_hash: str = Field(alias="recommendationPolicyHash")
    assessments: list[CandidateRecommendationAssessmentV1]
    shadow: Literal[True] = True
    allocation_authorized: Literal[False] = Field(default=False, alias="allocationAuthorized")
    deployment_authorized: Literal[False] = Field(default=False, alias="deploymentAuthorized")
    decision_at: str = Field(alias="decisionAt")
    artifact_hash: str | None = Field(default=None, alias="artifactHash")

    @field_validator("artifact_id", "selected_candidate_id")
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        return None if value is None else _require_identifier(value, info.field_name)

    @field_validator(
        "portfolio_state_snapshot_hash",
        "capital_allocation_snapshot_hash",
        "portfolio_roi_evaluation_hash",
        "model_registry_hash",
        "opportunity_snapshot_hash",
        "recommendation_policy_hash",
        "artifact_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @field_validator("decision_at", mode="before")
    @classmethod
    def _normalize_decision_at(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_artifact(self) -> "PortfolioRecommendationArtifactV1":
        if self.recommendation_type == "STRATEGY_ALLOCATION_RECOMMENDATION":
            if self.selected_candidate_id is None:
                raise UnifiedRuntimeContractError(
                    "strategy allocation recommendation requires selectedCandidateId"
                )
            selected = [
                item
                for item in self.assessments
                if item.candidate_id == self.selected_candidate_id
                and item.verdict == "ELIGIBLE"
                and item.rank == 1
            ]
            if len(selected) != 1:
                raise UnifiedRuntimeContractError(
                    "selected candidate must be the unique eligible rank 1"
                )
        elif self.selected_candidate_id is not None:
            raise UnifiedRuntimeContractError(
                "non-allocation recommendations must not select a candidate"
            )
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"decisionAt", "artifactHash"},
        )
        if self.artifact_hash is not None and self.artifact_hash != expected_hash:
            raise UnifiedRuntimeContractError(
                "artifactHash does not match portfolio recommendation"
            )
        return self

    def verify_artifact_hash(self) -> bool:
        return self.artifact_hash is not None and self.artifact_hash == compute_runtime_contract_hash(
            self,
            exclude_root_fields={"decisionAt", "artifactHash"},
        )


def _validate_pit_dependencies(
    *,
    portfolio_snapshot: PortfolioStateSnapshotV1,
    allocation_snapshot: CapitalAllocationSnapshotV1,
    roi_evaluation: PortfolioRoiEvaluationV1,
    registry: FactorModelRegistrySnapshotV1,
    opportunity: MarketOpportunitySnapshotV1,
    policy: PortfolioRecommendationPolicyV1,
    decision_at: str,
) -> None:
    if not portfolio_snapshot.verify_snapshot_hash():
        raise UnifiedRuntimeContractError("U6 requires hash-valid PortfolioStateSnapshotV1")
    if portfolio_snapshot.reconciliation_status != "RECONCILED" or portfolio_snapshot.stale_components:
        raise UnifiedRuntimeContractError(
            "U6 recommendation requires reconciled, fresh PortfolioStateSnapshotV1"
        )
    if portfolio_snapshot.operating_state != "ACTIVE":
        raise UnifiedRuntimeContractError(
            "U6 allocation recommendation requires ACTIVE Portfolio operating state"
        )
    if not allocation_snapshot.verify_snapshot_hash():
        raise UnifiedRuntimeContractError("U6 requires hash-valid CapitalAllocationSnapshotV1")
    if allocation_snapshot.portfolio_state_snapshot_hash != portfolio_snapshot.snapshot_hash:
        raise UnifiedRuntimeContractError(
            "capital allocation snapshot must bind current PortfolioStateSnapshotV1"
        )
    if not roi_evaluation.verify_evaluation_hash():
        raise UnifiedRuntimeContractError("U6 requires hash-valid PortfolioRoiEvaluationV1")
    if (
        roi_evaluation.capital_allocation_snapshot_hash != allocation_snapshot.snapshot_hash
        or roi_evaluation.portfolio_state_snapshot_hash != portfolio_snapshot.snapshot_hash
    ):
        raise UnifiedRuntimeContractError("Portfolio ROI evaluation does not bind current snapshots")
    if not registry.verify_registry_hash():
        raise UnifiedRuntimeContractError("U6 requires hash-valid model registry")
    if not opportunity.verify_snapshot_hash():
        raise UnifiedRuntimeContractError("U6 requires hash-valid opportunity snapshot")
    if opportunity.model_registry_hash != registry.registry_hash:
        raise UnifiedRuntimeContractError("opportunity snapshot does not bind model registry")
    opportunity_models = [
        model
        for model in registry.models
        if model.model_type == "opportunity"
        and model.model_id == opportunity.opportunity_model_id
        and model.model_version == opportunity.opportunity_model_version
        and model.content_hash == opportunity.opportunity_model_hash
    ]
    if len(opportunity_models) != 1:
        raise UnifiedRuntimeContractError(
            "opportunity snapshot model is not registered by id/version/hash"
        )
    if policy.content_hash is None or policy.content_hash != compute_runtime_contract_hash(
        policy,
        exclude_root_fields={"contentHash"},
    ):
        raise UnifiedRuntimeContractError("U6 requires hash-valid recommendation policy")
    decision = parse_utc_datetime(decision_at)
    available_values = (
        portfolio_snapshot.available_at,
        allocation_snapshot.available_at,
        roi_evaluation.evaluated_at,
        registry.available_at,
        opportunity.available_at,
    )
    if any(parse_utc_datetime(value) > decision for value in available_values):
        raise UnifiedRuntimeContractError("U6 PIT inputs cannot be available after decisionAt")
    if parse_utc_datetime(opportunity.valid_through) < decision:
        raise UnifiedRuntimeContractError("market opportunity snapshot is stale at decisionAt")


def evaluate_portfolio_recommendations(
    *,
    artifact_id: str,
    portfolio_snapshot: PortfolioStateSnapshotV1,
    allocation_snapshot: CapitalAllocationSnapshotV1,
    roi_evaluation: PortfolioRoiEvaluationV1,
    registry: FactorModelRegistrySnapshotV1,
    opportunity: MarketOpportunitySnapshotV1,
    policy: PortfolioRecommendationPolicyV1,
    candidates: Sequence[PortfolioRecommendationCandidateV1 | Mapping[str, Any]],
    decision_at: Any,
) -> PortfolioRecommendationArtifactV1:
    normalized_decision_at = canonical_utc_timestamp(decision_at)
    _validate_pit_dependencies(
        portfolio_snapshot=portfolio_snapshot,
        allocation_snapshot=allocation_snapshot,
        roi_evaluation=roi_evaluation,
        registry=registry,
        opportunity=opportunity,
        policy=policy,
        decision_at=normalized_decision_at,
    )
    normalized_candidates = [
        item
        if isinstance(item, PortfolioRecommendationCandidateV1)
        else PortfolioRecommendationCandidateV1.model_validate(item)
        for item in candidates
    ]
    candidate_ids = [item.candidate_id for item in normalized_candidates]
    if len(set(candidate_ids)) != len(candidate_ids):
        raise UnifiedRuntimeContractError("recommendation candidateIds must be unique")
    assessments: list[CandidateRecommendationAssessmentV1] = []
    decision = parse_utc_datetime(normalized_decision_at)
    for candidate in normalized_candidates:
        plan = candidate.effective_plan
        profile = candidate.strategy_profile
        evidence = candidate.validation_evidence
        counterfactual = candidate.counterfactual_evidence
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
        if (
            profile.effective_runtime_plan_hash != plan.plan_hash
            or evidence.effective_runtime_plan_hash != plan.plan_hash
            or counterfactual.effective_runtime_plan_hash != plan.plan_hash
        ):
            gates.append("effective_plan_binding_mismatch")
        if (
            profile.strategy_id != evidence.strategy_id
            or profile.strategy_id != counterfactual.strategy_id
            or counterfactual.strategy_profile_hash != profile.profile_hash
        ):
            gates.append("candidate_identity_mismatch")
        expected_bindings = {
            "portfolio_state_snapshot_hash": portfolio_snapshot.snapshot_hash,
            "capital_allocation_snapshot_hash": allocation_snapshot.snapshot_hash,
            "portfolio_roi_evaluation_hash": roi_evaluation.evaluation_hash,
            "model_registry_hash": registry.registry_hash,
            "opportunity_snapshot_hash": opportunity.snapshot_hash,
        }
        if any(
            getattr(counterfactual, field_name) != expected
            for field_name, expected in expected_bindings.items()
        ):
            gates.append("counterfactual_dependency_mismatch")
        if profile.model_registry_hash != registry.registry_hash:
            gates.append("strategy_model_registry_mismatch")
        if not set(profile.execution_instrument_ids).issubset(opportunity.instrument_ids):
            gates.append("opportunity_instrument_coverage_missing")
        if any(
            parse_utc_datetime(value) > decision
            for value in (
                profile.available_at,
                evidence.available_at,
                counterfactual.available_at,
            )
        ):
            gates.append("candidate_pit_available_after_decision")
        if counterfactual.sample_count < policy.minimum_sample_count:
            gates.append("counterfactual_sample_count_below_minimum")
        if Decimal(counterfactual.net_return_decimal) < Decimal(
            policy.minimum_net_return_decimal
        ):
            gates.append("counterfactual_net_return_below_minimum")
        if Decimal(counterfactual.max_drawdown_decimal) > Decimal(
            policy.maximum_drawdown_decimal
        ):
            gates.append("counterfactual_drawdown_above_maximum")
        if Decimal(profile.tail_risk_decimal) > Decimal(policy.maximum_tail_risk_decimal):
            gates.append("strategy_tail_risk_above_maximum")
        if Decimal(profile.cost_sensitivity_decimal) > Decimal(
            policy.maximum_cost_sensitivity_decimal
        ):
            gates.append("strategy_cost_sensitivity_above_maximum")
        if Decimal(counterfactual.proposed_capital_decimal) > Decimal(
            profile.capacity_decimal
        ):
            gates.append("strategy_capacity_exceeded")
        if Decimal(counterfactual.diversification_benefit_decimal) < Decimal(
            policy.minimum_diversification_benefit_decimal
        ):
            gates.append("diversification_benefit_below_minimum")
        if gates:
            assessments.append(
                CandidateRecommendationAssessmentV1(
                    candidateId=candidate.candidate_id,
                    strategyId=profile.strategy_id,
                    verdict="BLOCKED",
                    gateCodes=sorted(set(gates)),
                    counterfactualEvidenceHash=counterfactual.evidence_hash,
                )
            )
            continue
        with localcontext() as context:
            context.prec = 50
            return_score = _clamp_unit(
                Decimal(counterfactual.net_return_decimal)
                / Decimal(policy.return_normalization_decimal)
            )
            diversification_score = _clamp_unit(
                Decimal(counterfactual.diversification_benefit_decimal)
                / Decimal(policy.diversification_normalization_decimal)
            )
            cost_score = _clamp_unit(
                Decimal("1")
                - Decimal(profile.cost_sensitivity_decimal)
                / Decimal(policy.maximum_cost_sensitivity_decimal)
            )
            capacity_score = _clamp_unit(
                Decimal("1")
                - Decimal(counterfactual.proposed_capital_decimal)
                / Decimal(profile.capacity_decimal)
            )
            tail_score = _clamp_unit(
                Decimal("1")
                - Decimal(profile.tail_risk_decimal)
                / Decimal(policy.maximum_tail_risk_decimal)
            )
            score = sum(
                (
                    return_score * Decimal(policy.weights_decimal["return"]),
                    diversification_score
                    * Decimal(policy.weights_decimal["diversification"]),
                    cost_score * Decimal(policy.weights_decimal["cost_resilience"]),
                    capacity_score * Decimal(policy.weights_decimal["capacity"]),
                    tail_score * Decimal(policy.weights_decimal["tail_risk"]),
                ),
                Decimal("0"),
            )
        assessments.append(
            CandidateRecommendationAssessmentV1(
                candidateId=candidate.candidate_id,
                strategyId=profile.strategy_id,
                verdict="ELIGIBLE",
                gateCodes=[],
                scoreDecimal=score,
                counterfactualEvidenceHash=counterfactual.evidence_hash,
            )
        )
    eligible = sorted(
        (item for item in assessments if item.verdict == "ELIGIBLE"),
        key=lambda item: (
            -Decimal(item.score_decimal),
            item.strategy_id,
            item.candidate_id,
        ),
    )
    rank_by_candidate = {
        item.candidate_id: rank for rank, item in enumerate(eligible, start=1)
    }
    ranked_assessments = [
        item.model_copy(update={"rank": rank_by_candidate.get(item.candidate_id)})
        for item in assessments
    ]
    if eligible:
        recommendation_type = "STRATEGY_ALLOCATION_RECOMMENDATION"
        selected_candidate_id = eligible[0].candidate_id
    elif Decimal(opportunity.scores_decimal["confidence"]) >= Decimal(
        policy.factor_research_minimum_confidence_decimal
    ):
        recommendation_type = "FACTOR_RESEARCH_RECOMMENDATION"
        selected_candidate_id = None
    else:
        recommendation_type = "NO_RECOMMENDATION"
        selected_candidate_id = None
    artifact = PortfolioRecommendationArtifactV1(
        schemaVersion="portfolio-recommendation-artifact.v1",
        artifactId=artifact_id,
        recommendationType=recommendation_type,
        selectedCandidateId=selected_candidate_id,
        portfolioStateSnapshotHash=portfolio_snapshot.snapshot_hash,
        capitalAllocationSnapshotHash=allocation_snapshot.snapshot_hash,
        portfolioRoiEvaluationHash=roi_evaluation.evaluation_hash,
        modelRegistryHash=registry.registry_hash,
        opportunitySnapshotHash=opportunity.snapshot_hash,
        recommendationPolicyHash=policy.content_hash,
        assessments=sorted(ranked_assessments, key=lambda item: item.candidate_id),
        decisionAt=normalized_decision_at,
    )
    return artifact.model_copy(
        update={
            "artifact_hash": compute_runtime_contract_hash(
                artifact,
                exclude_root_fields={"decisionAt", "artifactHash"},
            )
        }
    )


__all__ = [
    "CandidateRecommendationAssessmentV1",
    "CounterfactualPortfolioEvidenceV1",
    "MarketOpportunitySnapshotV1",
    "PortfolioRecommendationArtifactV1",
    "PortfolioRecommendationCandidateV1",
    "PortfolioRecommendationPolicyV1",
    "evaluate_portfolio_recommendations",
]
