"""Deterministic U1D single-asset Portfolio/OMS shadow reducer."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal, Sequence

from pydantic import Field, field_validator, model_validator

from .schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    canonical_decimal_string,
    canonical_utc_timestamp,
    compute_runtime_contract_hash,
    parse_utc_datetime,
)
from .schemas.unified_runtime_state import (
    AllocationV1,
    OrderIntentV2,
    PositionGroupV1,
    PositionV2,
    RuntimeMarkObservationV1,
)


class SingleAssetOmsOrderV1(UnifiedRuntimeModel):
    intent_id: str = Field(alias="intentId")
    command_id: str = Field(alias="commandId")
    client_order_id: str = Field(alias="clientOrderId")
    intent_hash: str = Field(alias="intentHash")
    side: Literal["BUY", "SELL"]
    quantity_decimal: str = Field(alias="quantityDecimal")
    filled_quantity_decimal: str = Field(alias="filledQuantityDecimal")
    average_fill_price_decimal: str | None = Field(default=None, alias="averageFillPriceDecimal")
    reduce_only: bool = Field(alias="reduceOnly")
    status: Literal[
        "SUBMITTED",
        "ACCEPTED",
        "PARTIALLY_FILLED",
        "FILLED",
        "REJECTED",
        "CANCELLED",
    ]

    @field_validator("intent_id", "command_id", "client_order_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("intent_hash")
    @classmethod
    def _validate_intent_hash(cls, value: str) -> str:
        token = str(value or "").strip().lower()
        if len(token) != 64 or any(char not in "0123456789abcdef" for char in token):
            raise UnifiedRuntimeContractError("intentHash must be a lowercase SHA-256 digest")
        return token

    @field_validator(
        "quantity_decimal",
        "filled_quantity_decimal",
        "average_fill_price_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str | None:
        return None if value is None else canonical_decimal_string(value)

    @model_validator(mode="after")
    def _validate_quantities(self) -> "SingleAssetOmsOrderV1":
        quantity = Decimal(self.quantity_decimal)
        filled = Decimal(self.filled_quantity_decimal)
        if quantity <= 0:
            raise UnifiedRuntimeContractError("quantityDecimal must be greater than zero")
        if filled < 0 or filled > quantity:
            raise UnifiedRuntimeContractError("filledQuantityDecimal must be within order quantity")
        if self.average_fill_price_decimal is not None and Decimal(self.average_fill_price_decimal) <= 0:
            raise UnifiedRuntimeContractError("averageFillPriceDecimal must be greater than zero")
        return self

    @property
    def remaining_quantity(self) -> Decimal:
        return Decimal(self.quantity_decimal) - Decimal(self.filled_quantity_decimal)


class SingleAssetOmsEventV1(UnifiedRuntimeModel):
    schema_version: Literal["single-asset-oms-event.v1"] = Field(alias="schemaVersion")
    event_id: str = Field(alias="eventId")
    event_type: Literal["ORDER_ACCEPTED", "ORDER_REJECTED", "ORDER_CANCELLED", "FILL"] = Field(
        alias="eventType"
    )
    command_id: str = Field(alias="commandId")
    client_order_id: str = Field(alias="clientOrderId")
    instrument_id: str = Field(alias="instrumentId")
    execution_target_id: str = Field(alias="executionTargetId")
    fill_id: str | None = Field(default=None, alias="fillId")
    fill_quantity_decimal: str | None = Field(default=None, alias="fillQuantityDecimal")
    fill_price_decimal: str | None = Field(default=None, alias="fillPriceDecimal")
    fee_decimal: str = Field(default="0", alias="feeDecimal")
    price_multiplier_decimal: str = Field(default="1", alias="priceMultiplierDecimal")
    reason: str | None = None
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator(
        "event_id",
        "command_id",
        "client_order_id",
        "instrument_id",
        "execution_target_id",
        "fill_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator(
        "fill_quantity_decimal",
        "fill_price_decimal",
        "fee_decimal",
        "price_multiplier_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str | None:
        return None if value is None else canonical_decimal_string(value)

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_event(self) -> "SingleAssetOmsEventV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        if Decimal(self.fee_decimal) < 0:
            raise UnifiedRuntimeContractError("feeDecimal must not be negative")
        if Decimal(self.price_multiplier_decimal) <= 0:
            raise UnifiedRuntimeContractError("priceMultiplierDecimal must be greater than zero")
        fill_fields = (self.fill_id, self.fill_quantity_decimal, self.fill_price_decimal)
        if self.event_type == "FILL":
            if any(value is None for value in fill_fields):
                raise UnifiedRuntimeContractError(
                    "FILL events require fillId, fillQuantityDecimal, and fillPriceDecimal"
                )
            if Decimal(self.fill_quantity_decimal or "0") <= 0:
                raise UnifiedRuntimeContractError("fillQuantityDecimal must be greater than zero")
            if Decimal(self.fill_price_decimal or "0") <= 0:
                raise UnifiedRuntimeContractError("fillPriceDecimal must be greater than zero")
        elif (
            any(value is not None for value in fill_fields)
            or Decimal(self.fee_decimal) != 0
            or Decimal(self.price_multiplier_decimal) != 1
        ):
            raise UnifiedRuntimeContractError("non-FILL events must not contain fill fields or fees")
        return self


class SingleAssetPortfolioStateV1(UnifiedRuntimeModel):
    schema_version: Literal["single-asset-portfolio-state.v1"] = Field(alias="schemaVersion")
    state_id: str = Field(alias="stateId")
    run_id: str = Field(alias="runId")
    deployment_id: str = Field(alias="deploymentId")
    position_group_id: str = Field(alias="positionGroupId")
    instrument_id: str = Field(alias="instrumentId")
    execution_target_id: str = Field(alias="executionTargetId")
    status: Literal["FLAT", "ENTERING", "OPEN", "REBALANCING", "EXITING", "HALTED"]
    quantity_decimal: str = Field(alias="quantityDecimal")
    average_price_decimal: str | None = Field(default=None, alias="averagePriceDecimal")
    realized_pnl_decimal: str = Field(alias="realizedPnlDecimal")
    fees_decimal: str = Field(alias="feesDecimal")
    orders: dict[str, SingleAssetOmsOrderV1] = Field(default_factory=dict)
    command_hashes: dict[str, str] = Field(default_factory=dict, alias="commandHashes")
    processed_event_hashes: dict[str, str] = Field(default_factory=dict, alias="processedEventHashes")
    processed_fill_hashes: dict[str, str] = Field(default_factory=dict, alias="processedFillHashes")
    state_version: int = Field(alias="stateVersion", ge=0)
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator(
        "state_id",
        "run_id",
        "deployment_id",
        "position_group_id",
        "instrument_id",
        "execution_target_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "quantity_decimal",
        "average_price_decimal",
        "realized_pnl_decimal",
        "fees_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str | None:
        return None if value is None else canonical_decimal_string(value)

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_state(self) -> "SingleAssetPortfolioStateV1":
        quantity = Decimal(self.quantity_decimal)
        if quantity == 0 and self.average_price_decimal is not None:
            raise UnifiedRuntimeContractError("flat state must not have averagePriceDecimal")
        if quantity != 0 and (
            self.average_price_decimal is None or Decimal(self.average_price_decimal) <= 0
        ):
            raise UnifiedRuntimeContractError("open position requires positive averagePriceDecimal")
        if Decimal(self.fees_decimal) < 0:
            raise UnifiedRuntimeContractError("feesDecimal must not be negative")
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        return self

    def compute_state_hash(self) -> str:
        return compute_runtime_contract_hash(self)


def create_single_asset_portfolio_state(
    *,
    state_id: str,
    run_id: str,
    deployment_id: str,
    position_group_id: str,
    instrument_id: str,
    execution_target_id: str,
    event_time: str,
    available_at: str | None = None,
) -> SingleAssetPortfolioStateV1:
    return SingleAssetPortfolioStateV1(
        schemaVersion="single-asset-portfolio-state.v1",
        stateId=state_id,
        runId=run_id,
        deploymentId=deployment_id,
        positionGroupId=position_group_id,
        instrumentId=instrument_id,
        executionTargetId=execution_target_id,
        status="FLAT",
        quantityDecimal="0",
        realizedPnlDecimal="0",
        feesDecimal="0",
        stateVersion=0,
        eventTime=event_time,
        availableAt=available_at or event_time,
    )


def _validated_state_update(
    state: SingleAssetPortfolioStateV1,
    **updates: Any,
) -> SingleAssetPortfolioStateV1:
    payload = state.model_dump(by_alias=True, mode="json")
    for field_name, value in updates.items():
        alias = state.__class__.model_fields[field_name].alias or field_name
        payload[alias] = value
    return SingleAssetPortfolioStateV1.model_validate(payload)


def register_order_intent_v2(
    state: SingleAssetPortfolioStateV1,
    intent: OrderIntentV2,
) -> SingleAssetPortfolioStateV1:
    if intent.position_group_id != state.position_group_id:
        raise UnifiedRuntimeContractError("OrderIntentV2 positionGroupId does not match state")
    if intent.instrument_id != state.instrument_id:
        raise UnifiedRuntimeContractError("OrderIntentV2 instrumentId does not match state")
    if intent.execution_target_id != state.execution_target_id:
        raise UnifiedRuntimeContractError("OrderIntentV2 executionTargetId does not match state")
    if parse_utc_datetime(intent.available_at) < parse_utc_datetime(state.available_at):
        raise UnifiedRuntimeContractError("order intent availableAt is earlier than current state")

    intent_hash = compute_runtime_contract_hash(intent)
    previous_hash = state.command_hashes.get(intent.command_id)
    if previous_hash is not None:
        if previous_hash != intent_hash:
            raise UnifiedRuntimeContractError("commandId was already used with different content")
        return state
    if intent.client_order_id in state.orders:
        raise UnifiedRuntimeContractError("clientOrderId was already registered")

    current_quantity = Decimal(state.quantity_decimal)
    if intent.reduce_only:
        expected_side = "SELL" if current_quantity > 0 else "BUY" if current_quantity < 0 else None
        if expected_side is None or intent.side != expected_side:
            raise UnifiedRuntimeContractError("reduce-only order must reduce an existing position")
        reserved_reduce_quantity = sum(
            order.remaining_quantity
            for order in state.orders.values()
            if order.reduce_only
            and order.status not in {"FILLED", "REJECTED", "CANCELLED"}
        )
        if reserved_reduce_quantity + Decimal(intent.quantity_decimal) > abs(current_quantity):
            raise UnifiedRuntimeContractError("reduce-only orders exceed the current position quantity")

    orders = dict(state.orders)
    orders[intent.client_order_id] = SingleAssetOmsOrderV1(
        intentId=intent.intent_id,
        commandId=intent.command_id,
        clientOrderId=intent.client_order_id,
        intentHash=intent_hash,
        side=intent.side,
        quantityDecimal=intent.quantity_decimal,
        filledQuantityDecimal="0",
        reduceOnly=intent.reduce_only,
        status="SUBMITTED",
    )
    command_hashes = dict(state.command_hashes)
    command_hashes[intent.command_id] = intent_hash
    next_status = "EXITING" if intent.reduce_only else (
        "ENTERING" if Decimal(state.quantity_decimal) == 0 else "REBALANCING"
    )
    return _validated_state_update(
        state,
        orders=orders,
        command_hashes=command_hashes,
        status=next_status,
        state_version=state.state_version + 1,
        event_time=intent.event_time,
        available_at=intent.available_at,
    )


def _apply_position_fill(
    *,
    old_quantity: Decimal,
    old_average: Decimal | None,
    side: Literal["BUY", "SELL"],
    fill_quantity: Decimal,
    fill_price: Decimal,
    realized_pnl: Decimal,
    price_multiplier: Decimal,
) -> tuple[Decimal, Decimal | None, Decimal]:
    signed_fill = fill_quantity if side == "BUY" else -fill_quantity
    new_quantity = old_quantity + signed_fill
    if old_quantity == 0 or old_quantity * signed_fill > 0:
        old_notional = abs(old_quantity) * (old_average or Decimal("0"))
        new_average = (old_notional + fill_quantity * fill_price) / abs(new_quantity)
        return new_quantity, new_average, realized_pnl

    closing_quantity = min(abs(old_quantity), fill_quantity)
    if old_average is None:
        raise UnifiedRuntimeContractError("cannot close a position without average price")
    price_pnl = (
        (fill_price - old_average) * closing_quantity
        if old_quantity > 0
        else (old_average - fill_price) * closing_quantity
    )
    next_realized = realized_pnl + price_pnl * price_multiplier
    if new_quantity == 0:
        return new_quantity, None, next_realized
    if old_quantity * new_quantity > 0:
        return new_quantity, old_average, next_realized
    return new_quantity, fill_price, next_realized


def apply_single_asset_oms_event(
    state: SingleAssetPortfolioStateV1,
    event: SingleAssetOmsEventV1,
) -> SingleAssetPortfolioStateV1:
    event_hash = compute_runtime_contract_hash(event)
    previous_hash = state.processed_event_hashes.get(event.event_id)
    if previous_hash is not None:
        if previous_hash != event_hash:
            raise UnifiedRuntimeContractError("eventId was already used with different content")
        return state
    if event.instrument_id != state.instrument_id or event.execution_target_id != state.execution_target_id:
        raise UnifiedRuntimeContractError("OMS event target does not match state")
    if parse_utc_datetime(event.available_at) < parse_utc_datetime(state.available_at):
        raise UnifiedRuntimeContractError("OMS event availableAt is earlier than current state")

    fill_hash: str | None = None
    if event.event_type == "FILL":
        fill_hash = compute_runtime_contract_hash(
            {
                "fillId": event.fill_id,
                "commandId": event.command_id,
                "clientOrderId": event.client_order_id,
                "instrumentId": event.instrument_id,
                "executionTargetId": event.execution_target_id,
                "fillQuantityDecimal": event.fill_quantity_decimal,
                "fillPriceDecimal": event.fill_price_decimal,
                "feeDecimal": event.fee_decimal,
                "priceMultiplierDecimal": event.price_multiplier_decimal,
                "eventTime": event.event_time,
                "availableAt": event.available_at,
            }
        )
        previous_fill_hash = state.processed_fill_hashes.get(event.fill_id or "")
        if previous_fill_hash is not None:
            if previous_fill_hash != fill_hash:
                raise UnifiedRuntimeContractError("fillId was already used with different content")
            return state

    order = state.orders.get(event.client_order_id)
    if order is None:
        raise UnifiedRuntimeContractError("OMS event references unknown clientOrderId")
    if order.command_id != event.command_id:
        raise UnifiedRuntimeContractError("OMS event commandId does not match registered order")

    orders = dict(state.orders)
    quantity = Decimal(state.quantity_decimal)
    average = Decimal(state.average_price_decimal) if state.average_price_decimal is not None else None
    realized = Decimal(state.realized_pnl_decimal)
    fees = Decimal(state.fees_decimal)
    next_status = state.status

    if event.event_type == "ORDER_ACCEPTED":
        if order.status not in {"SUBMITTED", "ACCEPTED"}:
            raise UnifiedRuntimeContractError(f"cannot accept order in status {order.status}")
        next_order = order.model_copy(update={"status": "ACCEPTED"})
    elif event.event_type == "ORDER_REJECTED":
        if Decimal(order.filled_quantity_decimal) != 0:
            raise UnifiedRuntimeContractError("partially filled orders cannot be rejected")
        if order.status not in {"SUBMITTED", "ACCEPTED"}:
            raise UnifiedRuntimeContractError(f"cannot reject order in status {order.status}")
        next_order = order.model_copy(update={"status": "REJECTED"})
        next_status = "OPEN" if quantity != 0 else "FLAT"
    elif event.event_type == "ORDER_CANCELLED":
        if order.status not in {"SUBMITTED", "ACCEPTED", "PARTIALLY_FILLED"}:
            raise UnifiedRuntimeContractError(f"cannot cancel order in status {order.status}")
        next_order = order.model_copy(update={"status": "CANCELLED"})
        next_status = "OPEN" if quantity != 0 else "FLAT"
    else:
        if order.status not in {"SUBMITTED", "ACCEPTED", "PARTIALLY_FILLED"}:
            raise UnifiedRuntimeContractError(f"cannot fill order in status {order.status}")
        fill_quantity = Decimal(event.fill_quantity_decimal or "0")
        fill_price = Decimal(event.fill_price_decimal or "0")
        if fill_quantity > order.remaining_quantity:
            raise UnifiedRuntimeContractError("fill quantity exceeds remaining order quantity")
        if order.reduce_only:
            expected_side = "SELL" if quantity > 0 else "BUY" if quantity < 0 else None
            if expected_side is None or order.side != expected_side or fill_quantity > abs(quantity):
                raise UnifiedRuntimeContractError("reduce-only fill would increase or reverse risk")
        old_filled = Decimal(order.filled_quantity_decimal)
        old_fill_average = (
            Decimal(order.average_fill_price_decimal)
            if order.average_fill_price_decimal is not None
            else Decimal("0")
        )
        next_filled = old_filled + fill_quantity
        next_fill_average = (
            old_fill_average * old_filled + fill_price * fill_quantity
        ) / next_filled
        quantity, average, realized = _apply_position_fill(
            old_quantity=quantity,
            old_average=average,
            side=order.side,
            fill_quantity=fill_quantity,
            fill_price=fill_price,
            realized_pnl=realized,
            price_multiplier=Decimal(event.price_multiplier_decimal),
        )
        fees += Decimal(event.fee_decimal)
        order_status = "FILLED" if next_filled == Decimal(order.quantity_decimal) else "PARTIALLY_FILLED"
        next_order = order.model_copy(
            update={
                "filled_quantity_decimal": canonical_decimal_string(next_filled),
                "average_fill_price_decimal": canonical_decimal_string(next_fill_average),
                "status": order_status,
            }
        )
        next_status = "OPEN" if quantity != 0 else "FLAT"

    orders[event.client_order_id] = next_order
    processed = dict(state.processed_event_hashes)
    processed[event.event_id] = event_hash
    processed_fills = dict(state.processed_fill_hashes)
    if fill_hash is not None and event.fill_id is not None:
        processed_fills[event.fill_id] = fill_hash
    return _validated_state_update(
        state,
        orders=orders,
        processed_event_hashes=processed,
        processed_fill_hashes=processed_fills,
        status=next_status,
        quantity_decimal=canonical_decimal_string(quantity),
        average_price_decimal=(
            canonical_decimal_string(average) if average is not None else None
        ),
        realized_pnl_decimal=canonical_decimal_string(realized),
        fees_decimal=canonical_decimal_string(fees),
        state_version=state.state_version + 1,
        event_time=event.event_time,
        available_at=event.available_at,
    )


def replay_single_asset_oms_lifecycle(
    state: SingleAssetPortfolioStateV1,
    *,
    intents: Sequence[OrderIntentV2],
    events: Sequence[SingleAssetOmsEventV1],
) -> SingleAssetPortfolioStateV1:
    """Replay intents and OMS events in one deterministic event-clock order."""

    operations: list[tuple[str, int, int, OrderIntentV2 | SingleAssetOmsEventV1]] = []
    operations.extend(
        (intent.available_at, 0, index, intent)
        for index, intent in enumerate(intents)
    )
    operations.extend(
        (event.available_at, 1, index, event)
        for index, event in enumerate(events)
    )
    next_state = state
    for _available_at, operation_type, _index, payload in sorted(
        operations,
        key=lambda item: (parse_utc_datetime(item[0]), item[1], item[2]),
    ):
        if operation_type == 0:
            if not isinstance(payload, OrderIntentV2):
                raise UnifiedRuntimeContractError("OMS replay intent operation is invalid")
            next_state = register_order_intent_v2(next_state, payload)
        else:
            if not isinstance(payload, SingleAssetOmsEventV1):
                raise UnifiedRuntimeContractError("OMS replay event operation is invalid")
            next_state = apply_single_asset_oms_event(next_state, payload)
    return next_state


def project_single_asset_portfolio_dtos(
    state: SingleAssetPortfolioStateV1,
    *,
    settlement_currency: str,
    mark_price_decimal: str | None = None,
    price_multiplier_decimal: str = "1",
) -> tuple[PositionV2, AllocationV1, PositionGroupV1]:
    quantity = Decimal(state.quantity_decimal)
    average = Decimal(state.average_price_decimal) if state.average_price_decimal is not None else None
    mark = Decimal(canonical_decimal_string(mark_price_decimal)) if mark_price_decimal is not None else None
    price_multiplier = Decimal(canonical_decimal_string(price_multiplier_decimal))
    if price_multiplier <= 0:
        raise UnifiedRuntimeContractError("priceMultiplierDecimal must be greater than zero")
    unrealized = Decimal("0")
    if quantity != 0 and average is not None and mark is not None:
        unrealized = (mark - average) * quantity * price_multiplier
    allocation_id = f"allocation:{state.deployment_id}:{state.instrument_id}"
    position = PositionV2(
        schemaVersion="position.v2",
        positionId=f"position:{state.execution_target_id}:{state.instrument_id}",
        instrumentId=state.instrument_id,
        executionTargetId=state.execution_target_id,
        quantityDecimal=state.quantity_decimal,
        averagePriceDecimal=state.average_price_decimal,
        markPriceDecimal=(canonical_decimal_string(mark) if mark is not None else None),
        realizedPnlDecimal=state.realized_pnl_decimal,
        unrealizedPnlDecimal=canonical_decimal_string(unrealized),
        settlementCurrency=settlement_currency,
        eventTime=state.event_time,
        availableAt=state.available_at,
    )
    allocation = AllocationV1(
        schemaVersion="allocation.v1",
        allocationId=allocation_id,
        deploymentId=state.deployment_id,
        positionGroupId=state.position_group_id,
        instrumentId=state.instrument_id,
        quantityDecimal=state.quantity_decimal,
        costBasisDecimal=canonical_decimal_string(abs(quantity) * (average or Decimal("0"))),
        realizedPnlDecimal=state.realized_pnl_decimal,
        eventTime=state.event_time,
        availableAt=state.available_at,
    )
    group = PositionGroupV1(
        schemaVersion="position-group.v1",
        positionGroupId=state.position_group_id,
        deploymentId=state.deployment_id,
        groupType="single_asset",
        status=state.status,
        instrumentIds=[state.instrument_id],
        allocationIds=[allocation_id],
        eventTime=state.event_time,
        availableAt=state.available_at,
    )
    return position, allocation, group


def project_single_asset_oms_parity_state(
    state: SingleAssetPortfolioStateV1,
) -> dict[str, Any]:
    """Project runner-neutral OMS behavior and logical command identity."""

    orders = [
        {
            "intentId": order.intent_id,
            "commandId": order.command_id,
            "clientOrderId": order.client_order_id,
            "side": order.side,
            "quantityDecimal": order.quantity_decimal,
            "filledQuantityDecimal": order.filled_quantity_decimal,
            "averageFillPriceDecimal": order.average_fill_price_decimal,
            "reduceOnly": order.reduce_only,
            "status": order.status,
        }
        for order in state.orders.values()
    ]
    orders.sort(key=lambda order: (order["commandId"], order["clientOrderId"]))
    return {
        "instrumentId": state.instrument_id,
        "status": state.status,
        "quantityDecimal": state.quantity_decimal,
        "averagePriceDecimal": state.average_price_decimal,
        "realizedPnlDecimal": state.realized_pnl_decimal,
        "feesDecimal": state.fees_decimal,
        "orders": orders,
        "processedCommandIds": sorted(state.command_hashes),
        # Broker/simulator event and execution IDs are deliberately not compared
        # across environments. Their counts still prove replay de-duplication;
        # conflicting reuse remains fail-closed inside the reducer.
        "processedEventCount": len(state.processed_event_hashes),
        "processedFillCount": len(state.processed_fill_hashes),
        "stateVersion": state.state_version,
    }


def project_single_asset_oms_pnl_parity(
    state_projection: dict[str, Any],
    *,
    mark_observation: RuntimeMarkObservationV1 | dict[str, Any] | None = None,
    allowed_dataset_snapshot_ids: Sequence[str] | None = None,
) -> dict[str, str]:
    """Project realized PnL and fee semantics shared by every runner."""

    instrument_id = str(state_projection.get("instrumentId") or "").strip()
    if not instrument_id:
        raise UnifiedRuntimeContractError(
            "OMS PnL parity projection requires instrumentId"
        )
    try:
        gross_realized = Decimal(str(state_projection["realizedPnlDecimal"]))
        fees = Decimal(str(state_projection["feesDecimal"]))
    except (KeyError, ValueError, TypeError) as exc:
        raise UnifiedRuntimeContractError(
            "OMS PnL parity projection requires realizedPnlDecimal and feesDecimal"
        ) from exc
    if not gross_realized.is_finite() or not fees.is_finite() or fees < 0:
        raise UnifiedRuntimeContractError(
            "OMS PnL parity projection requires finite realized PnL and non-negative fees"
        )
    projection = {
        "instrumentId": instrument_id,
        "grossRealizedPnlDecimal": canonical_decimal_string(gross_realized),
        "feesDecimal": canonical_decimal_string(fees),
        "netRealizedPnlDecimal": canonical_decimal_string(gross_realized - fees),
    }
    if mark_observation is None:
        return projection
    mark = RuntimeMarkObservationV1.model_validate(mark_observation)
    allowed_snapshots = {
        str(snapshot_id).strip()
        for snapshot_id in (allowed_dataset_snapshot_ids or ())
        if str(snapshot_id).strip()
    }
    if not allowed_snapshots:
        raise UnifiedRuntimeContractError(
            "mark-to-market parity requires manifest datasetSnapshotIds"
        )
    if mark.dataset_snapshot_id not in allowed_snapshots:
        raise UnifiedRuntimeContractError(
            "mark observation datasetSnapshotId is outside the RunManifest"
        )
    if mark.instrument_id != instrument_id:
        raise UnifiedRuntimeContractError(
            "mark observation instrumentId does not match OMS state"
        )
    try:
        quantity = Decimal(str(state_projection["quantityDecimal"]))
        raw_average = state_projection.get("averagePriceDecimal")
        average = Decimal(str(raw_average)) if raw_average is not None else None
    except (KeyError, ValueError, TypeError) as exc:
        raise UnifiedRuntimeContractError(
            "mark-to-market parity requires quantityDecimal and averagePriceDecimal"
        ) from exc
    if not quantity.is_finite() or (average is not None and not average.is_finite()):
        raise UnifiedRuntimeContractError(
            "mark-to-market parity requires finite position values"
        )
    if quantity != 0 and average is None:
        raise UnifiedRuntimeContractError(
            "open position mark-to-market requires averagePriceDecimal"
        )
    mark_price = Decimal(mark.mark_price_decimal)
    multiplier = Decimal(mark.price_multiplier_decimal)
    gross_unrealized = (
        (mark_price - average) * quantity * multiplier
        if quantity != 0 and average is not None
        else Decimal("0")
    )
    projection.update(
        {
            "datasetSnapshotId": mark.dataset_snapshot_id,
            "markPriceDecimal": mark.mark_price_decimal,
            "priceMultiplierDecimal": mark.price_multiplier_decimal,
            "markEventTime": mark.event_time,
            "grossUnrealizedPnlDecimal": canonical_decimal_string(gross_unrealized),
            "grossTotalPnlDecimal": canonical_decimal_string(
                gross_realized + gross_unrealized
            ),
            "netTotalPnlDecimal": canonical_decimal_string(
                gross_realized + gross_unrealized - fees
            ),
        }
    )
    return projection
