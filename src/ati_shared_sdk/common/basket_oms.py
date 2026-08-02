"""Deterministic basket OMS and Position Group state for U2C/U2D shadow paths."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal, Mapping, Sequence

from pydantic import Field, field_validator, model_validator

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
from .schemas.unified_runtime_state import OrderIntentV2, PositionGroupV1, StrategyIntentV2

BasketLegStatus = Literal[
    "PENDING",
    "ACKED",
    "PARTIAL",
    "FILLED",
    "REJECTED",
    "CANCELLED",
]
BasketGroupStatus = Literal[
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
BasketEventType = Literal[
    "ACCEPTED",
    "REJECTED",
    "CANCELLED",
    "FILL",
    "REBALANCE_STARTED",
    "EXIT_STARTED",
    "COMPENSATION_STARTED",
    "HALT",
]


class BasketLegStateV1(UnifiedRuntimeModel):
    leg_id: str = Field(alias="legId")
    instrument_id: str = Field(alias="instrumentId")
    entry_side: Literal["BUY", "SELL"] = Field(alias="entrySide")
    target_quantity_decimal: str = Field(alias="targetQuantityDecimal")
    net_quantity_decimal: str = Field(default="0", alias="netQuantityDecimal")
    average_price_decimal: str = Field(default="0", alias="averagePriceDecimal")
    realized_pnl_decimal: str = Field(default="0", alias="realizedPnlDecimal")
    fee_decimal: str = Field(default="0", alias="feeDecimal")
    status: BasketLegStatus = "PENDING"
    first_fill_available_at: str | None = Field(default=None, alias="firstFillAvailableAt")

    @field_validator("leg_id", "instrument_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "target_quantity_decimal",
        "net_quantity_decimal",
        "average_price_decimal",
        "realized_pnl_decimal",
        "fee_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return canonical_decimal_string(value)

    @field_validator("first_fill_available_at", mode="before")
    @classmethod
    def _normalize_optional_timestamp(cls, value: Any) -> str | None:
        return None if value is None else canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_leg(self) -> "BasketLegStateV1":
        if Decimal(self.target_quantity_decimal) <= 0:
            raise UnifiedRuntimeContractError("basket leg targetQuantityDecimal must be greater than zero")
        if Decimal(self.average_price_decimal) < 0 or Decimal(self.fee_decimal) < 0:
            raise UnifiedRuntimeContractError("basket leg price and fee values must not be negative")
        return self


class BasketOmsEventV1(UnifiedRuntimeModel):
    schema_version: Literal["basket-oms-event.v1"] = Field(alias="schemaVersion")
    event_id: str = Field(alias="eventId")
    event_type: BasketEventType = Field(alias="eventType")
    command_id: str | None = Field(default=None, alias="commandId")
    client_order_id: str | None = Field(default=None, alias="clientOrderId")
    quantity_decimal: str | None = Field(default=None, alias="quantityDecimal")
    price_decimal: str | None = Field(default=None, alias="priceDecimal")
    fee_decimal: str = Field(default="0", alias="feeDecimal")
    price_multiplier_decimal: str = Field(default="1", alias="priceMultiplierDecimal")
    reason: str | None = None
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator("event_id", "command_id", "client_order_id")
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator(
        "quantity_decimal",
        "price_decimal",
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
    def _validate_event(self) -> "BasketOmsEventV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        order_events = {"ACCEPTED", "REJECTED", "CANCELLED", "FILL"}
        if self.event_type in order_events and (not self.command_id or not self.client_order_id):
            raise UnifiedRuntimeContractError(f"{self.event_type} requires commandId and clientOrderId")
        if self.event_type == "FILL":
            if self.quantity_decimal is None or self.price_decimal is None:
                raise UnifiedRuntimeContractError("FILL requires quantityDecimal and priceDecimal")
            if Decimal(self.quantity_decimal) <= 0 or Decimal(self.price_decimal) <= 0:
                raise UnifiedRuntimeContractError("FILL quantity and price must be greater than zero")
            if Decimal(self.price_multiplier_decimal) <= 0:
                raise UnifiedRuntimeContractError("FILL price multiplier must be greater than zero")
        if Decimal(self.fee_decimal) < 0:
            raise UnifiedRuntimeContractError("feeDecimal must not be negative")
        return self


class BasketPortfolioStateV1(UnifiedRuntimeModel):
    schema_version: Literal["basket-portfolio-state.v1"] = Field(alias="schemaVersion")
    state_id: str = Field(alias="stateId")
    run_id: str = Field(alias="runId")
    deployment_id: str = Field(alias="deploymentId")
    strategy_intent: StrategyIntentV2 = Field(alias="strategyIntent")
    order_intents: list[OrderIntentV2] = Field(alias="orderIntents", min_length=2)
    status: BasketGroupStatus
    legs: list[BasketLegStateV1] = Field(min_length=2)
    recovery_action: Literal["complete", "unwind", "halt"] | None = Field(
        default=None,
        alias="recoveryAction",
    )
    processed_event_hashes: dict[str, str] = Field(
        default_factory=dict,
        alias="processedEventHashes",
    )
    state_version: int = Field(default=0, alias="stateVersion", ge=0)
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator("state_id", "run_id", "deployment_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("processed_event_hashes")
    @classmethod
    def _validate_event_hashes(cls, value: dict[str, str]) -> dict[str, str]:
        return {
            _require_identifier(event_id, "processedEventHashes key"): _require_sha256(
                content_hash, "processedEventHashes value"
            )
            for event_id, content_hash in value.items()
        }

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_state(self) -> "BasketPortfolioStateV1":
        if parse_utc_datetime(self.available_at) < parse_utc_datetime(self.event_time):
            raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")
        if not self.strategy_intent.group_policy.coordinated:
            raise UnifiedRuntimeContractError("basket state requires coordinated StrategyIntentV2")
        leg_ids = [leg.leg_id for leg in self.legs]
        instruments = [leg.instrument_id for leg in self.legs]
        if len(set(leg_ids)) != len(leg_ids) or len(set(instruments)) != len(instruments):
            raise UnifiedRuntimeContractError("basket legs require unique legId and instrumentId")
        intent_leg_ids = [intent.leg_id for intent in self.order_intents]
        if any(leg_id is None for leg_id in intent_leg_ids):
            raise UnifiedRuntimeContractError("basket OrderIntentV2 rows require legId")
        identities = [(intent.command_id, intent.client_order_id) for intent in self.order_intents]
        if len(set(identities)) != len(identities):
            raise UnifiedRuntimeContractError("basket OrderIntentV2 command/client identities must be unique")
        leg_by_id = {leg.leg_id: leg for leg in self.legs}
        for intent in self.order_intents:
            leg = leg_by_id.get(str(intent.leg_id))
            if leg is None or leg.instrument_id != intent.instrument_id:
                raise UnifiedRuntimeContractError(
                    "basket OrderIntentV2 legId/instrumentId must match a registered leg"
                )
        return self


def create_basket_portfolio_state(
    *,
    state_id: str,
    run_id: str,
    strategy_intent: StrategyIntentV2 | Mapping[str, Any],
    order_intents: Sequence[OrderIntentV2 | Mapping[str, Any]],
) -> BasketPortfolioStateV1:
    strategy = (
        strategy_intent
        if isinstance(strategy_intent, StrategyIntentV2)
        else StrategyIntentV2.model_validate(strategy_intent)
    )
    intents = [
        item if isinstance(item, OrderIntentV2) else OrderIntentV2.model_validate(item)
        for item in order_intents
    ]
    if strategy.operation != "ENTER" or not strategy.group_policy.coordinated:
        raise UnifiedRuntimeContractError("basket creation requires coordinated ENTER StrategyIntentV2")
    target_by_instrument = {target.instrument_id: target for target in strategy.targets}
    entry_intents = [intent for intent in intents if not intent.reduce_only]
    if len(entry_intents) != len(strategy.targets):
        raise UnifiedRuntimeContractError("basket creation requires one entry OrderIntentV2 per target")
    if {intent.instrument_id for intent in entry_intents} != set(target_by_instrument):
        raise UnifiedRuntimeContractError("basket entry orders must exactly cover StrategyIntentV2 targets")
    for intent in intents:
        if (
            intent.strategy_intent_id != strategy.strategy_intent_id
            or intent.position_group_id != strategy.position_group_id
        ):
            raise UnifiedRuntimeContractError("basket order identity does not match StrategyIntentV2")
    legs = [
        BasketLegStateV1(
            legId=intent.leg_id,
            instrumentId=intent.instrument_id,
            entrySide=intent.side,
            targetQuantityDecimal=intent.quantity_decimal,
        )
        for intent in sorted(entry_intents, key=lambda item: str(item.leg_id))
    ]
    return BasketPortfolioStateV1(
        schemaVersion="basket-portfolio-state.v1",
        stateId=state_id,
        runId=run_id,
        deploymentId=strategy.deployment_id,
        strategyIntent=strategy,
        orderIntents=intents,
        status="ENTERING",
        legs=legs,
        eventTime=strategy.event_time,
        availableAt=strategy.available_at,
    )


def _recovery_action(state: BasketPortfolioStateV1) -> Literal["complete", "unwind", "halt"]:
    policy = state.strategy_intent.group_policy.failure_policy
    if policy == "complete":
        return "complete"
    if policy == "halt":
        return "halt"
    return "unwind"


def register_basket_order_intents(
    state: BasketPortfolioStateV1,
    order_intents: Sequence[OrderIntentV2 | Mapping[str, Any]],
) -> BasketPortfolioStateV1:
    """Register deterministic rebalance/exit intents without mutating prior state."""

    additions = [
        item if isinstance(item, OrderIntentV2) else OrderIntentV2.model_validate(item)
        for item in order_intents
    ]
    existing_identities = {
        (item.command_id, item.client_order_id): item for item in state.order_intents
    }
    leg_by_id = {leg.leg_id: leg for leg in state.legs}
    next_state = state.model_copy(deep=True)
    for intent in additions:
        if intent.position_group_id != state.strategy_intent.position_group_id:
            raise UnifiedRuntimeContractError("basket order positionGroupId does not match state")
        leg = leg_by_id.get(str(intent.leg_id))
        if leg is None or leg.instrument_id != intent.instrument_id:
            raise UnifiedRuntimeContractError(
                "basket order legId/instrumentId must match a registered leg"
            )
        identity = (intent.command_id, intent.client_order_id)
        existing = existing_identities.get(identity)
        if existing is not None:
            if compute_runtime_contract_hash(existing) != compute_runtime_contract_hash(intent):
                raise UnifiedRuntimeContractError(
                    "basket order identity was registered with different content"
                )
            continue
        next_state.order_intents.append(intent)
        existing_identities[identity] = intent
    return BasketPortfolioStateV1.model_validate(
        next_state.model_dump(mode="json", by_alias=True, exclude_none=True)
    )


def _mark_broken(state: BasketPortfolioStateV1) -> None:
    state.status = "BROKEN_HEDGE"
    state.recovery_action = _recovery_action(state)


def _apply_fill(
    state: BasketPortfolioStateV1,
    intent: OrderIntentV2,
    event: BasketOmsEventV1,
) -> None:
    leg = next((item for item in state.legs if item.leg_id == intent.leg_id), None)
    if leg is None:
        raise UnifiedRuntimeContractError("basket fill legId is absent from state")
    quantity = Decimal(event.quantity_decimal or "0")
    price = Decimal(event.price_decimal or "0")
    multiplier = Decimal(event.price_multiplier_decimal)
    current = Decimal(leg.net_quantity_decimal)
    average = Decimal(leg.average_price_decimal)
    signed_fill = quantity if intent.side == "BUY" else -quantity
    if intent.reduce_only:
        if current == 0 or current * signed_fill >= 0 or abs(signed_fill) > abs(current):
            raise UnifiedRuntimeContractError("reduce-only basket fill must reduce without reversing a leg")
    next_quantity = current + signed_fill
    realized = Decimal(leg.realized_pnl_decimal)
    if current == 0 or current * signed_fill > 0:
        next_average = (
            (abs(current) * average + abs(signed_fill) * price) / abs(next_quantity)
            if next_quantity != 0
            else Decimal("0")
        )
    else:
        closed = min(abs(current), abs(signed_fill))
        direction = Decimal("1") if current > 0 else Decimal("-1")
        realized += (price - average) * direction * closed * multiplier
        next_average = Decimal("0") if next_quantity == 0 else average
    leg.net_quantity_decimal = canonical_decimal_string(next_quantity)
    leg.average_price_decimal = canonical_decimal_string(next_average)
    leg.realized_pnl_decimal = canonical_decimal_string(realized)
    leg.fee_decimal = canonical_decimal_string(
        Decimal(leg.fee_decimal) + Decimal(event.fee_decimal)
    )
    if leg.first_fill_available_at is None:
        leg.first_fill_available_at = event.available_at
    if intent.reduce_only:
        leg.status = "FILLED" if next_quantity == 0 else "PARTIAL"
    else:
        target = Decimal(leg.target_quantity_decimal)
        if abs(next_quantity) > target:
            raise UnifiedRuntimeContractError("basket entry fills exceed target quantity")
        leg.status = "FILLED" if abs(next_quantity) == target else "PARTIAL"


def apply_basket_oms_event(
    state: BasketPortfolioStateV1,
    event: BasketOmsEventV1 | Mapping[str, Any],
) -> BasketPortfolioStateV1:
    parsed = event if isinstance(event, BasketOmsEventV1) else BasketOmsEventV1.model_validate(event)
    event_hash = compute_runtime_contract_hash(parsed)
    existing_hash = state.processed_event_hashes.get(parsed.event_id)
    if existing_hash is not None:
        if existing_hash != event_hash:
            raise UnifiedRuntimeContractError("basket eventId was replayed with different content")
        return state
    if parse_utc_datetime(parsed.available_at) < parse_utc_datetime(state.available_at):
        raise UnifiedRuntimeContractError("basket events must be applied in availableAt order")

    next_state = state.model_copy(deep=True)
    intent: OrderIntentV2 | None = None
    if parsed.command_id is not None:
        intent = next(
            (
                item
                for item in next_state.order_intents
                if item.command_id == parsed.command_id
                and item.client_order_id == parsed.client_order_id
            ),
            None,
        )
        if intent is None:
            raise UnifiedRuntimeContractError("basket event does not match a registered OrderIntentV2")
    if parsed.event_type == "FILL":
        assert intent is not None
        _apply_fill(next_state, intent, parsed)
        if intent.reduce_only:
            next_state.status = (
                "CLOSED"
                if all(Decimal(leg.net_quantity_decimal) == 0 for leg in next_state.legs)
                else "EXITING"
            )
        elif all(
            abs(Decimal(leg.net_quantity_decimal)) == Decimal(leg.target_quantity_decimal)
            for leg in next_state.legs
        ):
            next_state.status = "OPEN"
        else:
            next_state.status = "ENTERING"
        fill_times = [
            parse_utc_datetime(leg.first_fill_available_at)
            for leg in next_state.legs
            if leg.first_fill_available_at is not None
        ]
        skew_limit = next_state.strategy_intent.group_policy.max_leg_skew_ms
        if skew_limit is not None and len(fill_times) >= 2:
            skew_ms = (max(fill_times) - min(fill_times)).total_seconds() * 1000
            if skew_ms > skew_limit:
                _mark_broken(next_state)
    elif parsed.event_type == "ACCEPTED":
        assert intent is not None
        leg = next(item for item in next_state.legs if item.leg_id == intent.leg_id)
        if leg.status == "PENDING":
            leg.status = "ACKED"
    elif parsed.event_type in {"REJECTED", "CANCELLED"}:
        assert intent is not None
        leg = next(item for item in next_state.legs if item.leg_id == intent.leg_id)
        leg.status = "REJECTED" if parsed.event_type == "REJECTED" else "CANCELLED"
        if all(Decimal(item.net_quantity_decimal) == 0 for item in next_state.legs):
            next_state.status = "HALTED" if _recovery_action(next_state) == "halt" else "FLAT"
            next_state.recovery_action = _recovery_action(next_state)
        else:
            _mark_broken(next_state)
    elif parsed.event_type == "REBALANCE_STARTED":
        if next_state.status != "OPEN":
            raise UnifiedRuntimeContractError("REBALANCE_STARTED requires OPEN basket state")
        next_state.status = "REBALANCING"
    elif parsed.event_type == "EXIT_STARTED":
        if next_state.status not in {"OPEN", "REBALANCING", "BROKEN_HEDGE"}:
            raise UnifiedRuntimeContractError("EXIT_STARTED requires an exposed basket state")
        next_state.status = "EXITING"
    elif parsed.event_type == "COMPENSATION_STARTED":
        if next_state.status != "BROKEN_HEDGE":
            raise UnifiedRuntimeContractError("COMPENSATION_STARTED requires BROKEN_HEDGE state")
        next_state.status = "COMPENSATING"
    elif parsed.event_type == "HALT":
        next_state.status = "HALTED"
        next_state.recovery_action = "halt"

    next_state.processed_event_hashes[parsed.event_id] = event_hash
    next_state.state_version += 1
    next_state.event_time = parsed.event_time
    next_state.available_at = parsed.available_at
    return BasketPortfolioStateV1.model_validate(
        next_state.model_dump(mode="json", by_alias=True, exclude_none=True)
    )


def replay_basket_oms_lifecycle(
    initial_state: BasketPortfolioStateV1,
    events: Sequence[BasketOmsEventV1 | Mapping[str, Any]],
) -> BasketPortfolioStateV1:
    state = initial_state
    parsed = [
        event if isinstance(event, BasketOmsEventV1) else BasketOmsEventV1.model_validate(event)
        for event in events
    ]
    for event in sorted(
        parsed,
        key=lambda item: (parse_utc_datetime(item.available_at), item.event_id),
    ):
        state = apply_basket_oms_event(state, event)
    return state


def project_basket_parity_state(state: BasketPortfolioStateV1) -> dict[str, Any]:
    """Strip runner-local IDs while preserving group behavior and economics."""

    return {
        "schemaVersion": "basket-parity-state.v1",
        "strategyIntentId": state.strategy_intent.strategy_intent_id,
        "positionGroupId": state.strategy_intent.position_group_id,
        "status": state.status,
        "recoveryAction": state.recovery_action,
        "legs": [
            {
                "legId": leg.leg_id,
                "instrumentId": leg.instrument_id,
                "entrySide": leg.entry_side,
                "targetQuantityDecimal": leg.target_quantity_decimal,
                "netQuantityDecimal": leg.net_quantity_decimal,
                "averagePriceDecimal": leg.average_price_decimal,
                "realizedPnlDecimal": leg.realized_pnl_decimal,
                "feeDecimal": leg.fee_decimal,
                "status": leg.status,
            }
            for leg in sorted(state.legs, key=lambda item: item.leg_id)
        ],
        "stateVersion": state.state_version,
    }


def project_basket_position_group(state: BasketPortfolioStateV1) -> PositionGroupV1:
    """Project the OMS lifecycle to the canonical PositionGroupV1 contract."""

    return PositionGroupV1(
        schemaVersion="position-group.v1",
        positionGroupId=state.strategy_intent.position_group_id,
        deploymentId=state.deployment_id,
        groupType="basket",
        status=state.status,
        instrumentIds=sorted(leg.instrument_id for leg in state.legs),
        eventTime=state.event_time,
        availableAt=state.available_at,
    )


def project_basket_runtime_parity_layers(
    *,
    state_id: str,
    run_id: str,
    strategy_intent: StrategyIntentV2,
    order_intents: Sequence[OrderIntentV2],
    events: Sequence[BasketOmsEventV1],
) -> dict[str, Any]:
    """Create the same canonical orders/fills/positions/PnL layers for every runner."""

    initial = create_basket_portfolio_state(
        state_id=state_id,
        run_id=run_id,
        strategy_intent=strategy_intent,
        order_intents=order_intents,
    )
    final = replay_basket_oms_lifecycle(initial, events)
    intent_by_identity = {
        (intent.command_id, intent.client_order_id): intent for intent in order_intents
    }
    orders = [
        {
            "strategyIntentId": intent.strategy_intent_id,
            "positionGroupId": intent.position_group_id,
            "legId": intent.leg_id,
            "instrumentId": intent.instrument_id,
            "side": intent.side,
            "quantityDecimal": intent.quantity_decimal,
            "orderType": intent.order_type,
            "timeInForce": intent.time_in_force,
            "reduceOnly": intent.reduce_only,
            "eventTime": intent.event_time,
            "availableAt": intent.available_at,
        }
        for intent in sorted(
            order_intents,
            key=lambda item: (item.available_at, str(item.leg_id), item.reduce_only),
        )
    ]
    fills: list[dict[str, Any]] = []
    for event in sorted(events, key=lambda item: (item.available_at, item.event_id)):
        if event.event_type != "FILL":
            continue
        intent = intent_by_identity[(str(event.command_id), str(event.client_order_id))]
        fills.append(
            {
                "strategyIntentId": intent.strategy_intent_id,
                "positionGroupId": intent.position_group_id,
                "legId": intent.leg_id,
                "instrumentId": intent.instrument_id,
                "side": intent.side,
                "quantityDecimal": event.quantity_decimal,
                "priceDecimal": event.price_decimal,
                "feeDecimal": event.fee_decimal,
                "priceMultiplierDecimal": event.price_multiplier_decimal,
                "reduceOnly": intent.reduce_only,
                "eventTime": event.event_time,
                "availableAt": event.available_at,
            }
        )
    leg_pnl = [
        {
            "legId": leg.leg_id,
            "instrumentId": leg.instrument_id,
            "grossRealizedPnlDecimal": leg.realized_pnl_decimal,
            "feeDecimal": leg.fee_decimal,
            "netRealizedPnlDecimal": canonical_decimal_string(
                Decimal(leg.realized_pnl_decimal) - Decimal(leg.fee_decimal)
            ),
        }
        for leg in sorted(final.legs, key=lambda item: item.leg_id)
    ]
    gross = sum(Decimal(item["grossRealizedPnlDecimal"]) for item in leg_pnl)
    fees = sum(Decimal(item["feeDecimal"]) for item in leg_pnl)
    return {
        "orders": orders,
        "fills": fills,
        "positions": [project_basket_parity_state(final)],
        "pnl": {
            "schemaVersion": "basket-pnl-parity.v1",
            "positionGroupId": strategy_intent.position_group_id,
            "status": final.status,
            "grossRealizedPnlDecimal": canonical_decimal_string(gross),
            "feeDecimal": canonical_decimal_string(fees),
            "netRealizedPnlDecimal": canonical_decimal_string(gross - fees),
            "legs": leg_pnl,
        },
    }
