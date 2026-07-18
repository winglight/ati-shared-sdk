from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


RuntimeAdapter = Literal["live", "backtest", "simulation"]
OrderActionType = Literal[
    "NO_ACTION",
    "SUBMIT_ORDER",
    "REVIEW_REQUIRED",
    "REJECT",
]


class OrderRunnerValidationIssue(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    severity: Literal["error", "warning"] = "error"
    path: str
    message: str


class ExecutionQuote(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    symbol: str
    last: float | None = None
    bid: float | None = None
    ask: float | None = None
    ts_ms: int | None = Field(default=None, alias="tsMs")
    received_at_ms: int | None = Field(default=None, alias="receivedAtMs")


class ExitExecutionIntent(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    intent_id: str = Field(alias="intentId")
    symbol: str
    side: Literal["BUY", "SELL"]
    quantity: float = Field(gt=0)
    position_side: Literal["LONG", "SHORT"] = Field(alias="positionSide")
    target_stop_price: float = Field(alias="targetStopPrice")
    trigger_price: float | None = Field(default=None, alias="triggerPrice")
    reason: str | None = None
    decision_trace_id: str | None = Field(default=None, alias="decisionTraceId")
    metrics_owner_id: str | None = Field(default=None, alias="metricsOwnerId")
    position_group_id: int | None = Field(default=None, alias="positionGroupId")
    order_spec_id: str | None = Field(default=None, alias="orderSpecId")
    metadata: dict[str, Any] = Field(default_factory=dict)


class ExecutionAction(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    type: OrderActionType
    order_type: Literal["MKT", "LMT"] | None = Field(default=None, alias="orderType")
    side: Literal["BUY", "SELL"] | None = None
    quantity: float | None = None
    limit_price: float | None = Field(default=None, alias="limitPrice")
    time_in_force: str | None = Field(default=None, alias="timeInForce")
    reason: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ExecutionPlan(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    schema_version: str = Field(default="order-runner.execution-plan.v1", alias="schemaVersion")
    plan_id: str = Field(alias="planId")
    intent_id: str = Field(alias="intentId")
    order_spec_id: str | None = Field(default=None, alias="orderSpecId")
    runtime_adapter: RuntimeAdapter = Field(alias="runtimeAdapter")
    status: Literal["armed", "planned", "review_required", "rejected"]
    reason: str
    target_stop_price: float = Field(alias="targetStopPrice")
    pre_exit_price: float | None = Field(default=None, alias="preExitPrice")
    trigger_price: float | None = Field(default=None, alias="triggerPrice")
    tick_size: float = Field(alias="tickSize")
    attempt: int
    actions: list[ExecutionAction] = Field(default_factory=list)
    trace: dict[str, Any] = Field(default_factory=dict)
