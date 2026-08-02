"""U1B shadow-only event, intent, position, and allocation contracts."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal, Mapping

from pydantic import Field, field_validator, model_validator

from .runtime_objects import TradeSignal
from .unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_sha256,
    _require_text,
    canonical_decimal_string,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
    parse_utc_datetime,
)


def _normalize_optional_decimal(value: Any) -> str | None:
    return None if value is None else canonical_decimal_string(value)


def _require_positive(value: str | None, field_name: str) -> str | None:
    if value is not None and Decimal(value) <= 0:
        raise UnifiedRuntimeContractError(f"{field_name} must be greater than zero")
    return value


class EventClockV1(UnifiedRuntimeModel):
    schema_version: Literal["event-clock.v1"] = Field(alias="schemaVersion")
    clock_mode: Literal["event_time", "wall_clock", "replay"] = Field(alias="clockMode")
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")
    observed_at: str | None = Field(default=None, alias="observedAt")
    sequence: int = Field(ge=0)

    @field_validator("event_time", "available_at", "observed_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str | None:
        return None if value is None else canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_causal_order(self) -> "EventClockV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        if self.observed_at is not None and parse_utc_datetime(
            self.observed_at
        ) < parse_utc_datetime(self.available_at):
            raise UnifiedRuntimeContractError("observedAt must not be earlier than availableAt")
        return self


class StrategyTargetV2(UnifiedRuntimeModel):
    instrument_id: str = Field(alias="instrumentId")
    target_quantity_decimal: str | None = Field(default=None, alias="targetQuantityDecimal")
    target_weight_decimal: str | None = Field(default=None, alias="targetWeightDecimal")
    delta_quantity_decimal: str | None = Field(default=None, alias="deltaQuantityDecimal")
    reason: str
    confidence_decimal: str | None = Field(default=None, alias="confidenceDecimal")

    @field_validator("instrument_id")
    @classmethod
    def _validate_instrument_id(cls, value: str) -> str:
        return _require_identifier(value, "instrumentId")

    @field_validator(
        "target_quantity_decimal",
        "target_weight_decimal",
        "delta_quantity_decimal",
        "confidence_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str | None:
        return _normalize_optional_decimal(value)

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, value: str) -> str:
        return _require_text(value, "reason")

    @model_validator(mode="after")
    def _validate_target_mode(self) -> "StrategyTargetV2":
        modes = (
            self.target_quantity_decimal,
            self.target_weight_decimal,
            self.delta_quantity_decimal,
        )
        if sum(value is not None for value in modes) != 1:
            raise UnifiedRuntimeContractError(
                "strategy target requires exactly one quantity/weight target mode"
            )
        if self.confidence_decimal is not None and not (
            Decimal("0") <= Decimal(self.confidence_decimal) <= Decimal("1")
        ):
            raise UnifiedRuntimeContractError("confidenceDecimal must be between zero and one")
        return self


class StrategyIntentGroupPolicyV2(UnifiedRuntimeModel):
    coordinated: bool = False
    max_leg_skew_ms: int | None = Field(default=None, alias="maxLegSkewMs", ge=0)
    failure_policy: Literal["reject_all", "complete", "unwind", "halt"] = Field(
        default="reject_all",
        alias="failurePolicy",
    )

    @model_validator(mode="after")
    def _validate_coordination(self) -> "StrategyIntentGroupPolicyV2":
        if not self.coordinated and self.max_leg_skew_ms is not None:
            raise UnifiedRuntimeContractError("maxLegSkewMs requires coordinated=true")
        return self


class StrategyIntentV2(UnifiedRuntimeModel):
    schema_version: Literal["strategy-intent.v2"] = Field(alias="schemaVersion")
    strategy_intent_id: str = Field(alias="strategyIntentId")
    workflow_id: str = Field(alias="workflowId")
    deployment_id: str = Field(alias="deploymentId")
    operation: Literal["ENTER", "EXIT", "REBALANCE", "REDUCE", "HOLD"]
    position_group_id: str = Field(alias="positionGroupId")
    targets: list[StrategyTargetV2]
    group_policy: StrategyIntentGroupPolicyV2 = Field(
        default_factory=StrategyIntentGroupPolicyV2,
        alias="groupPolicy",
    )
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")
    source_timeframe: str | None = Field(default=None, alias="sourceTimeframe")
    run_id: str | None = Field(default=None, alias="runId")
    decision_trace_id: str | None = Field(default=None, alias="decisionTraceId")

    @field_validator(
        "strategy_intent_id",
        "workflow_id",
        "deployment_id",
        "position_group_id",
        "run_id",
        "decision_trace_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @field_validator("source_timeframe")
    @classmethod
    def _preserve_source_timeframe(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _require_text(value, "sourceTimeframe")

    @model_validator(mode="after")
    def _validate_intent(self) -> "StrategyIntentV2":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        if self.operation == "HOLD" and self.targets:
            raise UnifiedRuntimeContractError("HOLD intents must not contain targets")
        if self.operation != "HOLD" and not self.targets:
            raise UnifiedRuntimeContractError(f"{self.operation} intents require at least one target")
        if self.group_policy.coordinated and len(self.targets) < 2:
            raise UnifiedRuntimeContractError("coordinated intents require at least two targets")
        target_ids = [target.instrument_id for target in self.targets]
        if len(set(target_ids)) != len(target_ids):
            raise UnifiedRuntimeContractError("strategy intent targets must have unique instrumentId values")
        return self


class OrderIntentV2(UnifiedRuntimeModel):
    schema_version: Literal["order-intent.v2"] = Field(alias="schemaVersion")
    intent_id: str = Field(alias="intentId")
    command_id: str = Field(alias="commandId")
    client_order_id: str = Field(alias="clientOrderId")
    strategy_intent_id: str = Field(alias="strategyIntentId")
    position_group_id: str = Field(alias="positionGroupId")
    leg_id: str | None = Field(default=None, alias="legId")
    instrument_id: str = Field(alias="instrumentId")
    execution_target_id: str = Field(alias="executionTargetId")
    side: Literal["BUY", "SELL"]
    quantity_decimal: str = Field(alias="quantityDecimal")
    order_type: Literal["MARKET", "LIMIT", "STOP", "STOP_LIMIT"] = Field(alias="orderType")
    limit_price_decimal: str | None = Field(default=None, alias="limitPriceDecimal")
    stop_price_decimal: str | None = Field(default=None, alias="stopPriceDecimal")
    time_in_force: Literal["DAY", "GTC", "IOC", "FOK"] = Field(alias="timeInForce")
    reduce_only: bool = Field(alias="reduceOnly")
    risk_decision_id: str = Field(alias="riskDecisionId")
    risk_reservation_id: str | None = Field(default=None, alias="riskReservationId")
    execution_policy_id: str = Field(alias="executionPolicyId")
    effective_runtime_plan_hash: str = Field(alias="effectiveRuntimePlanHash")
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator(
        "intent_id",
        "command_id",
        "client_order_id",
        "strategy_intent_id",
        "position_group_id",
        "leg_id",
        "instrument_id",
        "execution_target_id",
        "risk_decision_id",
        "risk_reservation_id",
        "execution_policy_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator("quantity_decimal", "limit_price_decimal", "stop_price_decimal", mode="before")
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str | None:
        return _normalize_optional_decimal(value)

    @field_validator("quantity_decimal", "limit_price_decimal", "stop_price_decimal")
    @classmethod
    def _validate_positive_decimals(cls, value: str | None, info: Any) -> str | None:
        return _require_positive(value, info.field_name)

    @field_validator("effective_runtime_plan_hash", mode="before")
    @classmethod
    def _validate_plan_hash(cls, value: Any) -> str:
        return _require_sha256(value, "effectiveRuntimePlanHash")

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_order_shape(self) -> "OrderIntentV2":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        if self.order_type in {"LIMIT", "STOP_LIMIT"} and self.limit_price_decimal is None:
            raise UnifiedRuntimeContractError(f"{self.order_type} orders require limitPriceDecimal")
        if self.order_type in {"STOP", "STOP_LIMIT"} and self.stop_price_decimal is None:
            raise UnifiedRuntimeContractError(f"{self.order_type} orders require stopPriceDecimal")
        return self


def project_runtime_exit_order_intent(
    entry_intent: OrderIntentV2,
    *,
    quantity: Any,
    trigger_type: str,
    trigger_id: str,
    event_time: Any,
    available_at: Any | None = None,
) -> OrderIntentV2:
    """Project an authoritative runtime exit trigger into a deterministic intent."""

    normalized_quantity = canonical_decimal_string(quantity)
    if Decimal(normalized_quantity) <= 0:
        raise UnifiedRuntimeContractError("runtime exit quantity must be greater than zero")
    if entry_intent.reduce_only:
        raise UnifiedRuntimeContractError(
            "runtime exit projection requires a non-reduce-only entry intent"
        )
    if Decimal(normalized_quantity) > Decimal(entry_intent.quantity_decimal):
        raise UnifiedRuntimeContractError(
            "runtime exit quantity must not exceed its entry intent quantity"
        )
    normalized_trigger_type = _require_identifier(trigger_type, "triggerType")
    normalized_trigger_id = _require_identifier(trigger_id, "triggerId")
    normalized_event_time = canonical_utc_timestamp(event_time)
    normalized_available_at = canonical_utc_timestamp(
        available_at if available_at is not None else event_time
    )
    identity_hash = compute_runtime_contract_hash(
        {
            "entryIntentId": entry_intent.intent_id,
            "positionGroupId": entry_intent.position_group_id,
            "instrumentId": entry_intent.instrument_id,
            "quantityDecimal": normalized_quantity,
            "triggerType": normalized_trigger_type,
            "triggerId": normalized_trigger_id,
            "eventTime": normalized_event_time,
            "availableAt": normalized_available_at,
        }
    )
    identity_suffix = identity_hash[:32]
    return OrderIntentV2(
        schemaVersion="order-intent.v2",
        intentId=f"order-intent:runtime-exit:{identity_suffix}",
        commandId=f"command:runtime-exit:{identity_suffix}",
        clientOrderId=f"client-order:runtime-exit:{identity_suffix}",
        strategyIntentId=f"strategy-intent:runtime-exit:{identity_suffix}",
        positionGroupId=entry_intent.position_group_id,
        legId=entry_intent.leg_id,
        instrumentId=entry_intent.instrument_id,
        executionTargetId=entry_intent.execution_target_id,
        side="SELL" if entry_intent.side == "BUY" else "BUY",
        quantityDecimal=normalized_quantity,
        orderType="MARKET",
        timeInForce=entry_intent.time_in_force,
        reduceOnly=True,
        riskDecisionId=f"risk-decision:runtime-exit:{identity_suffix}",
        executionPolicyId=entry_intent.execution_policy_id,
        effectiveRuntimePlanHash=entry_intent.effective_runtime_plan_hash,
        eventTime=normalized_event_time,
        availableAt=normalized_available_at,
    )


class PositionV2(UnifiedRuntimeModel):
    schema_version: Literal["position.v2"] = Field(alias="schemaVersion")
    position_id: str = Field(alias="positionId")
    instrument_id: str = Field(alias="instrumentId")
    execution_target_id: str = Field(alias="executionTargetId")
    quantity_decimal: str = Field(alias="quantityDecimal")
    average_price_decimal: str | None = Field(default=None, alias="averagePriceDecimal")
    mark_price_decimal: str | None = Field(default=None, alias="markPriceDecimal")
    realized_pnl_decimal: str = Field(alias="realizedPnlDecimal")
    unrealized_pnl_decimal: str = Field(alias="unrealizedPnlDecimal")
    settlement_currency: str = Field(alias="settlementCurrency")
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator("position_id", "instrument_id", "execution_target_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "quantity_decimal",
        "average_price_decimal",
        "mark_price_decimal",
        "realized_pnl_decimal",
        "unrealized_pnl_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str | None:
        return _normalize_optional_decimal(value)

    @field_validator("average_price_decimal", "mark_price_decimal")
    @classmethod
    def _validate_prices(cls, value: str | None, info: Any) -> str | None:
        return _require_positive(value, info.field_name)

    @field_validator("settlement_currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        return _require_text(value, "settlementCurrency")

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_clock(self) -> "PositionV2":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        return self


class RuntimeMarkObservationV1(UnifiedRuntimeModel):
    """Snapshot-bound mark used only for deterministic runtime parity."""

    schema_version: Literal["runtime-mark-observation.v1"] = Field(alias="schemaVersion")
    instrument_id: str = Field(alias="instrumentId")
    dataset_snapshot_id: str = Field(alias="datasetSnapshotId")
    mark_price_decimal: str = Field(alias="markPriceDecimal")
    price_multiplier_decimal: str = Field(default="1", alias="priceMultiplierDecimal")
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator("instrument_id", "dataset_snapshot_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("mark_price_decimal", "price_multiplier_decimal", mode="before")
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)

    @field_validator("mark_price_decimal", "price_multiplier_decimal")
    @classmethod
    def _validate_positive_decimals(cls, value: str, info: Any) -> str:
        if Decimal(value) <= 0:
            raise UnifiedRuntimeContractError(f"{info.field_name} must be greater than zero")
        return value

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_clock(self) -> "RuntimeMarkObservationV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        return self


class RuntimeFillCostObservationV1(UnifiedRuntimeModel):
    """Explicit benchmark evidence for one logical runtime fill."""

    schema_version: Literal["runtime-fill-cost-observation.v1"] = Field(
        alias="schemaVersion"
    )
    command_id: str = Field(alias="commandId")
    client_order_id: str = Field(alias="clientOrderId")
    instrument_id: str = Field(alias="instrumentId")
    cost_profile_id: str = Field(alias="costProfileId")
    fill_ordinal: int = Field(alias="fillOrdinal", ge=0)
    side: Literal["BUY", "SELL"]
    quantity_decimal: str = Field(alias="quantityDecimal")
    reference_price_decimal: str = Field(alias="referencePriceDecimal")
    fill_price_decimal: str = Field(alias="fillPriceDecimal")
    price_multiplier_decimal: str = Field(default="1", alias="priceMultiplierDecimal")
    benchmark_type: Literal["decision_price", "arrival_mid", "model_reference"] = Field(
        alias="benchmarkType"
    )
    market_impact_cost_decimal: str | None = Field(
        default=None,
        alias="marketImpactCostDecimal",
    )
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator(
        "command_id",
        "client_order_id",
        "instrument_id",
        "cost_profile_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "quantity_decimal",
        "reference_price_decimal",
        "fill_price_decimal",
        "price_multiplier_decimal",
        "market_impact_cost_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str | None:
        return None if value is None else canonical_decimal_string(value)

    @model_validator(mode="after")
    def _validate_observation(self) -> "RuntimeFillCostObservationV1":
        for field_name in (
            "quantity_decimal",
            "reference_price_decimal",
            "fill_price_decimal",
            "price_multiplier_decimal",
        ):
            if Decimal(getattr(self, field_name)) <= 0:
                raise UnifiedRuntimeContractError(
                    f"{field_name} must be greater than zero"
                )
        if (
            self.market_impact_cost_decimal is not None
            and Decimal(self.market_impact_cost_decimal) < 0
        ):
            raise UnifiedRuntimeContractError(
                "marketImpactCostDecimal must not be negative"
            )
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        return self

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)


class AllocationV1(UnifiedRuntimeModel):
    schema_version: Literal["allocation.v1"] = Field(alias="schemaVersion")
    allocation_id: str = Field(alias="allocationId")
    deployment_id: str = Field(alias="deploymentId")
    position_group_id: str = Field(alias="positionGroupId")
    instrument_id: str = Field(alias="instrumentId")
    quantity_decimal: str = Field(alias="quantityDecimal")
    cost_basis_decimal: str = Field(alias="costBasisDecimal")
    realized_pnl_decimal: str = Field(alias="realizedPnlDecimal")
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator("allocation_id", "deployment_id", "position_group_id", "instrument_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("quantity_decimal", "cost_basis_decimal", "realized_pnl_decimal", mode="before")
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)

    @field_validator("cost_basis_decimal")
    @classmethod
    def _validate_cost_basis(cls, value: str) -> str:
        if Decimal(value) < 0:
            raise UnifiedRuntimeContractError("costBasisDecimal must not be negative")
        return value

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_clock(self) -> "AllocationV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        return self


class PositionGroupV1(UnifiedRuntimeModel):
    schema_version: Literal["position-group.v1"] = Field(alias="schemaVersion")
    position_group_id: str = Field(alias="positionGroupId")
    deployment_id: str = Field(alias="deploymentId")
    group_type: Literal["single_asset", "basket"] = Field(alias="groupType")
    status: Literal[
        "FLAT",
        "ENTERING",
        "OPEN",
        "REBALANCING",
        "EXITING",
        "BROKEN_HEDGE",
        "COMPENSATING",
        "HALTED",
        "CLOSED",
    ]
    instrument_ids: list[str] = Field(alias="instrumentIds", min_length=1)
    allocation_ids: list[str] = Field(default_factory=list, alias="allocationIds")
    thesis: str | None = None
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator("position_group_id", "deployment_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("instrument_ids", "allocation_ids")
    @classmethod
    def _validate_identifier_lists(cls, value: list[str], info: Any) -> list[str]:
        normalized = [_require_identifier(item, info.field_name) for item in value]
        if len(normalized) != len(set(normalized)):
            raise UnifiedRuntimeContractError(f"{info.field_name} must contain unique identifiers")
        return normalized

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_group(self) -> "PositionGroupV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        if self.group_type == "single_asset" and len(self.instrument_ids) != 1:
            raise UnifiedRuntimeContractError("single_asset groups require exactly one instrumentId")
        if self.group_type == "basket" and len(self.instrument_ids) < 2:
            raise UnifiedRuntimeContractError("basket groups require at least two instrumentIds")
        return self


def project_legacy_trade_signal_to_strategy_intent_v2(
    signal: TradeSignal | Mapping[str, Any],
    *,
    instrument_id: str,
    deployment_id: str,
    workflow_id: str | None = None,
    default_quantity: str | int | Decimal = "1",
    available_at: str | None = None,
) -> StrategyIntentV2:
    """Create a deterministic V2 shadow view without changing legacy execution."""

    legacy = signal if isinstance(signal, TradeSignal) else TradeSignal.model_validate(signal)
    resolved_workflow_id = workflow_id or legacy.trace.workflow_id
    if not resolved_workflow_id:
        raise UnifiedRuntimeContractError("legacy projection requires workflowId")
    quantity = canonical_decimal_string(default_quantity)
    if Decimal(quantity) <= 0:
        raise UnifiedRuntimeContractError("default_quantity must be greater than zero")

    operation: Literal["ENTER", "EXIT", "HOLD"]
    targets: list[StrategyTargetV2]
    reason = str(legacy.reason or f"legacy {legacy.action} signal")
    confidence = canonical_decimal_string(Decimal(str(legacy.confidence)))
    if legacy.action in {"buy", "sell"}:
        operation = "ENTER"
        signed_quantity = quantity if legacy.action == "buy" else canonical_decimal_string(-Decimal(quantity))
        targets = [
            StrategyTargetV2(
                instrumentId=instrument_id,
                deltaQuantityDecimal=signed_quantity,
                reason=reason,
                confidenceDecimal=confidence,
            )
        ]
    elif legacy.action == "close":
        operation = "EXIT"
        targets = [
            StrategyTargetV2(
                instrumentId=instrument_id,
                targetQuantityDecimal="0",
                reason=reason,
                confidenceDecimal=confidence,
            )
        ]
    else:
        operation = "HOLD"
        targets = []

    return StrategyIntentV2(
        schemaVersion="strategy-intent.v2",
        strategyIntentId=f"strategy-intent:{legacy.signal_id}",
        workflowId=resolved_workflow_id,
        deploymentId=deployment_id,
        operation=operation,
        positionGroupId=f"position-group:{deployment_id}:{instrument_id}",
        targets=targets,
        eventTime=legacy.ts,
        availableAt=available_at or legacy.ts,
        sourceTimeframe=legacy.timeframe,
        runId=legacy.trace.run_id,
        decisionTraceId=legacy.trace.decision_trace_id,
    )
