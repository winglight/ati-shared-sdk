"""U5 workflow capability binding and deterministic fail-closed validation."""

from __future__ import annotations

from typing import Any, Literal, Mapping, Sequence

from pydantic import Field, field_validator, model_validator

from .risk_domains import get_risk_domain
from .schemas.multi_asset_market_data import (
    validate_market_data_subscription_contract,
)
from .schemas.unified_runtime import (
    InstrumentRefV1,
    MultiAssetDataPlanV2,
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    validate_u5_instrument_identity,
)

_U5_NON_EXECUTABLE_ASSET_CLASSES = frozenset(
    {"CRYPTO_SPOT", "CRYPTO_PERPETUAL", "OPTION"}
)


class WorkflowCapabilityBindingV1(UnifiedRuntimeModel):
    schema_version: Literal["workflow-capability-binding.v1"] = Field(alias="schemaVersion")
    instruments: list[InstrumentRefV1] = Field(min_length=1)
    data_plan: MultiAssetDataPlanV2 = Field(alias="dataPlan")
    risk_domain_by_instrument: dict[str, str] = Field(alias="riskDomainByInstrument")
    available_decision_capabilities: list[str] = Field(
        default_factory=list,
        alias="availableDecisionCapabilities",
    )
    available_execution_capabilities: list[str] = Field(
        default_factory=list,
        alias="availableExecutionCapabilities",
    )

    @field_validator(
        "available_decision_capabilities",
        "available_execution_capabilities",
    )
    @classmethod
    def _validate_capabilities(cls, value: list[str], info: Any) -> list[str]:
        normalized = sorted(_require_identifier(item, info.field_name) for item in value)
        if len(set(normalized)) != len(normalized):
            raise UnifiedRuntimeContractError(f"{info.field_name} must be unique")
        return normalized

    @field_validator("risk_domain_by_instrument")
    @classmethod
    def _validate_risk_domain_keys(cls, value: dict[str, str]) -> dict[str, str]:
        return {
            _require_identifier(instrument_id, "riskDomainByInstrument key"): _require_identifier(
                domain_id,
                "riskDomainByInstrument value",
            )
            for instrument_id, domain_id in value.items()
        }

    @model_validator(mode="after")
    def _validate_binding_shape(self) -> "WorkflowCapabilityBindingV1":
        instrument_ids = [item.instrument_id for item in self.instruments]
        if len(set(instrument_ids)) != len(instrument_ids):
            raise UnifiedRuntimeContractError("workflow capability instruments must be unique")
        observation = set(self.data_plan.universe.observation_universe)
        if set(instrument_ids) != observation:
            raise UnifiedRuntimeContractError(
                "workflow capability instruments must exactly match observationUniverse"
            )
        if set(self.risk_domain_by_instrument) != observation:
            raise UnifiedRuntimeContractError(
                "riskDomainByInstrument must exactly cover observationUniverse"
            )
        return self


class WorkflowCapabilityIssueV1(UnifiedRuntimeModel):
    schema_version: Literal["workflow-capability-issue.v1"] = Field(alias="schemaVersion")
    severity: Literal["error"] = "error"
    code: str
    path: str
    message: str
    node_id: str | None = Field(default=None, alias="nodeId")


def _issue(
    code: str,
    path: str,
    message: str,
    *,
    node_id: str | None = None,
) -> WorkflowCapabilityIssueV1:
    return WorkflowCapabilityIssueV1(
        schemaVersion="workflow-capability-issue.v1",
        code=code,
        path=path,
        message=message,
        nodeId=node_id,
    )


