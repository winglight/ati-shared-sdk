"""U4 centralized runtime-policy contracts and fail-closed authority checks."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal, Mapping, Sequence

from pydantic import Field, field_validator, model_validator

from .portfolio_risk import PortfolioRiskRuleV1
from .schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    _require_text,
    canonical_decimal_string,
    canonical_runtime_payload,
    compute_runtime_contract_hash,
)

ExecutionEnvironment = Literal["simulation", "paper", "live"]
ExecutionAuthorityStatus = Literal["ALLOW", "BLOCK"]
ExecutionQualityEnforcementMode = Literal["shadow", "degrade", "block"]


def _sorted_identifiers(values: Sequence[str], field_name: str) -> list[str]:
    normalized = sorted({_require_identifier(item, field_name) for item in values})
    if len(normalized) != len(values):
        raise UnifiedRuntimeContractError(f"{field_name} must be unique")
    return normalized


def _optional_decimal(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, float):
        raise UnifiedRuntimeContractError(f"{field_name} must not use binary floats")
    try:
        return canonical_decimal_string(Decimal(str(value)))
    except Exception as exc:
        raise UnifiedRuntimeContractError(f"{field_name} must be decimal-compatible") from exc


class _HashedPolicy(UnifiedRuntimeModel):
    content_hash: str | None = Field(default=None, alias="contentHash")

    @field_validator("content_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str | None:
        return None if value is None else _require_sha256(value, "contentHash")

    @model_validator(mode="after")
    def _verify_hash(self) -> "_HashedPolicy":
        if self.content_hash is not None and self.content_hash != self.compute_content_hash():
            raise UnifiedRuntimeContractError("contentHash does not match canonical policy content")
        return self

    def compute_content_hash(self) -> str:
        return compute_runtime_contract_hash(self, exclude_root_fields={"contentHash"})

    def with_computed_hash(self) -> "_HashedPolicy":
        return self.model_copy(update={"content_hash": self.compute_content_hash()})

    def verify_content_hash(self) -> bool:
        return self.content_hash == self.compute_content_hash()


class BrokerCapabilityProfileV1(_HashedPolicy):
    schema_version: Literal["broker-capability-profile.v1"] = Field(alias="schemaVersion")
    profile_id: str = Field(alias="profileId")
    version: str
    execution_target_id: str = Field(alias="executionTargetId")
    supported_environments: list[ExecutionEnvironment] = Field(alias="supportedEnvironments")
    capability_ids: list[str] = Field(default_factory=list, alias="capabilityIds")
    supported_order_types: list[str] = Field(default_factory=list, alias="supportedOrderTypes")

    @field_validator("profile_id", "execution_target_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        return _require_text(value, "version")

    @field_validator("supported_environments")
    @classmethod
    def _normalize_environments(
        cls, value: list[ExecutionEnvironment]
    ) -> list[ExecutionEnvironment]:
        normalized = sorted(set(value))
        if len(normalized) != len(value):
            raise UnifiedRuntimeContractError("supportedEnvironments must be unique")
        return normalized

    @field_validator("capability_ids", "supported_order_types")
    @classmethod
    def _normalize_identifiers(cls, value: list[str], info: Any) -> list[str]:
        return _sorted_identifiers(value, info.field_name)


class AccountExecutionPolicyV1(_HashedPolicy):
    schema_version: Literal["account-execution-policy.v1"] = Field(alias="schemaVersion")
    policy_id: str = Field(alias="policyId")
    version: str
    execution_target_id: str = Field(alias="executionTargetId")
    allowed_environments: list[ExecutionEnvironment] = Field(alias="allowedEnvironments")
    allow_live: bool = Field(default=False, alias="allowLive")
    require_human_approval: bool = Field(default=True, alias="requireHumanApproval")
    required_capabilities: list[str] = Field(
        default_factory=list, alias="requiredCapabilities"
    )
    allowed_order_types: list[str] = Field(default_factory=list, alias="allowedOrderTypes")
    max_order_quantity_decimal: str | None = Field(
        default=None, alias="maxOrderQuantityDecimal"
    )
    max_price_deviation_bps_decimal: str | None = Field(
        default=None, alias="maxPriceDeviationBpsDecimal"
    )
    max_attempts: int = Field(default=1, alias="maxAttempts", ge=1, le=10)
    fallback_action: Literal["reject", "cancel", "hold"] = Field(
        default="reject", alias="fallbackAction"
    )

    @field_validator("policy_id", "execution_target_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        return _require_text(value, "version")

    @field_validator("allowed_environments")
    @classmethod
    def _normalize_environments(
        cls, value: list[ExecutionEnvironment]
    ) -> list[ExecutionEnvironment]:
        normalized = sorted(set(value))
        if len(normalized) != len(value):
            raise UnifiedRuntimeContractError("allowedEnvironments must be unique")
        return normalized

    @field_validator("required_capabilities", "allowed_order_types")
    @classmethod
    def _normalize_identifiers(cls, value: list[str], info: Any) -> list[str]:
        return _sorted_identifiers(value, info.field_name)

    @field_validator(
        "max_order_quantity_decimal",
        "max_price_deviation_bps_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any, info: Any) -> str | None:
        return _optional_decimal(value, info.field_name)

    @model_validator(mode="after")
    def _validate_live_authority(self) -> "AccountExecutionPolicyV1":
        if self.allow_live and "live" not in self.allowed_environments:
            raise UnifiedRuntimeContractError("allowLive requires live in allowedEnvironments")
        if self.allow_live and not self.require_human_approval:
            raise UnifiedRuntimeContractError("allowLive requires human approval")
        return self


class ExecutionAuthorityRequestV1(UnifiedRuntimeModel):
    schema_version: Literal["execution-authority-request.v1"] = Field(alias="schemaVersion")
    environment: ExecutionEnvironment
    execution_target_id: str = Field(alias="executionTargetId")
    order_type: str = Field(alias="orderType")
    quantity_decimal: str = Field(alias="quantityDecimal")
    requested_capabilities: list[str] = Field(
        default_factory=list, alias="requestedCapabilities"
    )
    human_approval_id: str | None = Field(default=None, alias="humanApprovalId")
    kill_switch_state: Literal["CLEAR", "TRIPPED"] = Field(
        default="CLEAR", alias="killSwitchState"
    )

    @field_validator("execution_target_id", "order_type")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("human_approval_id")
    @classmethod
    def _validate_approval(cls, value: str | None) -> str | None:
        return None if value is None else _require_identifier(value, "humanApprovalId")

    @field_validator("requested_capabilities")
    @classmethod
    def _normalize_capabilities(cls, value: list[str]) -> list[str]:
        return _sorted_identifiers(value, "requestedCapabilities")

    @field_validator("quantity_decimal", mode="before")
    @classmethod
    def _normalize_quantity(cls, value: Any) -> str:
        normalized = _optional_decimal(value, "quantityDecimal")
        assert normalized is not None
        if Decimal(normalized) <= 0:
            raise UnifiedRuntimeContractError("quantityDecimal must be positive")
        return normalized


class ExecutionAuthorityDecisionV1(UnifiedRuntimeModel):
    schema_version: Literal["execution-authority-decision.v1"] = Field(alias="schemaVersion")
    status: ExecutionAuthorityStatus
    reason_codes: list[str] = Field(default_factory=list, alias="reasonCodes")
    account_execution_policy_hash: str = Field(alias="accountExecutionPolicyHash")
    broker_capability_profile_hash: str = Field(alias="brokerCapabilityProfileHash")
    request_hash: str = Field(alias="requestHash")
    decision_hash: str | None = Field(default=None, alias="decisionHash")

    @field_validator("reason_codes")
    @classmethod
    def _normalize_reasons(cls, value: list[str]) -> list[str]:
        return _sorted_identifiers(value, "reasonCodes")

    @field_validator(
        "account_execution_policy_hash",
        "broker_capability_profile_hash",
        "request_hash",
        "decision_hash",
        mode="before",
    )
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @model_validator(mode="after")
    def _validate_decision(self) -> "ExecutionAuthorityDecisionV1":
        if (self.status == "BLOCK") != bool(self.reason_codes):
            raise UnifiedRuntimeContractError("authority status must reconcile with reasonCodes")
        if self.decision_hash is not None and self.decision_hash != self.compute_decision_hash():
            raise UnifiedRuntimeContractError("decisionHash does not match authority decision")
        return self

    def compute_decision_hash(self) -> str:
        return compute_runtime_contract_hash(self, exclude_root_fields={"decisionHash"})

    def with_computed_hash(self) -> "ExecutionAuthorityDecisionV1":
        return self.model_copy(update={"decision_hash": self.compute_decision_hash()})


def evaluate_execution_authority(
    request: ExecutionAuthorityRequestV1 | Mapping[str, Any],
    *,
    policy: AccountExecutionPolicyV1,
    capability_profile: BrokerCapabilityProfileV1,
) -> ExecutionAuthorityDecisionV1:
    source = (
        request
        if isinstance(request, ExecutionAuthorityRequestV1)
        else ExecutionAuthorityRequestV1.model_validate(request)
    )
    if not policy.verify_content_hash() or not capability_profile.verify_content_hash():
        raise UnifiedRuntimeContractError("execution authority requires hash-valid policies")

    reasons: set[str] = set()
    if source.kill_switch_state == "TRIPPED":
        reasons.add("KILL_SWITCH_TRIPPED")
    if source.execution_target_id != policy.execution_target_id:
        reasons.add("POLICY_TARGET_MISMATCH")
    if source.execution_target_id != capability_profile.execution_target_id:
        reasons.add("CAPABILITY_TARGET_MISMATCH")
    if source.environment not in policy.allowed_environments:
        reasons.add("ENVIRONMENT_NOT_ALLOWED")
    if source.environment not in capability_profile.supported_environments:
        reasons.add("ENVIRONMENT_CAPABILITY_MISSING")
    if source.environment == "live" and not policy.allow_live:
        reasons.add("LIVE_NOT_ALLOWED")
    if policy.require_human_approval and source.human_approval_id is None:
        reasons.add("HUMAN_APPROVAL_REQUIRED")
    required = set(policy.required_capabilities) | set(source.requested_capabilities)
    if not required.issubset(capability_profile.capability_ids):
        reasons.add("BROKER_CAPABILITY_MISSING")
    if policy.allowed_order_types and source.order_type not in policy.allowed_order_types:
        reasons.add("ORDER_TYPE_NOT_ALLOWED")
    if (
        capability_profile.supported_order_types
        and source.order_type not in capability_profile.supported_order_types
    ):
        reasons.add("ORDER_TYPE_CAPABILITY_MISSING")
    if (
        policy.max_order_quantity_decimal is not None
        and Decimal(source.quantity_decimal) > Decimal(policy.max_order_quantity_decimal)
    ):
        reasons.add("ORDER_QUANTITY_LIMIT_EXCEEDED")

    decision = ExecutionAuthorityDecisionV1(
        schemaVersion="execution-authority-decision.v1",
        status="BLOCK" if reasons else "ALLOW",
        reasonCodes=sorted(reasons),
        accountExecutionPolicyHash=policy.content_hash,
        brokerCapabilityProfileHash=capability_profile.content_hash,
        requestHash=compute_runtime_contract_hash(source),
    )
    return decision.with_computed_hash()


class ExecutionQualityPolicyV1(_HashedPolicy):
    schema_version: Literal["execution-quality-policy.v1"] = Field(alias="schemaVersion")
    policy_id: str = Field(alias="policyId")
    version: str
    enforcement_mode: ExecutionQualityEnforcementMode = Field(alias="enforcementMode")
    runtime_orderflow_gate_enabled: bool = Field(alias="runtimeOrderflowGateEnabled")
    min_fill_probability_decimal: str | None = Field(
        default=None, alias="minFillProbabilityDecimal"
    )
    max_loss_probability_decimal: str | None = Field(
        default=None, alias="maxLossProbabilityDecimal"
    )
    max_slippage_ticks_decimal: str | None = Field(
        default=None, alias="maxSlippageTicksDecimal"
    )
    max_stale_quote_age_seconds: int | None = Field(
        default=None, alias="maxStaleQuoteAgeSeconds", ge=0
    )

    @field_validator("policy_id")
    @classmethod
    def _validate_policy_id(cls, value: str) -> str:
        return _require_identifier(value, "policyId")

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        return _require_text(value, "version")

    @field_validator(
        "min_fill_probability_decimal",
        "max_loss_probability_decimal",
        "max_slippage_ticks_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any, info: Any) -> str | None:
        return _optional_decimal(value, info.field_name)

    @model_validator(mode="after")
    def _validate_probabilities(self) -> "ExecutionQualityPolicyV1":
        for field_name in (
            "min_fill_probability_decimal",
            "max_loss_probability_decimal",
        ):
            value = getattr(self, field_name)
            if value is not None and not Decimal("0") <= Decimal(value) <= Decimal("1"):
                raise UnifiedRuntimeContractError(f"{field_name} must be in [0, 1]")
        if self.enforcement_mode != "shadow" and not self.runtime_orderflow_gate_enabled:
            raise UnifiedRuntimeContractError(
                "non-shadow execution-quality enforcement requires runtime orderflow gate"
            )
        return self


class SimulationEnvironmentProfileV1(_HashedPolicy):
    schema_version: Literal["simulation-environment-profile.v1"] = Field(
        alias="schemaVersion"
    )
    profile_id: str = Field(alias="profileId")
    version: str
    fill_model_id: str = Field(alias="fillModelId")
    cost_model_id: str = Field(alias="costModelId")
    latency_model_id: str = Field(alias="latencyModelId")
    calibration_asset_ids: list[str] = Field(
        default_factory=list, alias="calibrationAssetIds"
    )

    @field_validator("profile_id", "fill_model_id", "cost_model_id", "latency_model_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        return _require_text(value, "version")

    @field_validator("calibration_asset_ids")
    @classmethod
    def _normalize_assets(cls, value: list[str]) -> list[str]:
        return _sorted_identifiers(value, "calibrationAssetIds")


class AssetRiskPolicyV1(_HashedPolicy):
    schema_version: Literal["asset-risk-policy.v1"] = Field(alias="schemaVersion")
    policy_id: str = Field(alias="policyId")
    version: str
    instrument_ids: list[str] = Field(alias="instrumentIds", min_length=1)
    rules: list[PortfolioRiskRuleV1]

    @field_validator("policy_id")
    @classmethod
    def _validate_policy_id(cls, value: str) -> str:
        return _require_identifier(value, "policyId")

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        return _require_text(value, "version")

    @field_validator("instrument_ids")
    @classmethod
    def _normalize_instruments(cls, value: list[str]) -> list[str]:
        return _sorted_identifiers(value, "instrumentIds")

    @model_validator(mode="after")
    def _validate_asset_rules(self) -> "AssetRiskPolicyV1":
        if any(item.subject_scope != "asset" for item in self.rules):
            raise UnifiedRuntimeContractError("AssetRiskPolicy rules must use subjectScope=asset")
        identities = [(item.rule_id, item.phase) for item in self.rules]
        if len(identities) != len(set(identities)):
            raise UnifiedRuntimeContractError("AssetRiskPolicy rules must be unique")
        return self


class AssetExitRuleV1(UnifiedRuntimeModel):
    rule_id: str = Field(alias="ruleId")
    semantic: str
    instrument_ids: list[str] = Field(alias="instrumentIds", min_length=1)
    trigger_params: dict[str, Any] = Field(default_factory=dict, alias="triggerParams")
    account_execution_policy_id: str = Field(alias="accountExecutionPolicyId")
    enabled: bool = True

    @field_validator("rule_id", "semantic", "account_execution_policy_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("instrument_ids")
    @classmethod
    def _normalize_instruments(cls, value: list[str]) -> list[str]:
        return _sorted_identifiers(value, "instrumentIds")

    @field_validator("trigger_params", mode="before")
    @classmethod
    def _normalize_params(cls, value: Any) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            raise UnifiedRuntimeContractError("triggerParams must be an object")
        normalized = canonical_runtime_payload(value)
        assert isinstance(normalized, dict)
        return normalized

    @model_validator(mode="after")
    def _validate_asset_semantic(self) -> "AssetExitRuleV1":
        if not self.semantic.startswith(
            ("session_close.", "roll.", "stale_data.", "emergency_exit.")
        ):
            raise UnifiedRuntimeContractError(
                "AssetExitPolicy rule must use session/roll/stale/emergency semantic"
            )
        return self


class AssetExitPolicyV1(_HashedPolicy):
    schema_version: Literal["asset-exit-policy.v1"] = Field(alias="schemaVersion")
    policy_id: str = Field(alias="policyId")
    version: str
    rules: list[AssetExitRuleV1]

    @field_validator("policy_id")
    @classmethod
    def _validate_policy_id(cls, value: str) -> str:
        return _require_identifier(value, "policyId")

    @field_validator("version")
    @classmethod
    def _validate_version(cls, value: str) -> str:
        return _require_text(value, "version")

    @model_validator(mode="after")
    def _validate_rules(self) -> "AssetExitPolicyV1":
        rule_ids = [item.rule_id for item in self.rules]
        if len(rule_ids) != len(set(rule_ids)):
            raise UnifiedRuntimeContractError("AssetExitPolicy rules must have unique ruleId")
        return self


__all__ = [
    "AccountExecutionPolicyV1",
    "AssetExitPolicyV1",
    "AssetExitRuleV1",
    "AssetRiskPolicyV1",
    "BrokerCapabilityProfileV1",
    "ExecutionAuthorityDecisionV1",
    "ExecutionAuthorityRequestV1",
    "ExecutionQualityPolicyV1",
    "SimulationEnvironmentProfileV1",
    "evaluate_execution_authority",
]
