"""U6 versioned factor-model registry and strategy validation evidence catalog."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal, Mapping, Sequence

from pydantic import Field, field_validator, model_validator

from .effective_runtime_plan import EffectiveRuntimePlanV1
from .portfolio_risk_evaluator import PortfolioRiskModelInputsV1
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

ModelType = Literal["factor", "covariance", "classification", "liquidity", "opportunity"]
ValidationStageType = Literal[
    "data_quality",
    "purged_walk_forward",
    "cost_stress",
    "portfolio_risk",
    "simulation",
    "execution_shadow",
    "paper_stability",
    "live_canary",
]

_RESEARCH_REQUIRED_STAGES: tuple[ValidationStageType, ...] = (
    "data_quality",
    "purged_walk_forward",
    "cost_stress",
    "portfolio_risk",
    "simulation",
    "execution_shadow",
)


class FactorModelDefinitionV1(UnifiedRuntimeModel):
    schema_version: Literal["factor-model-definition.v1"] = Field(alias="schemaVersion")
    model_id: str = Field(alias="modelId")
    model_version: str = Field(alias="modelVersion")
    model_type: ModelType = Field(alias="modelType")
    methodology_id: str = Field(alias="methodologyId")
    methodology_version: str = Field(alias="methodologyVersion")
    coverage_instrument_ids: list[str] = Field(alias="coverageInstrumentIds", min_length=1)
    factor_ids: list[str] = Field(default_factory=list, alias="factorIds")
    data_snapshot_hashes: list[str] = Field(alias="dataSnapshotHashes", min_length=1)
    risk_model_inputs_hash: str | None = Field(default=None, alias="riskModelInputsHash")
    as_of: str = Field(alias="asOf")
    available_at: str = Field(alias="availableAt")
    valid_through: str = Field(alias="validThrough")
    content_hash: str | None = Field(default=None, alias="contentHash")

    @field_validator(
        "model_id",
        "model_version",
        "methodology_id",
        "methodology_version",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("coverage_instrument_ids", "factor_ids")
    @classmethod
    def _validate_identifier_lists(cls, value: list[str], info: Any) -> list[str]:
        normalized = sorted(_require_identifier(item, info.field_name) for item in value)
        if len(set(normalized)) != len(normalized):
            raise UnifiedRuntimeContractError(f"{info.field_name} must be unique")
        return normalized

    @field_validator(
        "data_snapshot_hashes",
        "risk_model_inputs_hash",
        "content_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, list):
            normalized = sorted(_require_sha256(item, info.field_name) for item in value)
            if len(set(normalized)) != len(normalized):
                raise UnifiedRuntimeContractError("dataSnapshotHashes must be unique")
            return normalized
        return _require_sha256(value, info.field_name)

    @field_validator("as_of", "available_at", "valid_through", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_model(self) -> "FactorModelDefinitionV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.as_of):
            raise UnifiedRuntimeContractError("model availableAt must not precede asOf")
        if parse_utc_datetime(self.valid_through) < parse_utc_datetime(self.available_at):
            raise UnifiedRuntimeContractError("model validThrough must not precede availableAt")
        if self.model_type == "factor" and not self.factor_ids:
            raise UnifiedRuntimeContractError("factor models require factorIds")
        if self.model_type != "factor" and self.factor_ids:
            raise UnifiedRuntimeContractError("only factor models may declare factorIds")
        if self.model_type in {"factor", "covariance", "classification"} and (
            self.risk_model_inputs_hash is None
        ):
            raise UnifiedRuntimeContractError(
                f"{self.model_type} models require riskModelInputsHash"
            )
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"contentHash"},
        )
        if self.content_hash is not None and self.content_hash != expected_hash:
            raise UnifiedRuntimeContractError("contentHash does not match model definition")
        return self

    def with_computed_hash(self) -> "FactorModelDefinitionV1":
        return self.model_copy(
            update={
                "content_hash": compute_runtime_contract_hash(
                    self,
                    exclude_root_fields={"contentHash"},
                )
            }
        )


class FactorModelRegistrySnapshotV1(UnifiedRuntimeModel):
    schema_version: Literal["factor-model-registry-snapshot.v1"] = Field(alias="schemaVersion")
    registry_id: str = Field(alias="registryId")
    registry_version: int = Field(alias="registryVersion", ge=1)
    models: list[FactorModelDefinitionV1] = Field(min_length=1)
    as_of: str = Field(alias="asOf")
    available_at: str = Field(alias="availableAt")
    registry_hash: str | None = Field(default=None, alias="registryHash")

    @field_validator("registry_id")
    @classmethod
    def _validate_registry_id(cls, value: str) -> str:
        return _require_identifier(value, "registryId")

    @field_validator("as_of", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @field_validator("registry_hash", mode="before")
    @classmethod
    def _validate_registry_hash(cls, value: Any) -> str | None:
        return None if value is None else _require_sha256(value, "registryHash")

    @model_validator(mode="after")
    def _validate_registry(self) -> "FactorModelRegistrySnapshotV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.as_of):
            raise UnifiedRuntimeContractError("registry availableAt must not precede asOf")
        keys = [(item.model_id, item.model_version) for item in self.models]
        if len(set(keys)) != len(keys):
            raise UnifiedRuntimeContractError("registry model id/version pairs must be unique")
        if any(item.content_hash is None for item in self.models):
            raise UnifiedRuntimeContractError("registry models require contentHash")
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"registryHash"},
        )
        if self.registry_hash is not None and self.registry_hash != expected_hash:
            raise UnifiedRuntimeContractError("registryHash does not match model registry")
        return self

    def with_computed_hash(self) -> "FactorModelRegistrySnapshotV1":
        return self.model_copy(
            update={
                "registry_hash": compute_runtime_contract_hash(
                    self,
                    exclude_root_fields={"registryHash"},
                )
            }
        )

    def verify_registry_hash(self) -> bool:
        return self.registry_hash is not None and self.registry_hash == compute_runtime_contract_hash(
            self,
            exclude_root_fields={"registryHash"},
        )


class ValidationStageEvidenceV1(UnifiedRuntimeModel):
    schema_version: Literal["validation-stage-evidence.v1"] = Field(alias="schemaVersion")
    stage: ValidationStageType
    status: Literal["PASS", "FAIL", "NOT_RUN"]
    artifact_id: str | None = Field(default=None, alias="artifactId")
    artifact_hash: str | None = Field(default=None, alias="artifactHash")
    window_start: str | None = Field(default=None, alias="windowStart")
    window_end: str | None = Field(default=None, alias="windowEnd")
    available_at: str = Field(alias="availableAt")
    purged: bool | None = None
    embargo_seconds: int | None = Field(default=None, alias="embargoSeconds", ge=0)
    metrics_decimal: dict[str, str] = Field(default_factory=dict, alias="metricsDecimal")

    @field_validator("artifact_id")
    @classmethod
    def _validate_artifact_id(cls, value: str | None) -> str | None:
        return None if value is None else _require_identifier(value, "artifactId")

    @field_validator("artifact_hash", mode="before")
    @classmethod
    def _validate_artifact_hash(cls, value: Any) -> str | None:
        return None if value is None else _require_sha256(value, "artifactHash")

    @field_validator("window_start", "window_end", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str | None:
        return None if value is None else canonical_utc_timestamp(value)

    @field_validator("metrics_decimal", mode="before")
    @classmethod
    def _normalize_metrics(cls, value: Mapping[str, Any]) -> dict[str, str]:
        return {
            _require_identifier(key, "metricsDecimal key"): canonical_decimal_string(item)
            for key, item in sorted(value.items())
        }

    @model_validator(mode="after")
    def _validate_stage(self) -> "ValidationStageEvidenceV1":
        has_artifact = self.artifact_id is not None and self.artifact_hash is not None
        if self.status in {"PASS", "FAIL"} and not has_artifact:
            raise UnifiedRuntimeContractError(
                "completed validation stages require artifactId and artifactHash"
            )
        if self.status == "NOT_RUN" and (
            self.artifact_id is not None or self.artifact_hash is not None
        ):
            raise UnifiedRuntimeContractError(
                "NOT_RUN validation stages must not declare an artifact"
            )
        if (self.window_start is None) != (self.window_end is None):
            raise UnifiedRuntimeContractError(
                "validation evidence windowStart/windowEnd must appear together"
            )
        if self.window_start is not None and parse_utc_datetime(
            self.window_end
        ) <= parse_utc_datetime(self.window_start):
            raise UnifiedRuntimeContractError("windowEnd must be later than windowStart")
        if self.stage == "purged_walk_forward":
            if self.purged is not True or self.embargo_seconds is None:
                raise UnifiedRuntimeContractError(
                    "purged walk-forward evidence requires purged=true and embargoSeconds"
                )
        elif self.purged is not None or self.embargo_seconds is not None:
            raise UnifiedRuntimeContractError(
                "purged/embargo fields belong only to purged_walk_forward"
            )
        return self


class StrategyValidationEvidenceV1(UnifiedRuntimeModel):
    schema_version: Literal["strategy-validation-evidence.v1"] = Field(alias="schemaVersion")
    evidence_id: str = Field(alias="evidenceId")
    strategy_id: str = Field(alias="strategyId")
    workflow_id: str = Field(alias="workflowId")
    workflow_version: int = Field(alias="workflowVersion", ge=1)
    effective_runtime_plan_hash: str = Field(alias="effectiveRuntimePlanHash")
    stages: list[ValidationStageEvidenceV1]
    available_at: str = Field(alias="availableAt")
    evidence_hash: str | None = Field(default=None, alias="evidenceHash")

    @field_validator("evidence_id", "strategy_id", "workflow_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("effective_runtime_plan_hash", "evidence_hash", mode="before")
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @field_validator("available_at", mode="before")
    @classmethod
    def _normalize_available_at(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_evidence(self) -> "StrategyValidationEvidenceV1":
        stage_ids = [item.stage for item in self.stages]
        if len(set(stage_ids)) != len(stage_ids):
            raise UnifiedRuntimeContractError("strategy validation stages must be unique")
        if any(
            parse_utc_datetime(item.available_at) > parse_utc_datetime(self.available_at)
            for item in self.stages
        ):
            raise UnifiedRuntimeContractError(
                "stage evidence cannot be available after catalog evidence availableAt"
            )
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"evidenceHash"},
        )
        if self.evidence_hash is not None and self.evidence_hash != expected_hash:
            raise UnifiedRuntimeContractError("evidenceHash does not match strategy evidence")
        return self

    def with_computed_hash(self) -> "StrategyValidationEvidenceV1":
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

    @property
    def research_eligible(self) -> bool:
        status_by_stage = {item.stage: item.status for item in self.stages}
        return all(status_by_stage.get(stage) == "PASS" for stage in _RESEARCH_REQUIRED_STAGES)


class RegimeOosPerformanceV1(UnifiedRuntimeModel):
    regime_id: str = Field(alias="regimeId")
    sample_count: int = Field(alias="sampleCount", ge=1)
    net_return_decimal: str = Field(alias="netReturnDecimal")
    max_drawdown_decimal: str = Field(alias="maxDrawdownDecimal")

    @field_validator("regime_id")
    @classmethod
    def _validate_regime_id(cls, value: str) -> str:
        return _require_identifier(value, "regimeId")

    @field_validator("net_return_decimal", "max_drawdown_decimal", mode="before")
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)

    @field_validator("max_drawdown_decimal")
    @classmethod
    def _validate_drawdown(cls, value: str) -> str:
        if Decimal(value) < 0:
            raise UnifiedRuntimeContractError("maxDrawdownDecimal must not be negative")
        return value


class StrategyExposureProfileV1(UnifiedRuntimeModel):
    schema_version: Literal["strategy-exposure-profile.v1"] = Field(alias="schemaVersion")
    profile_id: str = Field(alias="profileId")
    strategy_id: str = Field(alias="strategyId")
    workflow_id: str = Field(alias="workflowId")
    workflow_version: int = Field(alias="workflowVersion", ge=1)
    effective_runtime_plan_hash: str = Field(alias="effectiveRuntimePlanHash")
    model_registry_hash: str = Field(alias="modelRegistryHash")
    validation_evidence_hash: str = Field(alias="validationEvidenceHash")
    research_eligible: bool = Field(alias="researchEligible")
    observation_instrument_ids: list[str] = Field(alias="observationInstrumentIds", min_length=1)
    execution_instrument_ids: list[str] = Field(alias="executionInstrumentIds", min_length=1)
    factor_loadings_decimal: dict[str, str] = Field(alias="factorLoadingsDecimal")
    regime_oos_performance: list[RegimeOosPerformanceV1] = Field(alias="regimeOosPerformance")
    turnover_decimal: str = Field(alias="turnoverDecimal")
    cost_sensitivity_decimal: str = Field(alias="costSensitivityDecimal")
    capacity_decimal: str = Field(alias="capacityDecimal")
    tail_risk_decimal: str = Field(alias="tailRiskDecimal")
    portfolio_marginal_contribution_decimal: str = Field(
        alias="portfolioMarginalContributionDecimal"
    )
    as_of: str = Field(alias="asOf")
    available_at: str = Field(alias="availableAt")
    profile_hash: str | None = Field(default=None, alias="profileHash")

    @field_validator("profile_id", "strategy_id", "workflow_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("observation_instrument_ids", "execution_instrument_ids")
    @classmethod
    def _validate_instrument_ids(cls, value: list[str], info: Any) -> list[str]:
        normalized = sorted(_require_identifier(item, info.field_name) for item in value)
        if len(set(normalized)) != len(normalized):
            raise UnifiedRuntimeContractError(f"{info.field_name} must be unique")
        return normalized

    @field_validator("factor_loadings_decimal", mode="before")
    @classmethod
    def _normalize_loadings(cls, value: Mapping[str, Any]) -> dict[str, str]:
        return {
            _require_identifier(key, "factorId"): canonical_decimal_string(item)
            for key, item in sorted(value.items())
        }

    @field_validator(
        "turnover_decimal",
        "cost_sensitivity_decimal",
        "capacity_decimal",
        "tail_risk_decimal",
        "portfolio_marginal_contribution_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)

    @field_validator(
        "effective_runtime_plan_hash",
        "model_registry_hash",
        "validation_evidence_hash",
        "profile_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @field_validator("as_of", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_profile(self) -> "StrategyExposureProfileV1":
        if not set(self.execution_instrument_ids).issubset(
            self.observation_instrument_ids
        ):
            raise UnifiedRuntimeContractError(
                "executionInstrumentIds must be a subset of observationInstrumentIds"
            )
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.as_of):
            raise UnifiedRuntimeContractError("profile availableAt must not precede asOf")
        if Decimal(self.turnover_decimal) < 0 or Decimal(self.capacity_decimal) < 0:
            raise UnifiedRuntimeContractError("turnover and capacity must not be negative")
        if Decimal(self.tail_risk_decimal) < 0:
            raise UnifiedRuntimeContractError("tailRiskDecimal must not be negative")
        regime_ids = [item.regime_id for item in self.regime_oos_performance]
        if len(set(regime_ids)) != len(regime_ids):
            raise UnifiedRuntimeContractError("regime OOS performance must be unique")
        expected_hash = compute_runtime_contract_hash(
            self,
            exclude_root_fields={"profileHash"},
        )
        if self.profile_hash is not None and self.profile_hash != expected_hash:
            raise UnifiedRuntimeContractError("profileHash does not match strategy profile")
        return self

    def with_computed_hash(self) -> "StrategyExposureProfileV1":
        return self.model_copy(
            update={
                "profile_hash": compute_runtime_contract_hash(
                    self,
                    exclude_root_fields={"profileHash"},
                )
            }
        )

    def verify_profile_hash(self) -> bool:
        return self.profile_hash is not None and self.profile_hash == compute_runtime_contract_hash(
            self,
            exclude_root_fields={"profileHash"},
        )


def build_factor_model_registry(
    *,
    registry_id: str,
    registry_version: int,
    models: Sequence[FactorModelDefinitionV1 | Mapping[str, Any]],
    as_of: Any,
    available_at: Any,
) -> FactorModelRegistrySnapshotV1:
    normalized = [
        item.with_computed_hash()
        if isinstance(item, FactorModelDefinitionV1)
        else FactorModelDefinitionV1.model_validate(item).with_computed_hash()
        for item in models
    ]
    registry = FactorModelRegistrySnapshotV1(
        schemaVersion="factor-model-registry-snapshot.v1",
        registryId=registry_id,
        registryVersion=registry_version,
        models=sorted(normalized, key=lambda item: (item.model_type, item.model_id, item.model_version)),
        asOf=as_of,
        availableAt=available_at,
    )
    return registry.with_computed_hash()


def validate_factor_registry_against_risk_inputs(
    registry: FactorModelRegistrySnapshotV1,
    risk_inputs: PortfolioRiskModelInputsV1,
) -> FactorModelRegistrySnapshotV1:
    if not registry.verify_registry_hash():
        raise UnifiedRuntimeContractError("U6 requires a hash-valid model registry")
    if risk_inputs.content_hash is None or risk_inputs.content_hash != risk_inputs.compute_content_hash():
        raise UnifiedRuntimeContractError("U6 requires hash-valid PortfolioRiskModelInputsV1")
    coverage_by_type = {
        "covariance": set(risk_inputs.covariance_matrix_decimal),
        "factor": set(risk_inputs.factor_loadings_decimal),
        "classification": {
            instrument_id
            for assignments in risk_inputs.classifications.values()
            for instrument_id in assignments
        },
    }
    version_by_type = {
        "covariance": risk_inputs.covariance_model_version,
        "factor": risk_inputs.factor_model_version,
        "classification": risk_inputs.classification_model_version,
    }
    factor_ids = {
        factor_id
        for loadings in risk_inputs.factor_loadings_decimal.values()
        for factor_id in loadings
    }
    for model in registry.models:
        if model.model_type not in coverage_by_type:
            continue
        if model.risk_model_inputs_hash != risk_inputs.content_hash:
            raise UnifiedRuntimeContractError(
                "registry model riskModelInputsHash does not match U3 model inputs"
            )
        if model.model_version != version_by_type[model.model_type]:
            raise UnifiedRuntimeContractError(
                f"registry {model.model_type} version does not match U3 model inputs"
            )
        if set(model.coverage_instrument_ids) != coverage_by_type[model.model_type]:
            raise UnifiedRuntimeContractError(
                f"registry {model.model_type} coverage does not match U3 model inputs"
            )
        if model.model_type == "factor" and set(model.factor_ids) != factor_ids:
            raise UnifiedRuntimeContractError(
                "registry factorIds do not match U3 model inputs"
            )
        if parse_utc_datetime(model.available_at) < parse_utc_datetime(
            risk_inputs.available_at
        ):
            raise UnifiedRuntimeContractError(
                "registry model cannot be available before its U3 inputs"
            )
    return registry


def build_strategy_exposure_profile(
    *,
    profile_id: str,
    strategy_id: str,
    effective_plan: EffectiveRuntimePlanV1,
    registry: FactorModelRegistrySnapshotV1,
    validation_evidence: StrategyValidationEvidenceV1,
    observation_instrument_ids: Sequence[str],
    execution_instrument_ids: Sequence[str],
    factor_loadings_decimal: Mapping[str, Any],
    regime_oos_performance: Sequence[RegimeOosPerformanceV1 | Mapping[str, Any]],
    turnover_decimal: Any,
    cost_sensitivity_decimal: Any,
    capacity_decimal: Any,
    tail_risk_decimal: Any,
    portfolio_marginal_contribution_decimal: Any,
    as_of: Any,
    available_at: Any,
) -> StrategyExposureProfileV1:
    if not effective_plan.verify_plan_hash():
        raise UnifiedRuntimeContractError("U6 requires a hash-valid EffectiveRuntimePlanV1")
    if not registry.verify_registry_hash():
        raise UnifiedRuntimeContractError("U6 requires a hash-valid model registry")
    if not validation_evidence.verify_evidence_hash():
        raise UnifiedRuntimeContractError("U6 requires hash-valid strategy validation evidence")
    if validation_evidence.effective_runtime_plan_hash != effective_plan.plan_hash:
        raise UnifiedRuntimeContractError(
            "strategy evidence must bind the candidate EffectiveRuntimePlanV1"
        )
    if (
        validation_evidence.workflow_id,
        validation_evidence.workflow_version,
    ) != (effective_plan.workflow_id, effective_plan.workflow_version):
        raise UnifiedRuntimeContractError(
            "strategy evidence workflow identity must match EffectiveRuntimePlanV1"
        )
    plan_instruments = {item.instrument_id for item in effective_plan.instrument_bindings}
    observation = set(observation_instrument_ids)
    execution = set(execution_instrument_ids)
    if not observation.issubset(plan_instruments) or not execution.issubset(observation):
        raise UnifiedRuntimeContractError(
            "strategy profile universe must be explicitly bound by EffectiveRuntimePlanV1"
        )
    registered_factor_ids = {
        factor_id
        for model in registry.models
        if model.model_type == "factor"
        for factor_id in model.factor_ids
    }
    if set(factor_loadings_decimal) != registered_factor_ids:
        raise UnifiedRuntimeContractError(
            "strategy factor loadings must exactly cover registered factorIds"
        )
    normalized_as_of = canonical_utc_timestamp(as_of)
    if any(
        parse_utc_datetime(item.available_at) > parse_utc_datetime(normalized_as_of)
        for item in (
            registry,
            validation_evidence,
        )
    ):
        raise UnifiedRuntimeContractError(
            "strategy profile asOf cannot precede registry or evidence availableAt"
        )
    profile = StrategyExposureProfileV1(
        schemaVersion="strategy-exposure-profile.v1",
        profileId=profile_id,
        strategyId=strategy_id,
        workflowId=effective_plan.workflow_id,
        workflowVersion=effective_plan.workflow_version,
        effectiveRuntimePlanHash=effective_plan.plan_hash,
        modelRegistryHash=registry.registry_hash,
        validationEvidenceHash=validation_evidence.evidence_hash,
        researchEligible=validation_evidence.research_eligible,
        observationInstrumentIds=list(observation_instrument_ids),
        executionInstrumentIds=list(execution_instrument_ids),
        factorLoadingsDecimal=dict(factor_loadings_decimal),
        regimeOosPerformance=[
            item
            if isinstance(item, RegimeOosPerformanceV1)
            else RegimeOosPerformanceV1.model_validate(item)
            for item in regime_oos_performance
        ],
        turnoverDecimal=turnover_decimal,
        costSensitivityDecimal=cost_sensitivity_decimal,
        capacityDecimal=capacity_decimal,
        tailRiskDecimal=tail_risk_decimal,
        portfolioMarginalContributionDecimal=portfolio_marginal_contribution_decimal,
        asOf=normalized_as_of,
        availableAt=available_at,
    )
    return profile.with_computed_hash()


__all__ = [
    "FactorModelDefinitionV1",
    "FactorModelRegistrySnapshotV1",
    "RegimeOosPerformanceV1",
    "StrategyExposureProfileV1",
    "StrategyValidationEvidenceV1",
    "ValidationStageEvidenceV1",
    "build_factor_model_registry",
    "build_strategy_exposure_profile",
    "validate_factor_registry_against_risk_inputs",
]