def validate_workflow_capability_binding(
    binding: WorkflowCapabilityBindingV1,
    *,
    node_requirements: Sequence[Mapping[str, Any]] = (),
) -> list[WorkflowCapabilityIssueV1]:
    """Return stable blocking issues; never infer a missing capability."""

    issues: list[WorkflowCapabilityIssueV1] = []
    instruments = {item.instrument_id: item for item in binding.instruments}
    data_capabilities: set[str] = set()
    data_capabilities_by_instrument: dict[str, set[str]] = {
        instrument_id: set() for instrument_id in instruments
    }
    data_types_by_instrument: dict[str, set[str]] = {
        instrument_id: set() for instrument_id in instruments
    }
    risk_domains: dict[str, Any] = {}
    asset_classes = {str(item.asset_class) for item in binding.instruments}
    for index, instrument in enumerate(binding.instruments):
        try:
            validate_u5_instrument_identity(instrument)
            domain = get_risk_domain(binding.risk_domain_by_instrument[instrument.instrument_id])
            risk_domains[instrument.instrument_id] = domain
            if instrument.asset_class not in domain.asset_classes:
                raise UnifiedRuntimeContractError(
                    f"risk domain {domain.domain_id} does not support {instrument.asset_class}"
                )
        except UnifiedRuntimeContractError as exc:
            issues.append(
                _issue(
                    "u5_instrument_or_risk_domain_invalid",
                    f"runtimeBindings.u5.instruments[{index}]",
                    str(exc),
                )
            )
    for index, subscription in enumerate(binding.data_plan.subscriptions):
        instrument = instruments[subscription.instrument_id]
        try:
            definition = validate_market_data_subscription_contract(
                instrument=instrument,
                subscription=subscription,
            )
            data_capabilities.add(definition.required_capability_id)
            data_capabilities_by_instrument[subscription.instrument_id].add(
                definition.required_capability_id
            )
            data_types_by_instrument[subscription.instrument_id].add(subscription.data_type)
        except UnifiedRuntimeContractError as exc:
            issues.append(
                _issue(
                    "u5_subscription_capability_invalid",
                    f"runtimeBindings.u5.dataPlan.subscriptions[{index}]",
                    str(exc),
                )
            )
    for instrument_id, domain in risk_domains.items():
        missing_risk_data = sorted(
            set(domain.required_data_freshness_seconds)
            - data_types_by_instrument[instrument_id]
        )
        if missing_risk_data:
            issues.append(
                _issue(
                    "u5_risk_domain_data_capability_missing",
                    f"runtimeBindings.u5.riskDomainByInstrument.{instrument_id}",
                    "Risk domain required data capabilities are missing: "
                    + ", ".join(missing_risk_data),
                )
            )
    execution_instruments = {
        item_id: instruments[item_id]
        for item_id in binding.data_plan.universe.execution_universe
    }
    blocked_execution_assets = sorted(
        item_id
        for item_id, instrument in execution_instruments.items()
        if str(instrument.asset_class) in _U5_NON_EXECUTABLE_ASSET_CLASSES
    )
    if blocked_execution_assets:
        issues.append(
            _issue(
                "u5_asset_execution_capability_unavailable",
                "runtimeBindings.u5.dataPlan.universe.executionUniverse",
                "U5 does not enable Crypto or Option execution: "
                + ", ".join(blocked_execution_assets),
            )
        )
    if binding.available_execution_capabilities:
        issues.append(
            _issue(
                "u5_real_execution_capability_forbidden",
                "runtimeBindings.u5.availableExecutionCapabilities",
                "U5 workflow bindings must not declare executable capabilities",
            )
        )
    decision_capabilities = set(binding.available_decision_capabilities)
    for index, requirement in enumerate(node_requirements):
        node_id = str(requirement.get("nodeId") or "").strip() or None
        node_instrument_id = str(requirement.get("instrumentId") or "").strip() or None
        required_assets = {
            str(item).strip()
            for item in requirement.get("requiredAssetClasses", ())
            if str(item).strip()
        }
        required_data = {
            str(item).strip()
            for item in requirement.get("requiredDataCapabilities", ())
            if str(item).strip()
        }
        decision_capability = str(requirement.get("decisionCapabilityId") or "").strip()
        execution_capability = str(requirement.get("executionCapabilityId") or "").strip()
        node_instrument = instruments.get(node_instrument_id) if node_instrument_id else None
        if node_instrument_id and node_instrument is None:
            issues.append(
                _issue(
                    "u5_node_instrument_unregistered",
                    f"nodes[{index}]",
                    f"Node instrumentId is not in the observation universe: {node_instrument_id}",
                    node_id=node_id,
                )
            )
        candidate_asset_classes = (
            {str(node_instrument.asset_class)}
            if node_instrument is not None
            else asset_classes
        )
        if required_assets and not required_assets.intersection(candidate_asset_classes):
            issues.append(
                _issue(
                    "u5_node_asset_capability_missing",
                    f"nodes[{index}]",
                    "Node required asset classes are not present in the observation universe",
                    node_id=node_id,
                )
            )
        candidate_data_capabilities = (
            data_capabilities_by_instrument[node_instrument_id]
            if node_instrument_id in data_capabilities_by_instrument
            else data_capabilities
        )
        missing_data = sorted(required_data - candidate_data_capabilities)
        if missing_data:
            issues.append(
                _issue(
                    "u5_node_data_capability_missing",
                    f"nodes[{index}]",
                    "Node required data capabilities are missing: " + ", ".join(missing_data),
                    node_id=node_id,
                )
            )
        if decision_capability and decision_capability not in decision_capabilities:
            issues.append(
                _issue(
                    "u5_node_decision_capability_unavailable",
                    f"nodes[{index}]",
                    f"Node decision capability is unavailable: {decision_capability}",
                    node_id=node_id,
                )
            )
        if execution_capability:
            issues.append(
                _issue(
                    "u5_node_execution_capability_unavailable",
                    f"nodes[{index}]",
                    f"U5 does not enable node execution capability: {execution_capability}",
                    node_id=node_id,
                )
            )
    return issues
