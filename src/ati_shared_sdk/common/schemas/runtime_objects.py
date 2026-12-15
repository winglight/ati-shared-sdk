"""Unified runtime DTOs for strategy-domain services."""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

from .crypto_market import CryptoMarketContract
from .unified_runtime import canonical_decimal_string


class RuntimeTraceContext(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    workflow_id: str | None = Field(default=None, alias="workflowId")
    strategy_id: str | None = Field(default=None, alias="strategyId")
    decision_trace_id: str | None = Field(default=None, alias="decisionTraceId")
    correlation_id: str | None = Field(default=None, alias="correlationId")
    run_id: str | None = Field(default=None, alias="runId")
    node_id: str | None = Field(default=None, alias="nodeId")


class RuntimeEnvelope(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: str = Field(default="v0", alias="schemaVersion")
    trace: RuntimeTraceContext = Field(default_factory=RuntimeTraceContext)
    metadata: dict[str, Any] = Field(default_factory=dict)


class RuntimeScoreFactor(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    name: str
    score: float = Field(..., ge=0.0, le=1.0)
    detail: dict[str, Any] = Field(default_factory=dict)


class MarketEvent(RuntimeEnvelope):
    event_id: str = Field(alias="eventId")
    type: Literal["bar", "ticker", "latest_price", "dom", "news", "calendar", "custom"]
    symbol: str
    timeframe: str | None = None
    ts: str
    source: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class DataBundle(RuntimeEnvelope):
    bundle_id: str = Field(alias="bundleId")
    type: str = "generic_bundle"
    symbol: str | None = None
    timeframe: str | None = None
    ts: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class GateResult(RuntimeEnvelope):
    gate_id: str = Field(alias="gateId")
    gate_type: str = Field(alias="gateType")
    accepted: bool
    score: float | None = Field(default=None, ge=0.0, le=1.0)
    reason: str | None = None
    factors: list[RuntimeScoreFactor] = Field(default_factory=list)
    ts: str


class TradeSignal(RuntimeEnvelope):
    signal_id: str = Field(alias="signalId")
    symbol: str
    action: Literal["buy", "sell", "close", "hold"]
    confidence: float = Field(..., ge=0.0, le=1.0)
    timeframe: str | None = None
    ts: str
    reason: str | None = None
    features: dict[str, Any] = Field(default_factory=dict)


class RiskScore(RuntimeEnvelope):
    risk_id: str = Field(alias="riskId")
    scope: Literal["strategy", "asset", "global", "workflow", "symbol"]
    score: float = Field(..., ge=0.0, le=1.0)
    symbol: str | None = None
    ts: str
    factors: list[RuntimeScoreFactor] = Field(default_factory=list)


class ExitSignal(RuntimeEnvelope):
    exit_id: str = Field(alias="exitId")
    symbol: str
    action: Literal["close", "reduce"]
    scope: Literal["strategy", "asset", "global"]
    ts: str
    reason_code: str = Field(alias="reasonCode")
    reason: str | None = None
    target_quantity: float | None = Field(default=None, alias="targetQuantity", gt=0.0)


OrderDecimal = Annotated[str, Field(pattern=r"^[0-9]{1,20}(?:\.[0-9]{1,18})?$", strict=True)]


class CryptoOrderDetails(BaseModel):
    """Exact business units for the crypto path of the existing order API."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    instrument_id: str = Field(alias="instrumentId", min_length=1, max_length=191)
    asset_class: Literal["CRYPTO_SPOT", "CRYPTO_PERPETUAL"] = Field(alias="assetClass")
    quantity_unit: Literal["BASE", "CONTRACTS"] = Field(alias="quantityUnit")
    quantity_decimal: OrderDecimal = Field(alias="quantityDecimal")
    limit_price_decimal: OrderDecimal | None = Field(default=None, alias="limitPriceDecimal")
    position_effect: Literal["OPEN", "CLOSE"] = Field(alias="positionEffect")
    market: CryptoMarketContract | None = None

    @model_serializer(mode="wrap")
    def preserve_exact_order_shape(self, handler):
        payload = handler(self)
        if self.market is None:
            payload.pop("market", None)
        return payload

    @field_validator("quantity_decimal", "limit_price_decimal")
    @classmethod
    def positive_decimal(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if Decimal(value) <= 0:
            raise ValueError("crypto order quantities and prices must be positive")
        return canonical_decimal_string(value)

    @model_validator(mode="after")
    def product_quantity_unit(self) -> "CryptoOrderDetails":
        perpetual = self.asset_class == "CRYPTO_PERPETUAL"
        expected_unit = "CONTRACTS" if perpetual else "BASE"
        prefix = "crypto-perpetual:" if perpetual else "crypto-spot:"
        if self.quantity_unit != expected_unit or not self.instrument_id.startswith(prefix):
            raise ValueError("crypto instrument identity and quantity unit must match its asset class")
        if self.market is not None:
            if (self.market.instrument.instrument_id != self.instrument_id
                    or self.market.instrument.asset_class != self.asset_class
                    or self.market.quantity_unit != self.quantity_unit):
                raise ValueError("crypto order differs from its signed instrument")
            self.market.validate_quantity(self.quantity_decimal)
            if self.position_effect == "OPEN" and self.market.fixed_quantity != self.quantity_decimal:
                raise ValueError("crypto opening size differs from the signed fixed quantity")
            if self.limit_price_decimal is not None and Decimal(self.limit_price_decimal) % Decimal(self.market.instrument.tick_size):
                raise ValueError("crypto limit price is outside the signed price grid")
        return self


class OrderIntent(RuntimeEnvelope):
    intent_id: str = Field(alias="intentId")
    symbol: str
    side: Literal["buy", "sell"]
    quantity: float = Field(..., gt=0.0)
    order_type: Literal["market", "limit", "stop", "stop_limit"] = Field(alias="orderType")
    ts: str
    source: Literal["strategy", "risk", "manual", "studio", "agent", "copilot"]
    limit_price: float | None = Field(default=None, alias="limitPrice")
    stop_price: float | None = Field(default=None, alias="stopPrice")
    local_symbol: str | None = Field(default=None, alias="localSymbol")
    contract_id: int | None = Field(default=None, alias="contractId")
    last_trade_date: str | None = Field(default=None, alias="lastTradeDate")
    reduce_only: bool = Field(default=False, alias="reduceOnly")
    crypto_order: CryptoOrderDetails | None = Field(default=None, alias="cryptoOrder")

    @model_serializer(mode="wrap")
    def keep_legacy_payload(self, handler):
        data = handler(self)
        if self.crypto_order is None:
            data.pop("cryptoOrder", None)
            data.pop("crypto_order", None)
        return data

    @model_validator(mode="after")
    def agent_origin(self):
        if self.source == "agent" and (self.metadata or self.trace.workflow_id is not None or self.trace.strategy_id is not None or self.trace.node_id is not None):
            raise ValueError("Agent orders have no system strategy/workflow/node or metadata override; use trace.runId for the Agent task run.")
        return self

    @model_validator(mode="after")
    def validate_crypto_order(self) -> "OrderIntent":
        details = self.crypto_order
        if details is None:
            return self
        if self.order_type not in {"market", "limit"} or self.stop_price is not None:
            raise ValueError("crypto order requires market or limit semantics")
        if float(details.quantity_decimal) != self.quantity:
            raise ValueError("quantity must agree with the exact crypto quantity")
        price = details.limit_price_decimal
        if self.order_type == "limit":
            if price is None or float(price) != self.limit_price:
                raise ValueError("limitPrice must agree with the exact crypto price")
        elif price is not None or self.limit_price is not None:
            raise ValueError("crypto market orders do not carry a limit price")
        if self.reduce_only != (details.asset_class == "CRYPTO_PERPETUAL" and details.position_effect == "CLOSE"):
            raise ValueError("reduceOnly is required exactly for an explicit perpetual close")
        return self


class OrderExecutionResult(RuntimeEnvelope):
    execution_id: str = Field(alias="executionId")
    status: Literal["accepted", "rejected", "submitted", "filled", "cancelled", "failed"]
    ts: str
    order_id: str | None = Field(default=None, alias="orderId")
    intent_id: str | None = Field(default=None, alias="intentId")
    exit_id: str | None = Field(default=None, alias="exitId")
    reason: str | None = None
