"""Unified runtime DTOs for strategy-domain services."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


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


    @model_validator(mode="after")
    def agent_origin(self):
        if self.source == "agent" and (self.metadata or self.trace.workflow_id is not None or self.trace.strategy_id is not None or self.trace.node_id is not None):
            raise ValueError("Agent orders have no system strategy/workflow/node or metadata override; use trace.runId for the Agent task run.")
        return self


class OrderExecutionResult(RuntimeEnvelope):
    execution_id: str = Field(alias="executionId")
    status: Literal["accepted", "rejected", "submitted", "filled", "cancelled", "failed"]
    ts: str
    order_id: str | None = Field(default=None, alias="orderId")
    intent_id: str | None = Field(default=None, alias="intentId")
    exit_id: str | None = Field(default=None, alias="exitId")
    reason: str | None = None
