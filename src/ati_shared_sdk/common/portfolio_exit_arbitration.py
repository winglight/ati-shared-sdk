"""U3 shadow arbitration for Strategy EE, Asset EE and Portfolio Mitigation."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal, Mapping, Sequence

from pydantic import Field, field_validator, model_validator

from .portfolio_risk_evaluator import PortfolioRiskEvaluationV1
from .portfolio_state import PortfolioOperatingState, PortfolioStateSnapshotV1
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

PortfolioExitSourceScope = Literal["strategy_ee", "asset_ee", "portfolio_mitigation"]
PortfolioExitTriggerClass = Literal["risk", "state", "profit", "emergency"]


class PortfolioExitIntentV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-exit-intent.v1"] = Field(alias="schemaVersion")
    intent_id: str = Field(alias="intentId")
    source_scope: PortfolioExitSourceScope = Field(alias="sourceScope")
    trigger_class: PortfolioExitTriggerClass = Field(alias="triggerClass")
    account_id: str = Field(alias="accountId")
    deployment_id: str | None = Field(default=None, alias="deploymentId")
    position_group_id: str | None = Field(default=None, alias="positionGroupId")
    instrument_id: str | None = Field(default=None, alias="instrumentId")
    target_allocation_quantity_decimal: dict[str, str] = Field(
        default_factory=dict, alias="targetAllocationQuantityDecimal"
    )
    cancel_working_order_ids: list[str] = Field(
        default_factory=list, alias="cancelWorkingOrderIds"
    )
    reason_code: str = Field(alias="reasonCode")
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")
    intent_hash: str | None = Field(default=None, alias="intentHash")

    @field_validator(
        "intent_id",
        "account_id",
        "deployment_id",
        "position_group_id",
        "instrument_id",
        "reason_code",
    )
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        return None if value is None else _require_identifier(value, info.field_name)

    @field_validator("target_allocation_quantity_decimal", mode="before")
    @classmethod
    def _normalize_targets(cls, value: Mapping[str, Any]) -> dict[str, str]:
        return {
            _require_identifier(allocation_id, "target allocationId"): canonical_decimal_string(
                quantity
            )
            for allocation_id, quantity in sorted(value.items())
        }

    @field_validator("cancel_working_order_ids")
    @classmethod
    def _normalize_cancel_ids(cls, value: list[str]) -> list[str]:
        normalized = sorted(
            _require_identifier(item, "cancel working commandId") for item in value
        )
        if len(normalized) != len(set(normalized)):
            raise UnifiedRuntimeContractError("cancelWorkingOrderIds must be unique")
        return normalized

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @field_validator("intent_hash", mode="before")
    @classmethod
    def _validate_hash(cls, value: Any) -> str | None:
        return None if value is None else _require_sha256(value, "intentHash")

    @model_validator(mode="after")
    def _validate_intent(self) -> "PortfolioExitIntentV1":
        if not self.target_allocation_quantity_decimal and not self.cancel_working_order_ids:
            raise UnifiedRuntimeContractError("portfolio exit intent must reduce or cancel something")
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("exit intent availableAt must not precede eventTime")
        if self.source_scope == "strategy_ee" and self.deployment_id is None:
            raise UnifiedRuntimeContractError("Strategy EE intent requires deploymentId")
        if self.source_scope == "asset_ee" and self.instrument_id is None:
            raise UnifiedRuntimeContractError("Asset EE intent requires instrumentId")
        if self.intent_hash is not None and self.intent_hash != self.compute_intent_hash():
            raise UnifiedRuntimeContractError("intentHash does not match portfolio exit intent")
        return self

    def compute_intent_hash(self) -> str:
        return compute_runtime_contract_hash(self, exclude_root_fields={"intentHash"})

    def with_computed_hash(self) -> "PortfolioExitIntentV1":
        return self.model_copy(update={"intent_hash": self.compute_intent_hash()})


class PortfolioMitigationPlanV1(UnifiedRuntimeModel):
    schema_version: Literal["portfolio-mitigation-plan.v1"] = Field(alias="schemaVersion")
    plan_id: str = Field(alias="planId")
    snapshot_id: str = Field(alias="snapshotId")
    snapshot_hash: str = Field(alias="snapshotHash")
    source_intent_ids: list[str] = Field(alias="sourceIntentIds")
    source_intent_hashes: dict[str, str] = Field(alias="sourceIntentHashes")
    operating_state: PortfolioOperatingState = Field(alias="operatingState")
    target_allocation_quantity_decimal: dict[str, str] = Field(
        alias="targetAllocationQuantityDecimal"
    )
    target_physical_quantity_decimal: dict[str, str] = Field(
        alias="targetPhysicalQuantityDecimal"
    )
    allocation_target_sources: dict[str, list[str]] = Field(alias="allocationTargetSources")
    cancel_working_order_ids: list[str] = Field(alias="cancelWorkingOrderIds")
    as_of: str = Field(alias="asOf")
    shadow: Literal[True] = True
    execution_authorized: Literal[False] = Field(alias="executionAuthorized")
    plan_hash: str | None = Field(default=None, alias="planHash")

    @field_validator("plan_id", "snapshot_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("snapshot_hash", "plan_hash", mode="before")
    @classmethod
    def _validate_hashes(cls, value: Any, info: Any) -> str | None:
        return None if value is None else _require_sha256(value, info.field_name)

    @field_validator(
        "target_allocation_quantity_decimal",
        "target_physical_quantity_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_target_maps(cls, value: Mapping[str, Any]) -> dict[str, str]:
        return {
            _require_identifier(target_id, "mitigation targetId"): canonical_decimal_string(quantity)
            for target_id, quantity in sorted(value.items())
        }

    @field_validator("as_of", mode="before")
    @classmethod
    def _normalize_as_of(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_plan(self) -> "PortfolioMitigationPlanV1":
        if self.plan_hash is not None and self.plan_hash != self.compute_plan_hash():
            raise UnifiedRuntimeContractError("planHash does not match portfolio mitigation plan")
        return self

    def compute_plan_hash(self) -> str:
        return compute_runtime_contract_hash(self, exclude_root_fields={"planHash"})

    def with_computed_hash(self) -> "PortfolioMitigationPlanV1":
        return self.model_copy(update={"plan_hash": self.compute_plan_hash()})


def build_portfolio_exit_intent(**payload: Any) -> PortfolioExitIntentV1:
    return PortfolioExitIntentV1(
        schemaVersion="portfolio-exit-intent.v1", **payload
    ).with_computed_hash()


def derive_continuous_operating_state(
    current_state: PortfolioOperatingState,
    evaluation: PortfolioRiskEvaluationV1 | None,
) -> PortfolioOperatingState:
    if current_state == "HALTED":
        return "HALTED"
    if evaluation is None:
        return current_state
    if evaluation.phase != "continuous":
        raise UnifiedRuntimeContractError("operating-state transition requires continuous risk")
    if evaluation.overall_outcome == "HALT":
        return "HALTED"
    if evaluation.overall_outcome in {"BLOCK", "MITIGATE"}:
        return "REDUCING"
    # Recovery is an explicit separately-authorized operation; a passing
    # continuous cycle never auto-resumes REDUCING or HALTED.
    return current_state


def arbitrate_portfolio_exit_intents(
    *,
    plan_id: str,
    snapshot: PortfolioStateSnapshotV1,
    intents: Sequence[PortfolioExitIntentV1 | Mapping[str, Any]],
    as_of: Any,
    continuous_risk_evaluation: PortfolioRiskEvaluationV1 | None = None,
) -> PortfolioMitigationPlanV1:
    if not snapshot.verify_snapshot_hash() or snapshot.snapshot_hash is None:
        raise UnifiedRuntimeContractError("exit arbitration requires verified snapshotHash")
    if snapshot.reconciliation_status != "RECONCILED":
        raise UnifiedRuntimeContractError("exit arbitration rejects allocation-ledger DRIFT")
    parsed = [
        item
        if isinstance(item, PortfolioExitIntentV1)
        else PortfolioExitIntentV1.model_validate(item)
        for item in intents
    ]
    parsed.sort(key=lambda item: item.intent_id)
    intent_ids = [item.intent_id for item in parsed]
    if len(intent_ids) != len(set(intent_ids)):
        raise UnifiedRuntimeContractError("portfolio exit intentId values must be unique")
    normalized_as_of = canonical_utc_timestamp(as_of)
    as_of_dt = parse_utc_datetime(normalized_as_of)
    for intent in parsed:
        if intent.intent_hash is None or intent.compute_intent_hash() != intent.intent_hash:
            raise UnifiedRuntimeContractError("exit arbitration requires verified intentHash")
        if intent.account_id != snapshot.account_id:
            raise UnifiedRuntimeContractError("exit intent account does not match snapshot")
        if parse_utc_datetime(intent.available_at) > as_of_dt:
            raise UnifiedRuntimeContractError("exit intent was unavailable at arbitration asOf")

    if continuous_risk_evaluation is not None:
        if continuous_risk_evaluation.snapshot_hash != snapshot.snapshot_hash:
            raise UnifiedRuntimeContractError("continuous risk evaluation does not match snapshot")
        if (
            continuous_risk_evaluation.evaluation_hash is None
            or continuous_risk_evaluation.compute_evaluation_hash()
            != continuous_risk_evaluation.evaluation_hash
        ):
            raise UnifiedRuntimeContractError("continuous risk evaluation hash is invalid")
    operating_state = derive_continuous_operating_state(
        snapshot.operating_state, continuous_risk_evaluation
    )

    allocations = {item.allocation_id: item for item in snapshot.strategy_allocations}
    working_orders = {item.command_id: item for item in snapshot.working_orders}
    selected_targets: dict[str, Decimal] = {}
    target_sources: dict[str, list[str]] = {}
    cancel_ids: set[str] = set()
    for intent in parsed:
        for allocation_id, raw_target in intent.target_allocation_quantity_decimal.items():
            allocation = allocations.get(allocation_id)
            if allocation is None:
                raise UnifiedRuntimeContractError(
                    f"exit intent references unknown allocation {allocation_id}"
                )
            if intent.source_scope == "strategy_ee":
                if allocation.deployment_id != intent.deployment_id:
                    raise UnifiedRuntimeContractError(
                        "Strategy EE cannot target another deployment allocation"
                    )
                if (
                    intent.position_group_id is not None
                    and allocation.position_group_id != intent.position_group_id
                ):
                    raise UnifiedRuntimeContractError(
                        "Strategy EE allocation is outside its Position Group"
                    )
            if intent.source_scope == "asset_ee" and allocation.instrument_id != intent.instrument_id:
                raise UnifiedRuntimeContractError("Asset EE cannot target another instrument")
            current = Decimal(allocation.quantity_decimal)
            target = Decimal(raw_target)
            if (
                abs(target) > abs(current)
                or (current != 0 and target != 0 and current * target < 0)
                or (current == 0 and target != 0)
            ):
                raise UnifiedRuntimeContractError(
                    "exit target must reduce without increasing or reversing allocation"
                )
            target_sources.setdefault(allocation_id, []).append(intent.intent_id)
            prior = selected_targets.get(allocation_id, current)
            if abs(target) < abs(prior):
                selected_targets[allocation_id] = target

        for command_id in intent.cancel_working_order_ids:
            order = working_orders.get(command_id)
            if order is None:
                raise UnifiedRuntimeContractError(
                    f"exit intent references unknown working order {command_id}"
                )
            if intent.source_scope == "strategy_ee":
                if order.deployment_id != intent.deployment_id:
                    raise UnifiedRuntimeContractError(
                        "Strategy EE cannot cancel another deployment order"
                    )
                if (
                    intent.position_group_id is not None
                    and order.position_group_id != intent.position_group_id
                ):
                    raise UnifiedRuntimeContractError(
                        "Strategy EE working order is outside its Position Group"
                    )
            if intent.source_scope == "asset_ee" and order.instrument_id != intent.instrument_id:
                raise UnifiedRuntimeContractError("Asset EE cannot cancel another instrument order")
            cancel_ids.add(command_id)

    affected_instruments = {
        allocations[allocation_id].instrument_id for allocation_id in selected_targets
    }
    physical_targets: dict[str, Decimal] = {}
    for instrument_id in sorted(affected_instruments):
        physical_targets[instrument_id] = sum(
            (
                selected_targets.get(
                    allocation.allocation_id, Decimal(allocation.quantity_decimal)
                )
                for allocation in snapshot.strategy_allocations
                if allocation.instrument_id == instrument_id
            ),
            Decimal("0"),
        )
    result = PortfolioMitigationPlanV1(
        schemaVersion="portfolio-mitigation-plan.v1",
        planId=plan_id,
        snapshotId=snapshot.snapshot_id,
        snapshotHash=snapshot.snapshot_hash,
        sourceIntentIds=intent_ids,
        sourceIntentHashes={item.intent_id: item.intent_hash for item in parsed},
        operatingState=operating_state,
        targetAllocationQuantityDecimal=selected_targets,
        targetPhysicalQuantityDecimal=physical_targets,
        allocationTargetSources={
            key: sorted(set(value)) for key, value in sorted(target_sources.items())
        },
        cancelWorkingOrderIds=sorted(cancel_ids),
        asOf=normalized_as_of,
        shadow=True,
        executionAuthorized=False,
    )
    return result.with_computed_hash()


__all__ = [
    "PortfolioExitIntentV1",
    "PortfolioExitSourceScope",
    "PortfolioExitTriggerClass",
    "PortfolioMitigationPlanV1",
    "arbitrate_portfolio_exit_intents",
    "build_portfolio_exit_intent",
    "derive_continuous_operating_state",
]
