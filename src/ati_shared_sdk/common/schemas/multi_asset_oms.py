"""U5 broker-neutral Decimal DTOs and deterministic reconciliation helpers."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from .unified_runtime import (
    UnifiedRuntimeContractError,
    UnifiedRuntimeModel,
    _require_identifier,
    _require_text,
    canonical_decimal_string,
    canonical_utc_timestamp,
    parse_utc_datetime,
)


def _normalize_decimal(value: Any) -> str:
    return canonical_decimal_string(value)


def _validate_clock(event_time: str, available_at: str) -> None:
    if parse_utc_datetime(available_at) < parse_utc_datetime(event_time):
        raise UnifiedRuntimeContractError("availableAt must not be earlier than eventTime")


class BrokerOrderIdentityV2(UnifiedRuntimeModel):
    schema_version: Literal["broker-order-identity.v2"] = Field(alias="schemaVersion")
    execution_target_id: str = Field(alias="executionTargetId")
    broker_order_id: str = Field(alias="brokerOrderId")

    @field_validator("execution_target_id", "broker_order_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @property
    def composite_key(self) -> tuple[str, str]:
        return self.execution_target_id, self.broker_order_id


class BrokerOrderRequestV2(UnifiedRuntimeModel):
    """Broker-neutral order shape; no broker-native fields or routing fallback."""

    schema_version: Literal["broker-order-request.v2"] = Field(alias="schemaVersion")
    command_id: str = Field(alias="commandId")
    client_order_id: str = Field(alias="clientOrderId")
    execution_target_id: str = Field(alias="executionTargetId")
    instrument_id: str = Field(alias="instrumentId")
    side: Literal["BUY", "SELL"]
    order_type: Literal["MARKET", "LIMIT", "STOP", "STOP_LIMIT"] = Field(alias="orderType")
    quantity_decimal: str = Field(alias="quantityDecimal")
    limit_price_decimal: str | None = Field(default=None, alias="limitPriceDecimal")
    stop_price_decimal: str | None = Field(default=None, alias="stopPriceDecimal")
    time_in_force: Literal["DAY", "GTC", "IOC", "FOK"] = Field(alias="timeInForce")
    reduce_only: bool = Field(alias="reduceOnly")
    position_effect: Literal["OPEN", "CLOSE", "AUTO"] = Field(alias="positionEffect")
    position_group_id: str = Field(alias="positionGroupId")
    leg_id: str | None = Field(default=None, alias="legId")

    @field_validator(
        "command_id",
        "client_order_id",
        "execution_target_id",
        "instrument_id",
        "position_group_id",
        "leg_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator(
        "quantity_decimal",
        "limit_price_decimal",
        "stop_price_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str | None:
        return None if value is None else _normalize_decimal(value)

    @model_validator(mode="after")
    def _validate_order(self) -> "BrokerOrderRequestV2":
        if Decimal(self.quantity_decimal) <= 0:
            raise UnifiedRuntimeContractError("quantityDecimal must be greater than zero")
        if self.order_type in {"LIMIT", "STOP_LIMIT"} and self.limit_price_decimal is None:
            raise UnifiedRuntimeContractError(
                f"{self.order_type} orders require limitPriceDecimal"
            )
        if self.order_type in {"STOP", "STOP_LIMIT"} and self.stop_price_decimal is None:
            raise UnifiedRuntimeContractError(
                f"{self.order_type} orders require stopPriceDecimal"
            )
        if self.order_type == "MARKET" and (
            self.limit_price_decimal is not None or self.stop_price_decimal is not None
        ):
            raise UnifiedRuntimeContractError(
                "MARKET orders must not declare limitPriceDecimal or stopPriceDecimal"
            )
        for price in (self.limit_price_decimal, self.stop_price_decimal):
            if price is not None and Decimal(price) <= 0:
                raise UnifiedRuntimeContractError("order prices must be greater than zero")
        if self.reduce_only and self.position_effect != "CLOSE":
            raise UnifiedRuntimeContractError(
                "reduceOnly orders require positionEffect=CLOSE"
            )
        return self


class BrokerOrderUpdateV2(UnifiedRuntimeModel):
    schema_version: Literal["broker-order-update.v2"] = Field(alias="schemaVersion")
    identity: BrokerOrderIdentityV2
    command_id: str = Field(alias="commandId")
    client_order_id: str = Field(alias="clientOrderId")
    instrument_id: str = Field(alias="instrumentId")
    status: Literal[
        "PENDING_SUBMIT",
        "SUBMITTED",
        "PARTIALLY_FILLED",
        "FILLED",
        "CANCELLED",
        "REJECTED",
        "EXPIRED",
    ]
    cumulative_filled_decimal: str = Field(alias="cumulativeFilledDecimal")
    remaining_decimal: str = Field(alias="remainingDecimal")
    average_fill_price_decimal: str | None = Field(default=None, alias="averageFillPriceDecimal")
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator("command_id", "client_order_id", "instrument_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator(
        "cumulative_filled_decimal",
        "remaining_decimal",
        "average_fill_price_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str | None:
        return None if value is None else _normalize_decimal(value)

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_update(self) -> "BrokerOrderUpdateV2":
        _validate_clock(self.event_time, self.available_at)
        if Decimal(self.cumulative_filled_decimal) < 0 or Decimal(self.remaining_decimal) < 0:
            raise UnifiedRuntimeContractError("order quantities must not be negative")
        if self.average_fill_price_decimal is not None and Decimal(self.average_fill_price_decimal) <= 0:
            raise UnifiedRuntimeContractError("averageFillPriceDecimal must be greater than zero")
        if self.status == "FILLED" and Decimal(self.remaining_decimal) != 0:
            raise UnifiedRuntimeContractError("FILLED order updates require remainingDecimal=0")
        return self


class BrokerFillV2(UnifiedRuntimeModel):
    schema_version: Literal["broker-fill.v2"] = Field(alias="schemaVersion")
    fill_id: str = Field(alias="fillId")
    broker_execution_id: str = Field(alias="brokerExecutionId")
    order_identity: BrokerOrderIdentityV2 = Field(alias="orderIdentity")
    instrument_id: str = Field(alias="instrumentId")
    position_group_id: str = Field(alias="positionGroupId")
    leg_id: str | None = Field(default=None, alias="legId")
    side: Literal["BUY", "SELL"]
    quantity_decimal: str = Field(alias="quantityDecimal")
    price_decimal: str = Field(alias="priceDecimal")
    fee_decimal: str = Field(alias="feeDecimal")
    fee_currency: str = Field(alias="feeCurrency")
    liquidity_role: Literal["MAKER", "TAKER", "UNKNOWN"] = Field(alias="liquidityRole")
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator(
        "fill_id",
        "broker_execution_id",
        "instrument_id",
        "position_group_id",
        "leg_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator("quantity_decimal", "price_decimal", "fee_decimal", mode="before")
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str:
        return _normalize_decimal(value)

    @field_validator("fee_currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        return _require_text(value, "feeCurrency")

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_fill(self) -> "BrokerFillV2":
        _validate_clock(self.event_time, self.available_at)
        if Decimal(self.quantity_decimal) <= 0 or Decimal(self.price_decimal) <= 0:
            raise UnifiedRuntimeContractError("fill quantity and price must be greater than zero")
        if Decimal(self.fee_decimal) < 0:
            raise UnifiedRuntimeContractError("fill fee must not be negative")
        return self


class BrokerPositionV2(UnifiedRuntimeModel):
    schema_version: Literal["broker-position.v2"] = Field(alias="schemaVersion")
    account_id: str = Field(alias="accountId")
    execution_target_id: str = Field(alias="executionTargetId")
    instrument_id: str = Field(alias="instrumentId")
    position_group_id: str | None = Field(default=None, alias="positionGroupId")
    leg_id: str | None = Field(default=None, alias="legId")
    quantity_decimal: str = Field(alias="quantityDecimal")
    average_price_decimal: str | None = Field(default=None, alias="averagePriceDecimal")
    mark_price_decimal: str | None = Field(default=None, alias="markPriceDecimal")
    settlement_currency: str = Field(alias="settlementCurrency")
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator(
        "account_id",
        "execution_target_id",
        "instrument_id",
        "position_group_id",
        "leg_id",
    )
    @classmethod
    def _validate_identifiers(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        return _require_identifier(value, info.field_name)

    @field_validator(
        "quantity_decimal",
        "average_price_decimal",
        "mark_price_decimal",
        mode="before",
    )
    @classmethod
    def _normalize_decimals(cls, value: Any) -> str | None:
        return None if value is None else _normalize_decimal(value)

    @field_validator("settlement_currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        return _require_text(value, "settlementCurrency")

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_position(self) -> "BrokerPositionV2":
        _validate_clock(self.event_time, self.available_at)
        if self.quantity_decimal != "0" and self.average_price_decimal is None:
            raise UnifiedRuntimeContractError(
                "non-flat broker positions require averagePriceDecimal"
            )
        for value in (self.average_price_decimal, self.mark_price_decimal):
            if value is not None and Decimal(value) <= 0:
                raise UnifiedRuntimeContractError("position prices must be greater than zero")
        return self


class BrokerBalanceV2(UnifiedRuntimeModel):
    schema_version: Literal["broker-balance.v2"] = Field(alias="schemaVersion")
    account_id: str = Field(alias="accountId")
    execution_target_id: str = Field(alias="executionTargetId")
    currency: str
    balance_type: Literal[
        "CASH",
        "EQUITY",
        "AVAILABLE",
        "MARGIN_USED",
        "MAINTENANCE_MARGIN",
    ] = Field(alias="balanceType")
    amount_decimal: str = Field(alias="amountDecimal")
    event_time: str = Field(alias="eventTime")
    available_at: str = Field(alias="availableAt")

    @field_validator("account_id", "execution_target_id")
    @classmethod
    def _validate_identifiers(cls, value: str, info: Any) -> str:
        return _require_identifier(value, info.field_name)

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        return _require_text(value, "currency")

    @field_validator("amount_decimal", mode="before")
    @classmethod
    def _normalize_amount(cls, value: Any) -> str:
        return _normalize_decimal(value)

    @field_validator("event_time", "available_at", mode="before")
    @classmethod
    def _normalize_timestamps(cls, value: Any) -> str:
        return canonical_utc_timestamp(value)

    @model_validator(mode="after")
    def _validate_balance(self) -> "BrokerBalanceV2":
        _validate_clock(self.event_time, self.available_at)
        return self


class BrokerReconciliationV1(UnifiedRuntimeModel):
    schema_version: Literal["broker-reconciliation.v1"] = Field(alias="schemaVersion")
    execution_target_id: str = Field(alias="executionTargetId")
    order_updates: list[BrokerOrderUpdateV2] = Field(alias="orderUpdates")
    fills: list[BrokerFillV2]
    positions: list[BrokerPositionV2]
    balances: list[BrokerBalanceV2]

    @field_validator("execution_target_id")
    @classmethod
    def _validate_target(cls, value: str) -> str:
        return _require_identifier(value, "executionTargetId")

    @model_validator(mode="after")
    def _validate_reconciliation(self) -> "BrokerReconciliationV1":
        order_keys = [item.identity.composite_key for item in self.order_updates]
        if len(set(order_keys)) != len(order_keys):
            raise UnifiedRuntimeContractError(
                "reconciliation order updates require unique composite broker identity"
            )
        fill_ids = [item.fill_id for item in self.fills]
        execution_ids = [item.broker_execution_id for item in self.fills]
        if len(set(fill_ids)) != len(fill_ids) or len(set(execution_ids)) != len(execution_ids):
            raise UnifiedRuntimeContractError(
                "reconciliation fills require unique fillId and brokerExecutionId"
            )
        for collection in (self.order_updates, self.positions, self.balances):
            for item in collection:
                target = (
                    item.identity.execution_target_id
                    if isinstance(item, BrokerOrderUpdateV2)
                    else item.execution_target_id
                )
                if target != self.execution_target_id:
                    raise UnifiedRuntimeContractError(
                        "reconciliation evidence must use one executionTargetId"
                    )
        for fill in self.fills:
            if fill.order_identity.execution_target_id != self.execution_target_id:
                raise UnifiedRuntimeContractError(
                    "reconciliation fills must use the reconciliation executionTargetId"
                )
        return self
