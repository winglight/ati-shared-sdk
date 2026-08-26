"""U4 field-level ownership compiler for the four legacy Workflow specs."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal, Mapping, Sequence

from pydantic import Field, ValidationInfo, field_validator, model_validator

from .portfolio_risk import (
    RiskEvaluationPhase,
    RiskRuleAction,
    RiskSubjectScope,
    migrate_legacy_runtime_risk_rule,
)
from .risk_ee_spec import get_strategy_risk_rule_registry, resolve_ee_rule_semantic
from .schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    _require_text,
    canonical_decimal_string,
    compute_runtime_contract_hash,
)

WorkflowSpecLayeringMode = Literal["legacy_v2", "strategy_v3"]
SpecSource = Literal["riskSpec", "eeSpec", "orderSpec", "simulationSpec"]
SpecOwner = Literal[
    "strategy_risk_overlay",
    "portfolio_risk_policy",
    "asset_risk_policy",
    "strategy_exit_lifecycle",
    "asset_exit_policy",
    "strategy_execution_preference",
    "strategy_validation_requirements",
    "account_execution_policy",
    "execution_quality_policy",
    "simulation_environment_profile",
    "deployment_binding",
    "migration_metadata",
    "unresolved",
]
SpecDisposition = Literal["retain", "move", "read_only_compatibility", "metadata"]
SpecBehavior = Literal["PRESERVED", "REQUIRES_EXPLICIT_POLICY", "AMBIGUOUS", "UNSUPPORTED"]

OWNER_POLICY_TYPES: dict[SpecOwner, str] = {
    "strategy_risk_overlay": "strategy_risk",
    "portfolio_risk_policy": "account_risk",
    "asset_risk_policy": "asset_risk",
    "strategy_exit_lifecycle": "strategy_exit",
    "asset_exit_policy": "asset_exit",
    "account_execution_policy": "account_execution",
    "execution_quality_policy": "execution_quality",
    "simulation_environment_profile": "simulation_environment",
}

_STRATEGY_RISK_SCOPES = {"strategy_portfolio", "position_group", "order_intent"}
_ASSET_EE_SEMANTIC_PREFIXES = ("session_close.", "stale_data.", "emergency_exit.")
_EE_EXECUTION_MECHANIC_TOKENS = {
    "ordertype",
    "orderlink",
    "retry",
    "fallback",
    "cancelbeforereplace",
    "maxattempts",
    "timeoutms",
    "slippage",
    "stalequote",
}

# These mappings are narrow legacy-scope interpretations, not runtime defaults.
# They make persisted v2 semantics explicit where the old scope already identifies
# one U4 subject/phase pair. Unknown combinations remain fail-closed.
_LEGACY_SCOPE_RISK_SELECTIONS: dict[
    tuple[str, str], tuple[RiskSubjectScope, RiskEvaluationPhase]
] = {
    ("market_close_protection", "preEntry"): ("asset", "pre_trade"),
    ("max_symbol_position", "position"): ("position_group", "pre_trade"),
    ("period_loss_budget", "account"): ("account_portfolio", "continuous"),
    ("reference_stop_distance_band", "preEntry"): (
        "strategy_portfolio",
        "pre_trade",
    ),
    ("risk_budget_position_sizing", "order"): ("order_intent", "pre_trade"),
}


def canonicalize_legacy_spec_value(value: Any) -> Any:
    """Convert permissive v2 values into deterministic preview-only primitives."""

    if isinstance(value, Mapping):
        return {
            str(key): canonicalize_legacy_spec_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [canonicalize_legacy_spec_value(item) for item in value]
    if isinstance(value, Decimal):
        return canonical_decimal_string(value)
    if isinstance(value, float):
        return canonical_decimal_string(Decimal(str(value)))
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise UnifiedRuntimeContractError(
        f"unsupported legacy spec value: {type(value).__name__}"
    )


class LegacyRiskMigrationSelectionV1(UnifiedRuntimeModel):
    source_path: str = Field(alias="sourcePath")
    subject_scope: RiskSubjectScope = Field(alias="subjectScope")
    phase: RiskEvaluationPhase

    @field_validator("source_path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        return _require_text(value, "sourcePath")


class WorkflowSpecLayeringInputV1(UnifiedRuntimeModel):
    schema_version: Literal["workflow-spec-layering-input.v1"] = Field(alias="schemaVersion")
    workflow_id: str = Field(alias="workflowId")
    workflow_version: int = Field(alias="workflowVersion", ge=1)
    layering_mode: WorkflowSpecLayeringMode = Field(alias="layeringMode")
    risk_spec: dict[str, Any] = Field(default_factory=dict, alias="riskSpec")
    ee_spec: dict[str, Any] = Field(default_factory=dict, alias="eeSpec")
    order_spec: dict[str, Any] = Field(default_factory=dict, alias="orderSpec")
    simulation_spec: dict[str, Any] = Field(default_factory=dict, alias="simulationSpec")
    risk_migration_selections: list[LegacyRiskMigrationSelectionV1] = Field(
        default_factory=list, alias="riskMigrationSelections"
    )

    @field_validator("workflow_id")
    @classmethod
    def _validate_workflow_id(cls, value: str) -> str:
        return _require_identifier(value, "workflowId")

    @model_validator(mode="after")
    def _validate_selections(self) -> "WorkflowSpecLayeringInputV1":
        paths = [item.source_path for item in self.risk_migration_selections]
        if len(paths) != len(set(paths)):
            raise UnifiedRuntimeContractError(
                "riskMigrationSelections must be unique by sourcePath"
            )
        return self


class SpecOwnershipAssignmentV1(UnifiedRuntimeModel):
    source_spec: SpecSource = Field(alias="sourceSpec")
    source_path: str = Field(alias="sourcePath")
    field_family: str = Field(alias="fieldFamily")
    source_value_hash: str = Field(alias="sourceValueHash")
    disposition: SpecDisposition
    target_owner: SpecOwner = Field(alias="targetOwner")
    target_policy_type: str | None = Field(default=None, alias="targetPolicyType")
    behavior: SpecBehavior
    reason: str

    @field_validator("source_path", "field_family", "reason")
    @classmethod
    def _validate_text(cls, value: str, info: Any) -> str:
        return _require_text(value, info.field_name)

    @field_validator("source_value_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str:
        return _require_sha256(value, "sourceValueHash")

    @field_validator("target_policy_type")
    @classmethod
    def _validate_policy_type(cls, value: str | None) -> str | None:
        return None if value is None else _require_identifier(value, "targetPolicyType")

    @model_validator(mode="after")
    def _validate_owner_policy(self) -> "SpecOwnershipAssignmentV1":
        expected = OWNER_POLICY_TYPES.get(self.target_owner)
        if self.target_policy_type != expected:
            raise UnifiedRuntimeContractError(
                "targetPolicyType must match the canonical owner binding"
            )
        return self


class SpecMigrationIssueV1(UnifiedRuntimeModel):
    severity: Literal["blocking", "warning"]
    code: str
    source_path: str = Field(alias="sourcePath")
    message: str

    @field_validator("code")
    @classmethod
    def _validate_code(cls, value: str) -> str:
        return _require_identifier(value, "migration issue code")

    @field_validator("source_path", "message")
    @classmethod
    def _validate_text(cls, value: str, info: Any) -> str:
        return _require_text(value, info.field_name)


class StrategyRiskOverlayRuleV3(UnifiedRuntimeModel):
    rule_id: str = Field(alias="ruleId")
    rule_type: str = Field(alias="ruleType")
    subject_scope: Literal["strategy_portfolio", "position_group", "order_intent"] = Field(
        alias="subjectScope"
    )
    phase: RiskEvaluationPhase
    action: RiskRuleAction
    hard_constraint: bool = Field(default=True, alias="hardConstraint")
    params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("rule_id", "rule_type")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("params", mode="before")
    @classmethod
    def _normalize_params(cls, value: Any) -> dict[str, Any]:
        normalized = canonicalize_legacy_spec_value(value)
        if not isinstance(normalized, dict):
            raise UnifiedRuntimeContractError("strategy risk params must be an object")
        return normalized


class StrategyRiskOverlayV3(UnifiedRuntimeModel):
    schema_version: Literal["strategy-risk-overlay.v3"] = Field(alias="schemaVersion")
    rules: list[StrategyRiskOverlayRuleV3] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_rules(self, info: ValidationInfo) -> "StrategyRiskOverlayV3":
        identities = [(item.rule_id, item.subject_scope, item.phase) for item in self.rules]
        if len(identities) != len(set(identities)):
            raise UnifiedRuntimeContractError("strategy risk overlay rules must be unique")
        # Legacy ownership previews intentionally preserve source parameter
        # names so reviewers can see migration work.  Only authoritative V3
        # save/compile boundaries opt into the executable settings contract.
        if not (isinstance(info.context, Mapping) and info.context.get("strict_risk_contract")):
            return self
        registry = get_strategy_risk_rule_registry()
        internal_pending_rules = {
            "pending_order_max_age": ("order_intent", "pending_order", "maxAgeBars"),
            "pending_order_reference_invalidation": (
                "order_intent",
                "pending_order",
                "reference",
            ),
        }
        for item in self.rules:
            if item.rule_type == "max_open_positions":
                raise UnifiedRuntimeContractError(
                    "Unsupported Strategy Risk V3 ruleType: max_open_positions. "
                    "It limits the number of distinct open symbols and cannot represent the "
                    "Risk Spec setting max_symbol_position/maxSymbolPosition."
                )
            contract = registry.get(item.rule_type)
            if contract is not None:
                # The defect fixed here is specifically the single-symbol
                # quantity contract. Other historical v3 migration previews
                # still contain legacy parameter aliases and are normalized by
                # their dedicated migration path.
                if item.rule_type != "max_symbol_position":
                    continue
                expected_scope = str(contract["subjectScope"])
                expected_phase = str(contract["phase"])
                required_param = str(contract["requiredParam"])
            elif item.rule_type in internal_pending_rules:
                expected_scope, expected_phase, required_param = internal_pending_rules[
                    item.rule_type
                ]
            else:
                continue
            if item.subject_scope != expected_scope or item.phase != expected_phase:
                raise UnifiedRuntimeContractError(
                    f"Strategy Risk V3 {item.rule_type} requires "
                    f"{expected_scope}/{expected_phase}."
                )
            required_value = item.params.get(required_param)
            if item.rule_type == "time_window_gate":
                if not isinstance(required_value, list) or not required_value:
                    raise UnifiedRuntimeContractError(
                        "Strategy Risk V3 time_window_gate requires non-empty params.windows."
                    )
            elif item.rule_type == "pending_order_reference_invalidation":
                if not isinstance(required_value, str) or not required_value.strip():
                    raise UnifiedRuntimeContractError(
                        "Strategy Risk V3 pending_order_reference_invalidation requires "
                        "non-empty params.reference."
                    )
            else:
                if isinstance(required_value, bool):
                    numeric_value = None
                else:
                    try:
                        numeric_value = Decimal(str(required_value))
                    except (ValueError, ArithmeticError):
                        numeric_value = None
                if numeric_value is None or numeric_value <= 0:
                    raise UnifiedRuntimeContractError(
                        f"Strategy Risk V3 {item.rule_type} requires positive "
                        f"params.{required_param}."
                    )
        return self


class StrategyExitRuleV3(UnifiedRuntimeModel):
    rule_id: str = Field(alias="ruleId")
    layer: Literal["risk", "profit", "state"]
    semantic: str
    enabled: bool = True
    trigger_params: dict[str, Any] = Field(default_factory=dict, alias="triggerParams")

    @field_validator("rule_id", "semantic")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("trigger_params", mode="before")
    @classmethod
    def _normalize_params(cls, value: Any) -> dict[str, Any]:
        normalized = canonicalize_legacy_spec_value(value)
        if not isinstance(normalized, dict):
            raise UnifiedRuntimeContractError("exit trigger params must be an object")
        return normalized


class StrategyExitLifecycleV3(UnifiedRuntimeModel):
    schema_version: Literal["strategy-exit-lifecycle.v3"] = Field(alias="schemaVersion")
    rules: list[StrategyExitRuleV3] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_rules(self) -> "StrategyExitLifecycleV3":
        rule_ids = [item.rule_id for item in self.rules]
        if len(rule_ids) != len(set(rule_ids)):
            raise UnifiedRuntimeContractError("strategy exit rules must have unique ruleId")
        if any(item.semantic.startswith(_ASSET_EE_SEMANTIC_PREFIXES) for item in self.rules):
            raise UnifiedRuntimeContractError(
                "Asset/session/emergency EE semantics are forbidden in strategy lifecycle v3"
            )
        return self


class StrategyExecutionPreferenceItemV3(UnifiedRuntimeModel):
    preference_type: Literal[
        "order_style",
        "time_in_force",
        "urgency",
        "deadline",
        "participation",
        "rebalance_tolerance",
    ] = Field(alias="preferenceType")
    source_path: str = Field(alias="sourcePath")
    value: Any

    @field_validator("source_path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        return _require_text(value, "sourcePath")

    @field_validator("value", mode="before")
    @classmethod
    def _normalize_value(cls, value: Any) -> Any:
        return canonicalize_legacy_spec_value(value)


class StrategyExecutionPreferenceV3(UnifiedRuntimeModel):
    schema_version: Literal["strategy-execution-preference.v3"] = Field(alias="schemaVersion")
    preferences: list[StrategyExecutionPreferenceItemV3] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_preferences(self) -> "StrategyExecutionPreferenceV3":
        paths = [item.source_path for item in self.preferences]
        if len(paths) != len(set(paths)):
            raise UnifiedRuntimeContractError("execution preference paths must be unique")
        return self


class StrategyValidationRequirementV3(UnifiedRuntimeModel):
    requirement_type: Literal[
        "profile",
        "window",
        "cost_stress",
        "monte_carlo",
        "promotion_threshold",
        "validation_mode",
    ] = Field(alias="requirementType")
    source_path: str = Field(alias="sourcePath")
    value: Any

    @field_validator("source_path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        return _require_text(value, "sourcePath")

    @field_validator("value", mode="before")
    @classmethod
    def _normalize_value(cls, value: Any) -> Any:
        return canonicalize_legacy_spec_value(value)


class StrategyValidationRequirementsV3(UnifiedRuntimeModel):
    schema_version: Literal["strategy-validation-requirements.v3"] = Field(
        alias="schemaVersion"
    )
    requirements: list[StrategyValidationRequirementV3] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_requirements(self) -> "StrategyValidationRequirementsV3":
        paths = [item.source_path for item in self.requirements]
        if len(paths) != len(set(paths)):
            raise UnifiedRuntimeContractError("validation requirement paths must be unique")
        return self


class StrategySpecV3ProjectionV1(UnifiedRuntimeModel):
    risk_overlay: StrategyRiskOverlayV3 = Field(alias="riskOverlay")
    exit_lifecycle: StrategyExitLifecycleV3 = Field(alias="exitLifecycle")
    execution_preference: StrategyExecutionPreferenceV3 = Field(alias="executionPreference")
    validation_requirements: StrategyValidationRequirementsV3 = Field(
        alias="validationRequirements"
    )


class SpecOwnershipMigrationPreviewV1(UnifiedRuntimeModel):
    schema_version: Literal["spec-ownership-migration-preview.v1"] = Field(alias="schemaVersion")
    preview_id: str = Field(alias="previewId")
    workflow_id: str = Field(alias="workflowId")
    workflow_version: int = Field(alias="workflowVersion", ge=1)
    source_layering_mode: WorkflowSpecLayeringMode = Field(alias="sourceLayeringMode")
    authority_mode: Literal[
        "legacy_authoritative_compiler_shadow",
        "new_authoritative_legacy_shadow",
    ] = Field(alias="authorityMode")
    status: Literal["READY", "BLOCKED"]
    assignments: list[SpecOwnershipAssignmentV1]
    required_policy_types: list[str] = Field(alias="requiredPolicyTypes")
    strategy_projection: StrategySpecV3ProjectionV1 = Field(alias="strategyProjection")
    issues: list[SpecMigrationIssueV1] = Field(default_factory=list)
    preview_hash: str | None = Field(default=None, alias="previewHash")

    @field_validator("preview_id", "workflow_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("required_policy_types")
    @classmethod
    def _validate_policy_types(cls, value: list[str]) -> list[str]:
        normalized = sorted(_require_identifier(item, "requiredPolicyTypes") for item in value)
        if len(normalized) != len(set(normalized)):
            raise UnifiedRuntimeContractError("requiredPolicyTypes must be unique")
        return normalized

    @field_validator("preview_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str | None:
        return None if value is None else _require_sha256(value, "previewHash")

    @model_validator(mode="after")
    def _validate_preview(self) -> "SpecOwnershipMigrationPreviewV1":
        paths = [(item.source_spec, item.source_path) for item in self.assignments]
        if len(paths) != len(set(paths)):
            raise UnifiedRuntimeContractError(
                "each legacy source path must have exactly one ownership assignment"
            )
        has_blocking = any(item.severity == "blocking" for item in self.issues)
        if (self.status == "BLOCKED") != has_blocking:
            raise UnifiedRuntimeContractError("preview status must reflect blocking issues")
        expected_policy_types = sorted(
            {
                item.target_policy_type
                for item in self.assignments
                if item.target_policy_type is not None
            }
        )
        if self.required_policy_types != expected_policy_types:
            raise UnifiedRuntimeContractError(
                "requiredPolicyTypes must match ownership assignments"
            )
        if self.preview_hash is not None and self.preview_hash != self.compute_preview_hash():
            raise UnifiedRuntimeContractError("previewHash does not match ownership preview")
        return self

    def compute_preview_hash(self) -> str:
        return compute_runtime_contract_hash(self, exclude_root_fields={"previewHash"})

    def verify_preview_hash(self) -> bool:
        return self.preview_hash == self.compute_preview_hash()

    def with_computed_hash(self) -> "SpecOwnershipMigrationPreviewV1":
        return self.model_copy(update={"preview_hash": self.compute_preview_hash()})


class SpecLayeringParityArtifactV1(UnifiedRuntimeModel):
    schema_version: Literal["spec-layering-parity-artifact.v1"] = Field(
        alias="schemaVersion"
    )
    artifact_id: str = Field(alias="artifactId")
    workflow_id: str = Field(alias="workflowId")
    legacy_preview_hash: str = Field(alias="legacyPreviewHash")
    strategy_v3_preview_hash: str = Field(alias="strategyV3PreviewHash")
    strategy_projection_hash: str = Field(alias="strategyProjectionHash")
    effective_policy_types: list[str] = Field(alias="effectivePolicyTypes")
    status: Literal["PARITY", "BLOCKED"]
    differences: list[str] = Field(default_factory=list)
    artifact_hash: str | None = Field(default=None, alias="artifactHash")

    @field_validator("artifact_id", "workflow_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "legacy_preview_hash",
        "strategy_v3_preview_hash",
        "strategy_projection_hash",
        "artifact_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @field_validator("effective_policy_types")
    @classmethod
    def _normalize_policy_types(cls, value: list[str]) -> list[str]:
        normalized = sorted(_require_identifier(item, "effectivePolicyTypes") for item in value)
        if len(normalized) != len(set(normalized)):
            raise UnifiedRuntimeContractError("effectivePolicyTypes must be unique")
        return normalized

    @field_validator("differences")
    @classmethod
    def _normalize_differences(cls, value: list[str]) -> list[str]:
        return sorted(_require_text(item, "differences") for item in value)

    @model_validator(mode="after")
    def _validate_artifact(self) -> "SpecLayeringParityArtifactV1":
        if (self.status == "BLOCKED") != bool(self.differences):
            raise UnifiedRuntimeContractError("parity status must reconcile with differences")
        if self.artifact_hash is not None and self.artifact_hash != self.compute_artifact_hash():
            raise UnifiedRuntimeContractError("artifactHash does not match spec parity content")
        return self

    def compute_artifact_hash(self) -> str:
        return compute_runtime_contract_hash(self, exclude_root_fields={"artifactHash"})

    def with_computed_hash(self) -> "SpecLayeringParityArtifactV1":
        return self.model_copy(update={"artifact_hash": self.compute_artifact_hash()})


def _value_hash(value: Any) -> str:
    return compute_runtime_contract_hash(canonicalize_legacy_spec_value(value))


def _assignment(
    *,
    source_spec: SpecSource,
    source_path: str,
    field_family: str,
    value: Any,
    disposition: SpecDisposition,
    owner: SpecOwner,
    behavior: SpecBehavior = "PRESERVED",
    reason: str,
) -> SpecOwnershipAssignmentV1:
    return SpecOwnershipAssignmentV1(
        sourceSpec=source_spec,
        sourcePath=source_path,
        fieldFamily=field_family,
        sourceValueHash=_value_hash(value),
        disposition=disposition,
        targetOwner=owner,
        targetPolicyType=OWNER_POLICY_TYPES.get(owner),
        behavior=behavior,
        reason=reason,
    )


def _walk_leaves(value: Any, path: str) -> list[tuple[str, Any]]:
    if isinstance(value, Mapping):
        if not value:
            return [(path, {})]
        result: list[tuple[str, Any]] = []
        for key, item in sorted(value.items(), key=lambda pair: str(pair[0])):
            result.extend(_walk_leaves(item, f"{path}.{key}"))
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        if not value:
            return [(path, [])]
        result = []
        for index, item in enumerate(value):
            result.extend(_walk_leaves(item, f"{path}[{index}]"))
        return result
    return [(path, value)]


def _project_ee_trigger_params(value: Any, path: str) -> Any:
    """Preserve nested trigger structure while removing broker-owned mechanics."""

    if isinstance(value, Mapping):
        projected: dict[str, Any] = {}
        for key, item in sorted(value.items(), key=lambda pair: str(pair[0])):
            child_path = f"{path}.{key}"
            token = child_path.lower().replace("_", "")
            if any(marker in token for marker in _EE_EXECUTION_MECHANIC_TOKENS):
                continue
            projected[str(key)] = _project_ee_trigger_params(item, child_path)
        return projected
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [
            _project_ee_trigger_params(item, f"{path}[{index}]")
            for index, item in enumerate(value)
        ]
    return value


def _risk_owner(scope: RiskSubjectScope) -> SpecOwner:
    if scope in _STRATEGY_RISK_SCOPES:
        return "strategy_risk_overlay"
    if scope == "asset":
        return "asset_risk_policy"
    return "portfolio_risk_policy"


def _compile_risk_spec(
    risk_spec: Mapping[str, Any],
    selections: Mapping[str, LegacyRiskMigrationSelectionV1],
    assignments: list[SpecOwnershipAssignmentV1],
    issues: list[SpecMigrationIssueV1],
) -> list[StrategyRiskOverlayRuleV3]:
    projected: list[StrategyRiskOverlayRuleV3] = []
    known_top = {
        "schemaVersion",
        "riskSpecId",
        "enabled",
        "mode",
        "scope",
        "target",
        "rules",
        "arbitration",
        "telemetry",
        "strategyRules",
        "assetRules",
        "globalRules",
    }
    for key, value in sorted(risk_spec.items()):
        if key == "rules":
            continue
        path = f"riskSpec.{key}"
        if key not in known_top:
            assignments.append(
                _assignment(
                    source_spec="riskSpec",
                    source_path=path,
                    field_family="unknown_risk_field",
                    value=value,
                    disposition="move",
                    owner="unresolved",
                    behavior="UNSUPPORTED",
                    reason="v2 risk field has no registered U4 owner",
                )
            )
            issues.append(
                SpecMigrationIssueV1(
                    severity="blocking",
                    code="UNCLASSIFIED_RISK_FIELD",
                    sourcePath=path,
                    message="Risk field requires an explicit U4 ownership mapping.",
                )
            )
            continue
        if key == "target":
            owner: SpecOwner = "deployment_binding"
            disposition: SpecDisposition = "move"
            family = "deployment_target"
        elif key in {"strategyRules", "assetRules", "globalRules"}:
            owner = {
                "strategyRules": "strategy_risk_overlay",
                "assetRules": "asset_risk_policy",
                "globalRules": "portfolio_risk_policy",
            }[key]
            disposition = "retain" if key == "strategyRules" else "move"
            family = "legacy_alternate_rule_shape"
            issues.append(
                SpecMigrationIssueV1(
                    severity="blocking",
                    code="ALTERNATE_RISK_RULE_SHAPE_REQUIRES_MAPPING",
                    sourcePath=path,
                    message="Alternate v2 rule arrays require explicit conversion before U4 promotion.",
                )
            )
        else:
            owner = "migration_metadata"
            disposition = "metadata"
            family = "spec_metadata"
        assignments.append(
            _assignment(
                source_spec="riskSpec",
                source_path=path,
                field_family=family,
                value=value,
                disposition=disposition,
                owner=owner,
                behavior="AMBIGUOUS" if key in {"strategyRules", "assetRules", "globalRules"} else "PRESERVED",
                reason="U4 risk ownership registry",
            )
        )

    raw_rules = risk_spec.get("rules")
    if raw_rules is None:
        return projected
    if not isinstance(raw_rules, Mapping):
        path = "riskSpec.rules"
        assignments.append(
            _assignment(
                source_spec="riskSpec",
                source_path=path,
                field_family="risk_rules",
                value=raw_rules,
                disposition="move",
                owner="unresolved",
                behavior="UNSUPPORTED",
                reason="riskSpec.rules must be an object grouped by legacy phase",
            )
        )
        issues.append(
            SpecMigrationIssueV1(
                severity="blocking",
                code="INVALID_RISK_RULES_SHAPE",
                sourcePath=path,
                message="riskSpec.rules must be a mapping.",
            )
        )
        return projected
    for legacy_scope, rows in sorted(raw_rules.items(), key=lambda pair: str(pair[0])):
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes, bytearray)):
            rows = [rows]
        for index, raw_rule in enumerate(rows):
            path = f"riskSpec.rules.{legacy_scope}[{index}]"
            if not isinstance(raw_rule, Mapping):
                assignments.append(
                    _assignment(
                        source_spec="riskSpec",
                        source_path=path,
                        field_family="risk_rule",
                        value=raw_rule,
                        disposition="move",
                        owner="unresolved",
                        behavior="UNSUPPORTED",
                        reason="risk rule must be an object",
                    )
                )
                issues.append(
                    SpecMigrationIssueV1(
                        severity="blocking",
                        code="INVALID_RISK_RULE",
                        sourcePath=path,
                        message="Legacy risk rule must be an object.",
                    )
                )
                continue
            normalized_rule = canonicalize_legacy_spec_value(raw_rule)
            assert isinstance(normalized_rule, dict)
            normalized_rule["scope"] = str(legacy_scope)
            selection = selections.get(path)
            rule_type = str(
                normalized_rule.get("type") or normalized_rule.get("ruleType") or ""
            )
            if rule_type == "pyramiding_disabled" and legacy_scope == "position":
                assignments.append(
                    _assignment(
                        source_spec="riskSpec",
                        source_path=path,
                        field_family="strategy_risk_rule",
                        value=normalized_rule,
                        disposition="retain",
                        owner="strategy_risk_overlay",
                        behavior="PRESERVED",
                        reason=(
                            "legacy position pyramiding guard maps to strategy pre-trade risk; "
                            "runtime promotion remains gated on semantic coverage"
                        ),
                    )
                )
                projected.append(
                    StrategyRiskOverlayRuleV3(
                        ruleId=normalized_rule.get("ruleId") or normalized_rule.get("id"),
                        ruleType=rule_type,
                        subjectScope="strategy_portfolio",
                        phase="pre_trade",
                        action=normalized_rule.get("action") or "block",
                        hardConstraint=normalized_rule.get("hardConstraint", True),
                        params=normalized_rule.get("params") or {},
                    )
                )
                issues.append(
                    SpecMigrationIssueV1(
                        severity="warning",
                        code="STRATEGY_RISK_RUNTIME_SEMANTIC_REQUIRED",
                        sourcePath=path,
                        message=(
                            "pyramiding_disabled is preserved in strategy v3, but runtime "
                            "promotion requires explicit semantic coverage."
                        ),
                    )
                )
                continue
            inferred_selection = _LEGACY_SCOPE_RISK_SELECTIONS.get(
                (rule_type, str(legacy_scope))
            )
            try:
                migration = migrate_legacy_runtime_risk_rule(
                    normalized_rule,
                    source_policy_id="u4-migration-preview",
                    source_policy_version="1",
                    subject_scope=(
                        selection.subject_scope
                        if selection is not None
                        else None if inferred_selection is None else inferred_selection[0]
                    ),
                    phase=(
                        selection.phase
                        if selection is not None
                        else None if inferred_selection is None else inferred_selection[1]
                    ),
                )
            except (ValueError, UnifiedRuntimeContractError) as exc:
                assignments.append(
                    _assignment(
                        source_spec="riskSpec",
                        source_path=path,
                        field_family="risk_rule",
                        value=normalized_rule,
                        disposition="move",
                        owner="unresolved",
                        behavior="AMBIGUOUS",
                        reason=str(exc),
                    )
                )
                issues.append(
                    SpecMigrationIssueV1(
                        severity="blocking",
                        code="RISK_RULE_SELECTION_REQUIRED",
                        sourcePath=path,
                        message=str(exc),
                    )
                )
                continue
            owner = _risk_owner(migration.selected_subject_scope)
            assignments.append(
                _assignment(
                    source_spec="riskSpec",
                    source_path=path,
                    field_family="risk_rule",
                    value=normalized_rule,
                    disposition="retain" if owner == "strategy_risk_overlay" else "move",
                    owner=owner,
                    behavior=(
                        "PRESERVED"
                        if owner == "strategy_risk_overlay"
                        else "REQUIRES_EXPLICIT_POLICY"
                    ),
                    reason=(
                        f"legacy rule maps to {migration.selected_subject_scope}/"
                        f"{migration.selected_phase}"
                    ),
                )
            )
            if owner == "strategy_risk_overlay":
                projected.append(
                    StrategyRiskOverlayRuleV3(
                        ruleId=migration.migrated_rule.rule_id,
                        ruleType=migration.migrated_rule.rule_type,
                        subjectScope=migration.selected_subject_scope,
                        phase=migration.selected_phase,
                        action=migration.migrated_rule.action,
                        hardConstraint=migration.migrated_rule.hard_constraint,
                        params=migration.migrated_rule.params,
                    )
                )
    return sorted(projected, key=lambda item: (item.rule_id, item.subject_scope, item.phase))


def _compile_ee_spec(
    ee_spec: Mapping[str, Any],
    assignments: list[SpecOwnershipAssignmentV1],
    issues: list[SpecMigrationIssueV1],
) -> list[StrategyExitRuleV3]:
    projected: list[StrategyExitRuleV3] = []
    strategy = ee_spec.get("strategyEESpec")
    known_top = {
        "schemaVersion",
        "eeSpecId",
        "enabled",
        "mode",
        "strategyEESpec",
        "legacyAssetEESpec",
        "fallbackPolicy",
    }
    for key, value in sorted(ee_spec.items()):
        if key == "strategyEESpec":
            continue
        path = f"eeSpec.{key}"
        if key not in known_top:
            owner: SpecOwner = "unresolved"
            behavior: SpecBehavior = "UNSUPPORTED"
            issues.append(
                SpecMigrationIssueV1(
                    severity="blocking",
                    code="UNCLASSIFIED_EE_FIELD",
                    sourcePath=path,
                    message="EE field requires an explicit U4 ownership mapping.",
                )
            )
        elif key in {"legacyAssetEESpec", "fallbackPolicy"}:
            owner = "asset_exit_policy"
            behavior = "REQUIRES_EXPLICIT_POLICY"
        else:
            owner = "migration_metadata"
            behavior = "PRESERVED"
        assignments.append(
            _assignment(
                source_spec="eeSpec",
                source_path=path,
                field_family=(
                    "legacy_asset_exit_compatibility"
                    if key in {"legacyAssetEESpec", "fallbackPolicy"}
                    else "spec_metadata"
                ),
                value=value,
                disposition=(
                    "read_only_compatibility"
                    if key == "legacyAssetEESpec"
                    else "move"
                    if key == "fallbackPolicy"
                    else "metadata"
                ),
                owner=owner,
                behavior=behavior,
                reason=(
                    "legacyAssetEESpec is read-only and migrates to AssetExitPolicy"
                    if key == "legacyAssetEESpec"
                    else "U4 EE ownership registry"
                ),
            )
        )
    if strategy is None:
        return projected
    if not isinstance(strategy, Mapping):
        path = "eeSpec.strategyEESpec"
        assignments.append(
            _assignment(
                source_spec="eeSpec",
                source_path=path,
                field_family="strategy_exit_lifecycle",
                value=strategy,
                disposition="retain",
                owner="unresolved",
                behavior="UNSUPPORTED",
                reason="strategyEESpec must be an object",
            )
        )
        issues.append(
            SpecMigrationIssueV1(
                severity="blocking",
                code="INVALID_STRATEGY_EE_SHAPE",
                sourcePath=path,
                message="strategyEESpec must be an object.",
            )
        )
        return projected
    for key, value in sorted(strategy.items()):
        if key == "layers":
            continue
        path = f"eeSpec.strategyEESpec.{key}"
        if key == "target":
            owner: SpecOwner = "deployment_binding"
            disposition: SpecDisposition = "move"
            family = "deployment_target"
        elif key in {"templateId", "scope"}:
            owner = "migration_metadata"
            disposition = "metadata"
            family = "spec_metadata"
        elif key in {"runtime", "arbitration", "telemetry"}:
            owner = "strategy_exit_lifecycle"
            disposition = "retain"
            family = "strategy_exit_runtime"
        else:
            owner = "unresolved"
            disposition = "move"
            family = "unknown_ee_field"
            issues.append(
                SpecMigrationIssueV1(
                    severity="blocking",
                    code="UNCLASSIFIED_STRATEGY_EE_FIELD",
                    sourcePath=path,
                    message="Strategy EE field requires an explicit U4 owner.",
                )
            )
        assignments.append(
            _assignment(
                source_spec="eeSpec",
                source_path=path,
                field_family=family,
                value=value,
                disposition=disposition,
                owner=owner,
                behavior="UNSUPPORTED" if owner == "unresolved" else "PRESERVED",
                reason="U4 Strategy EE ownership registry",
            )
        )
    layers = strategy.get("layers")
    if not isinstance(layers, Mapping):
        if layers is not None:
            issues.append(
                SpecMigrationIssueV1(
                    severity="blocking",
                    code="INVALID_EE_LAYERS",
                    sourcePath="eeSpec.strategyEESpec.layers",
                    message="EE layers must be an object.",
                )
            )
        return projected
    for layer, rows in sorted(layers.items(), key=lambda pair: str(pair[0])):
        if isinstance(rows, Mapping):
            rows = rows.get("rules", [])
        if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes, bytearray)):
            rows = [rows]
        for index, raw_rule in enumerate(rows):
            root = f"eeSpec.strategyEESpec.layers.{layer}[{index}]"
            if not isinstance(raw_rule, Mapping):
                assignments.append(
                    _assignment(
                        source_spec="eeSpec",
                        source_path=root,
                        field_family="ee_rule",
                        value=raw_rule,
                        disposition="retain",
                        owner="unresolved",
                        behavior="UNSUPPORTED",
                        reason="EE rule must be an object",
                    )
                )
                issues.append(
                    SpecMigrationIssueV1(
                        severity="blocking",
                        code="INVALID_EE_RULE",
                        sourcePath=root,
                        message="EE rule must be an object.",
                    )
                )
                continue
            normalized = canonicalize_legacy_spec_value(raw_rule)
            assert isinstance(normalized, dict)
            params = normalized.get("params") if isinstance(normalized.get("params"), dict) else {}
            semantic = resolve_ee_rule_semantic(str(normalized.get("type") or ""), params)
            if semantic is None:
                issues.append(
                    SpecMigrationIssueV1(
                        severity="blocking",
                        code="UNRESOLVED_EE_SEMANTIC",
                        sourcePath=root,
                        message="EE rule semantic is unsupported or ambiguous.",
                    )
                )
                rule_owner: SpecOwner = "unresolved"
            elif semantic.startswith(_ASSET_EE_SEMANTIC_PREFIXES):
                rule_owner = "asset_exit_policy"
            else:
                rule_owner = "strategy_exit_lifecycle"
            trigger_params: dict[str, Any] = {}
            for key in ("ruleId", "layer", "type", "enabled"):
                if key not in normalized and key != "layer":
                    continue
                value = layer if key == "layer" else normalized.get(key)
                assignments.append(
                    _assignment(
                        source_spec="eeSpec",
                        source_path=f"{root}.{key}",
                        field_family="ee_rule_identity",
                        value=value,
                        disposition="retain" if rule_owner == "strategy_exit_lifecycle" else "move",
                        owner=rule_owner,
                        behavior=(
                            "PRESERVED"
                            if rule_owner == "strategy_exit_lifecycle"
                            else "REQUIRES_EXPLICIT_POLICY"
                            if rule_owner == "asset_exit_policy"
                            else "UNSUPPORTED"
                        ),
                        reason=f"EE semantic {semantic or 'unresolved'}",
                    )
                )
            for param_path, value in _walk_leaves(params, f"{root}.params"):
                token = param_path.lower().replace("_", "")
                mechanics = any(item in token for item in _EE_EXECUTION_MECHANIC_TOKENS)
                owner = "account_execution_policy" if mechanics else rule_owner
                assignments.append(
                    _assignment(
                        source_spec="eeSpec",
                        source_path=param_path,
                        field_family="exit_execution_mechanics" if mechanics else "exit_trigger",
                        value=value,
                        disposition=(
                            "move"
                            if mechanics or rule_owner != "strategy_exit_lifecycle"
                            else "retain"
                        ),
                        owner=owner,
                        behavior=(
                            "PRESERVED"
                            if owner == "strategy_exit_lifecycle"
                            else "REQUIRES_EXPLICIT_POLICY"
                            if owner != "unresolved"
                            else "UNSUPPORTED"
                        ),
                        reason=(
                            "broker/OMS exit mechanics move to AccountExecutionPolicy"
                            if mechanics
                            else f"EE semantic {semantic or 'unresolved'}"
                        ),
                    )
                )
            if rule_owner == "strategy_exit_lifecycle":
                projected_params = _project_ee_trigger_params(params, f"{root}.params")
                assert isinstance(projected_params, dict)
                trigger_params = projected_params
            if rule_owner == "strategy_exit_lifecycle" and semantic is not None:
                projected.append(
                    StrategyExitRuleV3(
                        ruleId=normalized.get("ruleId"),
                        layer=layer,
                        semantic=semantic,
                        enabled=normalized.get("enabled", True),
                        triggerParams=trigger_params,
                    )
                )
    return sorted(projected, key=lambda item: item.rule_id)


def _order_leaf_owner(path: str) -> tuple[SpecOwner, str, SpecDisposition, SpecBehavior, str | None]:
    token = path.lower().replace("_", "")
    if any(
        item in token
        for item in (
            "allowlive",
            "requirehuman",
            "requireshuman",
            "manualreview",
            "channel",
            "capabilit",
            "brokersupport",
            "allowedordertype",
            "executiontarget",
            "adapterid",
            "killswitch",
            "exitprotection",
            "retry",
            "fallback",
            "failurepolicy",
            "cancelbeforereplace",
        )
    ):
        return (
            "account_execution_policy",
            "execution_authority_or_mechanics",
            "move",
            "REQUIRES_EXPLICIT_POLICY",
            None,
        )
    if any(item in token for item in ("slippage", "stalequote", "fillprobability", "lossprobability")):
        return (
            "execution_quality_policy",
            "runtime_execution_quality",
            "move",
            "REQUIRES_EXPLICIT_POLICY",
            None,
        )
    if "defaultquantity" in token or "quantitysizing" in token:
        return (
            "strategy_risk_overlay",
            "strategy_position_sizing",
            "move",
            "REQUIRES_EXPLICIT_POLICY",
            None,
        )
    preference_type: str | None = None
    if any(
        item in token
        for item in (
            "ordertype",
            "ordermode",
            "limitformula",
            ".entry.mode",
            ".exit.mode",
        )
    ):
        preference_type = "order_style"
    elif "timeinforce" in token:
        preference_type = "time_in_force"
    elif "urgency" in token:
        preference_type = "urgency"
    elif "deadline" in token or "maxage" in token:
        preference_type = "deadline"
    elif "participation" in token:
        preference_type = "participation"
    elif "rebalance" in token and "tolerance" in token:
        preference_type = "rebalance_tolerance"
    if preference_type is not None:
        return (
            "strategy_execution_preference",
            "strategy_execution_preference",
            "retain",
            "PRESERVED",
            preference_type,
        )
    if token in {
        "orderspec.schemaversion",
        "orderspec.orderspecid",
        "orderspec.templateid",
        "orderspec.enabled",
        "orderspec.mode",
        "orderspec.type",
    }:
        return "migration_metadata", "spec_metadata", "metadata", "PRESERVED", None
    return "unresolved", "unknown_order_field", "move", "UNSUPPORTED", None


def _compile_order_spec(
    order_spec: Mapping[str, Any],
    assignments: list[SpecOwnershipAssignmentV1],
    issues: list[SpecMigrationIssueV1],
) -> list[StrategyExecutionPreferenceItemV3]:
    preferences: list[StrategyExecutionPreferenceItemV3] = []
    if not order_spec:
        return preferences
    for path, value in _walk_leaves(order_spec, "orderSpec"):
        owner, family, disposition, behavior, preference_type = _order_leaf_owner(path)
        assignments.append(
            _assignment(
                source_spec="orderSpec",
                source_path=path,
                field_family=family,
                value=value,
                disposition=disposition,
                owner=owner,
                behavior=behavior,
                reason="U4 OrderSpec field-family registry",
            )
        )
        if owner == "unresolved":
            issues.append(
                SpecMigrationIssueV1(
                    severity="blocking",
                    code="UNCLASSIFIED_ORDER_FIELD",
                    sourcePath=path,
                    message="OrderSpec field has no single authoritative U4 owner.",
                )
            )
        elif preference_type is not None:
            preferences.append(
                StrategyExecutionPreferenceItemV3(
                    preferenceType=preference_type,
                    sourcePath=path,
                    value=value,
                )
            )
    return sorted(preferences, key=lambda item: item.source_path)


def _simulation_leaf_owner(
    path: str,
) -> tuple[SpecOwner, str, SpecDisposition, SpecBehavior, str | None]:
    token = path.lower().replace("_", "")
    leaf = token.rsplit(".", 1)[-1]
    if any(
        item in token
        for item in (
            "fillmodel",
            "costmodel",
            "commission",
            "slippage",
            "latency",
            "spread",
            "impact",
            "initialcash",
            "feeprofile",
            "executionmodel",
            "datasource",
        )
    ):
        return (
            "simulation_environment_profile",
            "simulation_model",
            "move",
            "REQUIRES_EXPLICIT_POLICY",
            None,
        )
    if any(
        item in token
        for item in (
            ".runtime.",
            "enforcementmode",
            "orderflow",
            "fillprobability",
            "lossprobability",
            "degrade",
            "block",
        )
    ):
        return (
            "execution_quality_policy",
            "runtime_orderflow_gate",
            "move",
            "REQUIRES_EXPLICIT_POLICY",
            None,
        )
    requirement_type: str | None = None
    if "profileid" in token or (".profiles[" in token and leaf == "name"):
        requirement_type = "profile"
    elif "window" in token or "duration" in token:
        requirement_type = "window"
    elif "coststress" in token:
        requirement_type = "cost_stress"
    elif "montecarlo" in token:
        requirement_type = "monte_carlo"
    elif "promotion" in token or "threshold" in token:
        requirement_type = "promotion_threshold"
    elif "targetsignals" in token:
        requirement_type = "promotion_threshold"
    elif leaf in {"useeespec", "useorderspec", "useriskspec"}:
        requirement_type = "validation_mode"
    elif leaf in {"mode", "simulationtype", "target", "targets"}:
        requirement_type = "validation_mode"
    if requirement_type is not None:
        return (
            "strategy_validation_requirements",
            "strategy_validation_requirement",
            "retain",
            "PRESERVED",
            requirement_type,
        )
    if token in {
        "simulationspec.schemaversion",
        "simulationspec.simulationspecid",
        "simulationspec.enabled",
    }:
        return "migration_metadata", "spec_metadata", "metadata", "PRESERVED", None
    return "unresolved", "unknown_simulation_field", "move", "UNSUPPORTED", None


def _compile_simulation_spec(
    simulation_spec: Mapping[str, Any],
    assignments: list[SpecOwnershipAssignmentV1],
    issues: list[SpecMigrationIssueV1],
) -> list[StrategyValidationRequirementV3]:
    requirements: list[StrategyValidationRequirementV3] = []
    if not simulation_spec:
        return requirements
    for path, value in _walk_leaves(simulation_spec, "simulationSpec"):
        owner, family, disposition, behavior, requirement_type = _simulation_leaf_owner(path)
        assignments.append(
            _assignment(
                source_spec="simulationSpec",
                source_path=path,
                field_family=family,
                value=value,
                disposition=disposition,
                owner=owner,
                behavior=behavior,
                reason="U4 SimulationSpec field-family registry",
            )
        )
        if owner == "unresolved":
            issues.append(
                SpecMigrationIssueV1(
                    severity="blocking",
                    code="UNCLASSIFIED_SIMULATION_FIELD",
                    sourcePath=path,
                    message="SimulationSpec field has no single authoritative U4 owner.",
                )
            )
        elif requirement_type is not None:
            requirements.append(
                StrategyValidationRequirementV3(
                    requirementType=requirement_type,
                    sourcePath=path,
                    value=value,
                )
            )
    return sorted(requirements, key=lambda item: item.source_path)


def _compile_v3_assignments(
    projection: StrategySpecV3ProjectionV1,
) -> list[SpecOwnershipAssignmentV1]:
    sources: tuple[tuple[SpecSource, UnifiedRuntimeModel, SpecOwner, str], ...] = (
        ("riskSpec", projection.risk_overlay, "strategy_risk_overlay", "strategy_risk"),
        (
            "eeSpec",
            projection.exit_lifecycle,
            "strategy_exit_lifecycle",
            "strategy_exit",
        ),
        (
            "orderSpec",
            projection.execution_preference,
            "strategy_execution_preference",
            "strategy_execution_preference",
        ),
        (
            "simulationSpec",
            projection.validation_requirements,
            "strategy_validation_requirements",
            "strategy_validation_requirements",
        ),
    )
    assignments: list[SpecOwnershipAssignmentV1] = []
    for source_spec, model, owner, family in sources:
        payload = model.model_dump(by_alias=True, mode="json")
        for path, value in _walk_leaves(payload, source_spec):
            is_schema_version = path == f"{source_spec}.schemaVersion"
            assignments.append(
                _assignment(
                    source_spec=source_spec,
                    source_path=path,
                    field_family="spec_metadata" if is_schema_version else family,
                    value=value,
                    disposition="metadata" if is_schema_version else "retain",
                    owner="migration_metadata" if is_schema_version else owner,
                    reason="native strategy v3 ownership contract",
                )
            )
    return sorted(assignments, key=lambda item: (item.source_spec, item.source_path))


def compile_spec_ownership_migration_preview(
    value: WorkflowSpecLayeringInputV1 | Mapping[str, Any],
) -> SpecOwnershipMigrationPreviewV1:
    source = (
        value
        if isinstance(value, WorkflowSpecLayeringInputV1)
        else WorkflowSpecLayeringInputV1.model_validate(value)
    )
    if source.layering_mode == "strategy_v3":
        projection = validate_strategy_v3_specs(
            risk_spec=source.risk_spec,
            ee_spec=source.ee_spec,
            order_spec=source.order_spec,
            simulation_spec=source.simulation_spec,
            strict_risk_contract=False,
        )
        assignments = _compile_v3_assignments(projection)
        preview = SpecOwnershipMigrationPreviewV1(
            schemaVersion="spec-ownership-migration-preview.v1",
            previewId=f"spec-ownership-preview:{source.workflow_id}:{source.workflow_version}",
            workflowId=source.workflow_id,
            workflowVersion=source.workflow_version,
            sourceLayeringMode="strategy_v3",
            authorityMode="new_authoritative_legacy_shadow",
            status="READY",
            assignments=assignments,
            requiredPolicyTypes=sorted(
                {
                    item.target_policy_type
                    for item in assignments
                    if item.target_policy_type is not None
                }
            ),
            strategyProjection=projection,
            issues=[],
        )
        return preview.with_computed_hash()

    assignments: list[SpecOwnershipAssignmentV1] = []
    issues: list[SpecMigrationIssueV1] = []
    selections = {item.source_path: item for item in source.risk_migration_selections}
    risk_rules = _compile_risk_spec(source.risk_spec, selections, assignments, issues)
    exit_rules = _compile_ee_spec(source.ee_spec, assignments, issues)
    preferences = _compile_order_spec(source.order_spec, assignments, issues)
    requirements = _compile_simulation_spec(source.simulation_spec, assignments, issues)
    assignments.sort(key=lambda item: (item.source_spec, item.source_path))
    issues.sort(key=lambda item: (item.severity, item.source_path, item.code))
    projection = StrategySpecV3ProjectionV1(
        riskOverlay=StrategyRiskOverlayV3(
            schemaVersion="strategy-risk-overlay.v3", rules=risk_rules
        ),
        exitLifecycle=StrategyExitLifecycleV3(
            schemaVersion="strategy-exit-lifecycle.v3", rules=exit_rules
        ),
        executionPreference=StrategyExecutionPreferenceV3(
            schemaVersion="strategy-execution-preference.v3", preferences=preferences
        ),
        validationRequirements=StrategyValidationRequirementsV3(
            schemaVersion="strategy-validation-requirements.v3", requirements=requirements
        ),
    )
    required_policy_types = sorted(
        {
            item.target_policy_type
            for item in assignments
            if item.target_policy_type is not None
        }
    )
    preview = SpecOwnershipMigrationPreviewV1(
        schemaVersion="spec-ownership-migration-preview.v1",
        previewId=f"spec-ownership-preview:{source.workflow_id}:{source.workflow_version}",
        workflowId=source.workflow_id,
        workflowVersion=source.workflow_version,
        sourceLayeringMode="legacy_v2",
        authorityMode="legacy_authoritative_compiler_shadow",
        status="BLOCKED" if any(item.severity == "blocking" for item in issues) else "READY",
        assignments=assignments,
        requiredPolicyTypes=required_policy_types,
        strategyProjection=projection,
        issues=issues,
    )
    return preview.with_computed_hash()


def validate_strategy_v3_specs(
    *,
    risk_spec: Mapping[str, Any],
    ee_spec: Mapping[str, Any],
    order_spec: Mapping[str, Any],
    simulation_spec: Mapping[str, Any],
    strict_risk_contract: bool = True,
) -> StrategySpecV3ProjectionV1:
    return StrategySpecV3ProjectionV1(
        riskOverlay=StrategyRiskOverlayV3.model_validate(
            risk_spec,
            context={"strict_risk_contract": strict_risk_contract},
        ),
        exitLifecycle=StrategyExitLifecycleV3.model_validate(ee_spec),
        executionPreference=StrategyExecutionPreferenceV3.model_validate(order_spec),
        validationRequirements=StrategyValidationRequirementsV3.model_validate(simulation_spec),
    )


def compare_spec_layering_previews(
    *,
    artifact_id: str,
    legacy_preview: SpecOwnershipMigrationPreviewV1,
    strategy_v3_preview: SpecOwnershipMigrationPreviewV1,
    effective_policy_types: Sequence[str],
) -> SpecLayeringParityArtifactV1:
    if not legacy_preview.verify_preview_hash() or not strategy_v3_preview.verify_preview_hash():
        raise UnifiedRuntimeContractError("spec parity requires hash-valid previews")
    if legacy_preview.source_layering_mode != "legacy_v2":
        raise UnifiedRuntimeContractError("legacy parity input must use legacy_v2")
    if strategy_v3_preview.source_layering_mode != "strategy_v3":
        raise UnifiedRuntimeContractError("new parity input must use strategy_v3")
    if legacy_preview.workflow_id != strategy_v3_preview.workflow_id:
        raise UnifiedRuntimeContractError("spec parity previews must reference one workflowId")

    policy_types = sorted(
        {_require_identifier(item, "effectivePolicyTypes") for item in effective_policy_types}
    )
    differences: list[str] = []
    if legacy_preview.status != "READY":
        differences.append("legacy migration preview is BLOCKED")
    if strategy_v3_preview.status != "READY":
        differences.append("strategy v3 preview is BLOCKED")
    legacy_projection_hash = compute_runtime_contract_hash(legacy_preview.strategy_projection)
    new_projection_hash = compute_runtime_contract_hash(strategy_v3_preview.strategy_projection)
    if legacy_projection_hash != new_projection_hash:
        differences.append("strategy projection hash differs")
    missing_policies = sorted(
        (set(legacy_preview.required_policy_types) | set(strategy_v3_preview.required_policy_types))
        - set(policy_types)
    )
    if missing_policies:
        differences.append(
            f"effective policy bindings missing: {', '.join(missing_policies)}"
        )

    artifact = SpecLayeringParityArtifactV1(
        schemaVersion="spec-layering-parity-artifact.v1",
        artifactId=artifact_id,
        workflowId=legacy_preview.workflow_id,
        legacyPreviewHash=legacy_preview.preview_hash,
        strategyV3PreviewHash=strategy_v3_preview.preview_hash,
        strategyProjectionHash=legacy_projection_hash,
        effectivePolicyTypes=policy_types,
        status="BLOCKED" if differences else "PARITY",
        differences=differences,
    )
    return artifact.with_computed_hash()


__all__ = [
    "LegacyRiskMigrationSelectionV1",
    "OWNER_POLICY_TYPES",
    "SpecMigrationIssueV1",
    "SpecLayeringParityArtifactV1",
    "SpecOwnershipAssignmentV1",
    "SpecOwnershipMigrationPreviewV1",
    "StrategyExecutionPreferenceV3",
    "StrategyExitLifecycleV3",
    "StrategyRiskOverlayV3",
    "StrategySpecV3ProjectionV1",
    "StrategyValidationRequirementsV3",
    "WorkflowSpecLayeringInputV1",
    "WorkflowSpecLayeringMode",
    "canonicalize_legacy_spec_value",
    "compile_spec_ownership_migration_preview",
    "compare_spec_layering_previews",
    "validate_strategy_v3_specs",
]
