"""HTTP client and schema definitions for the Risk service proxy layer."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Awaitable, Callable, Mapping, MutableMapping, Sequence, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from ati_shared_sdk.common.market_data.pricing import PriceNormalizer
from ati_shared_sdk.common.position_limits import PositionQuantityCaps
from ati_shared_sdk.common.service_client_retry import await_service_readiness, request_with_retry

try:
    from ati_shared_sdk.app_logging.context import ContextRequestIdManager
except Exception:  # pragma: no cover
    from ati_shared_sdk.app_logging.context import ContextRequestIdManager

LOGGER = logging.getLogger(__name__)

__all__ = [
    "GlobalRiskHaltDiagnosticsResponse",
    "GlobalRiskSettingsPayload",
    "GlobalRiskSettingsResponse",
    "GlobalRiskStatusResponse",
    "GlobalRiskHaltClearResponse",
    "PositionLimitPayload",
    "LossLimitPayload",
    "TrailingStopPayload",
    "RiskRulePayload",
    "RiskRuleCreatePayload",
    "RiskRuleResponse",
    "RiskRuleListResponse",
    "RiskActionPayload",
    "RiskEventPayload",
    "RiskScoreFactorPayload",
    "RiskScorePayload",
    "ExitSignalPayload",
    "RiskSpecRulePayload",
    "RiskSpecSummaryResponse",
    "OrderEvaluationRequest",
    "OrderEvaluationResponse",
    "PreEntryEvaluationRequest",
    "PreEntryEvaluationResponse",
    "PositionEvaluationRequest",
    "PositionEvaluationResponse",
    "RiskEventsResponse",
    "RiskPerformanceSummary",
    "RiskOverviewResponse",
    "ExitIntentPayload",
    "ExitIntentRecord",
    "ExitTemplatePayload",
    "ExitTemplateRecord",
    "ExitSettingsPayload",
    "ExitSymbolSummary",
    "ExitSummaryResponse",
    "RiskServiceClient",
    "RiskServiceError",
    "RiskServiceResponseError",
    "RiskServiceUnavailable",
]


class PositionLimitPayload(BaseModel):
    """Schema describing optional position limit thresholds for a rule."""

    model_config = ConfigDict(extra="ignore")

    max_net: float | None = Field(
        None,
        description="Maximum absolute net position allowed across directions",
    )
    max_long: float | None = Field(None, description="Maximum long exposure allowed")
    max_short: float | None = Field(None, description="Maximum short exposure allowed")


class LossLimitPayload(BaseModel):
    """Schema describing loss guard configuration for a rule."""

    model_config = ConfigDict(extra="ignore")

    max_unrealized: float | None = Field(
        None, description="Absolute unrealized loss threshold that triggers actions"
    )
    max_unrealized_pct: float | None = Field(
        None,
        description="Unrealized loss percentage threshold expressed as 0-1 range",
    )


class TrailingStopPayload(BaseModel):
    """Schema describing trailing stop offsets."""

    model_config = ConfigDict(extra="ignore")

    price_distance: float | None = Field(
        None, description="Absolute price distance used to trail the stop"
    )
    percent: float | None = Field(
        None, description="Trailing percentage expressed as 0-1 range"
    )
    atr_multiplier: float | None = Field(
        None, description="ATR multiplier applied to derive trailing distance"
    )


class RiskRulePayload(BaseModel):
    """Representation of a risk rule maintained by the downstream service."""

    model_config = ConfigDict(extra="ignore")

    id: str | None = Field(None, description="Unique identifier for the rule")
    symbol: str | None = Field(
        None, description="Symbol the rule applies to; null for global rules"
    )
    enabled: bool = Field(True, description="Whether the rule is currently active")
    position_limit: PositionLimitPayload | None = Field(
        None, description="Optional position limit constraints"
    )
    loss_limit: LossLimitPayload | None = Field(
        None, description="Optional loss limit configuration"
    )
    stop_loss_offset: float | None = Field(
        None, description="Static price offset for stop-loss triggers"
    )
    take_profit_offset: float | None = Field(
        None, description="Static price offset for take-profit triggers"
    )
    trailing_stop: TrailingStopPayload | None = Field(
        None, description="Optional trailing stop configuration"
    )
    atr_params: Mapping[str, Any] | None = Field(
        None, description="Optional ATR trailing configuration blob"
    )
    stop_loss_price: float | None = Field(
        None, description="Absolute stop-loss price target if configured"
    )
    take_profit_price: float | None = Field(
        None, description="Absolute take-profit price target if configured"
    )
    price_scale: float | None = Field(
        None,
        description="Scaling factor applied to rule price fields after normalisation",
    )
    price_scale_source: str | None = Field(
        None,
        description="Source describing how the price scale was derived",
    )
    max_loss_percent: float | None = Field(
        None, description="Maximum tolerated percentage loss expressed as 0-1"
    )
    max_time_span: int | None = Field(
        None, description="Maximum holding duration in minutes before forced exit"
    )
    auto_trailing: bool = Field(
        False, description="Whether ATR trailing should be automatically maintained"
    )
    rule_type: str = Field("fixed", description="Rule family, e.g. fixed or trailing")
    notes: str | None = Field(None, description="Free-form notes about the rule")


class RiskRuleCreatePayload(RiskRulePayload):
    """Payload used when creating a new risk rule."""

    id: str | None = Field(
        None,
        description="Optional identifier supplied by the client; generated when omitted",
    )


class RiskRuleResponse(BaseModel):
    """Envelope returned by the downstream service for single rule operations."""

    model_config = ConfigDict(extra="ignore")

    rule: RiskRulePayload


class RiskRuleListResponse(BaseModel):
    """Response payload for the rule listing endpoint."""

    model_config = ConfigDict(extra="ignore")

    items: Sequence[RiskRulePayload] = Field(
        default_factory=list, description="Collection of configured rules"
    )


class RiskActionPayload(BaseModel):
    """Representation of a remediation action generated by the risk engine."""

    model_config = ConfigDict(extra="ignore")

    action: str
    symbol: str
    side: str | None = None
    quantity: float | None = None
    description: str | None = None


class RiskEventPayload(BaseModel):
    """Risk event emitted by the downstream service."""

    model_config = ConfigDict(extra="ignore")

    id: str
    symbol: str
    message: str
    level: str
    created_at: datetime
    metrics: Mapping[str, Any] | None = None
    actions: Sequence[RiskActionPayload] = ()


class RiskScoreFactorPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    score: float
    detail: Mapping[str, Any] = Field(default_factory=dict)


class RiskScorePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    scope: str
    score: float
    symbol: str | None = None
    reason: str | None = None
    factors: Sequence[RiskScoreFactorPayload] = ()


class ExitSignalPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    exit_id: str = Field(alias="exitId")
    symbol: str
    action: str
    scope: str
    reason_code: str = Field(alias="reasonCode")
    reason: str | None = None
    target_quantity: float | None = Field(default=None, alias="targetQuantity")


class RiskSpecRulePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    rule_id: str = Field(alias="ruleId")
    scope: str
    symbol: str | None = None
    enabled: bool = True
    rule_type: str = Field(alias="ruleType")
    config: Mapping[str, Any] = Field(default_factory=dict)
    notes: str | None = None


class RiskSpecSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    spec_version: str = Field(default="risk-spec/v0", alias="specVersion")
    generated_at: str = Field(alias="generatedAt")
    symbol: str | None = None
    strategy_rules: Sequence[RiskSpecRulePayload] = Field(default_factory=tuple, alias="strategyRules")
    asset_rules: Sequence[RiskSpecRulePayload] = Field(default_factory=tuple, alias="assetRules")
    global_rules: Sequence[RiskSpecRulePayload] = Field(default_factory=tuple, alias="globalRules")
    exit_templates: Sequence[RiskSpecRulePayload] = Field(default_factory=tuple, alias="exitTemplates")
    global_settings: Mapping[str, Any] = Field(default_factory=dict, alias="globalSettings")
    global_status: Mapping[str, Any] = Field(default_factory=dict, alias="globalStatus")
    halt_diagnostics: Mapping[str, Any] = Field(default_factory=dict, alias="haltDiagnostics")
    guardrails: Mapping[str, Any] | None = None


class OrderEvaluationRequest(BaseModel):
    """Payload describing an order that should be validated by the risk engine."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    symbol: str
    side: str
    quantity: float
    current_position: float | None = None
    account_equity: float | None = None
    entry_price: float | None = Field(default=None, alias="entryPrice")
    stop_price: float | None = Field(default=None, alias="stopPrice")
    risk_distance: float | None = Field(default=None, alias="riskDistance")
    reference_levels: Mapping[str, Any] | None = Field(default=None, alias="referenceLevels")
    metadata: Mapping[str, Any] | None = None
    atr: float | None = None
    local_symbol: str | None = Field(default=None, alias="localSymbol")
    contract_id: int | None = Field(default=None, alias="contractId")
    workflow_id: str | None = Field(default=None, alias="workflowId")
    strategy_id: str | None = Field(default=None, alias="strategyId")
    spec_hash: str | None = Field(default=None, alias="specHash")
    deployment_id: int | None = Field(default=None, alias="deploymentId", gt=0)
    decision_trace_id: str | None = Field(default=None, alias="decisionTraceId")
    risk_management_spec: Mapping[str, Any] | None = Field(default=None, alias="riskManagementSpec")
    exit_engine_spec: Mapping[str, Any] | None = Field(default=None, alias="exitEngineSpec")
    source_package_key: str | None = Field(default=None, alias="sourcePackageKey")
    timestamp: str | None = None
    last_realized_loss_at: str | None = Field(default=None, alias="lastRealizedLossAt")


class OrderEvaluationResponse(BaseModel):
    """Decision returned by the risk engine for an order submission."""

    model_config = ConfigDict(extra="ignore")

    permitted: bool
    reason: str | None = None
    events: Sequence[RiskEventPayload] = ()
    risk_score: RiskScorePayload | None = None


class PreEntryEvaluationRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    signal_id: str | None = Field(default=None, alias="signalId")
    strategy_id: str | None = Field(default=None, alias="strategyId")
    symbol: str | None = None
    side: str | None = None
    intended_qty: float | None = Field(default=None, alias="intendedQty")
    entry_style: str | None = Field(default=None, alias="entryStyle")
    timestamp: str | None = None
    decision: Mapping[str, Any] | None = None
    signal_context: Mapping[str, Any] | None = Field(default=None, alias="signalContext")
    features: Mapping[str, Any] | None = None
    trend_features: Mapping[str, Any] | None = Field(default=None, alias="trendFeatures")
    market: Mapping[str, Any] | None = None
    execution: Mapping[str, Any] | None = None
    context: Mapping[str, Any] | None = None
    account: Mapping[str, Any] | None = None
    config: Mapping[str, Any] | None = None


class PreEntryEvaluationResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    signal_id: str | None = Field(default=None, alias="signalId")
    strategy_id: str | None = Field(default=None, alias="strategyId")
    symbol: str | None = None
    decision: str
    direction: str
    score: float
    confidence: float
    effective_qty: float = Field(alias="effectiveQty")
    actions: Mapping[str, Any] = Field(default_factory=dict)
    reasons: Sequence[str] = ()
    diagnostics: Mapping[str, Any] = Field(default_factory=dict)
    scores: Mapping[str, float] = Field(default_factory=dict)
    rule_results: Mapping[str, str] = Field(default_factory=dict, alias="ruleResults")


class PositionEvaluationRequest(BaseModel):
    """Payload describing an open position that should be evaluated."""

    model_config = ConfigDict(extra="ignore")

    symbol: str
    quantity: float
    avg_cost: float
    market_price: float | None = None
    unrealized_pnl: float | None = None
    realized_pnl: float | None = None
    account_equity: float | None = None


class PositionEvaluationResponse(BaseModel):
    """Response payload containing triggered events for a position evaluation."""

    model_config = ConfigDict(extra="ignore")

    events: Sequence[RiskEventPayload] = ()
    risk_scores: Sequence[RiskScorePayload] = Field(default_factory=tuple, alias="riskScores")
    exit_signals: Sequence[ExitSignalPayload] = Field(default_factory=tuple, alias="exitSignals")


class RiskEventsResponse(BaseModel):
    """Response payload wrapping a list of recent events."""

    model_config = ConfigDict(extra="ignore")

    items: Sequence[RiskEventPayload] = Field(
        default_factory=list, description="Collection of recent events"
    )


class RiskPerformanceSummary(BaseModel):
    """Aggregated metrics reported by the downstream risk service."""

    model_config = ConfigDict(extra="ignore")

    total_events: int
    events_by_level: Mapping[str, int]
    actions: Mapping[str, int]
    last_event_at: datetime | None = None
    tracked_metrics: Mapping[str, float] = Field(
        default_factory=dict,
        description="Aggregated metrics totals across all rules",
    )
    rules: Mapping[str, Mapping[str, Any]] = Field(
        default_factory=dict,
        description="Per-rule metrics and counters",
    )


class RiskOverviewResponse(BaseModel):
    """Aggregated risk dashboard payload returned by the API gateway."""

    model_config = ConfigDict(extra="ignore")

    rules: RiskRuleListResponse
    metrics: RiskPerformanceSummary
    events: RiskEventsResponse


class ExitIntentPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    symbol: str
    strategy_id: str | int | None = None
    correlation_id: str | None = None
    decision_trace_id: str | None = None
    action: str
    side: str | None = None
    quantity: float | None = None
    target_position: float | None = None
    reason: str | None = None
    metadata: Mapping[str, Any] | None = None


class ExitIntentRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    timestamp: str
    symbol: str | None = None
    strategy_id: str | int | None = None
    correlation_id: str | None = None
    decision_trace_id: str | None = None
    exec_plan_id: str | None = None
    action: str
    side: str | None = None
    quantity: float | None = None
    target_position: float | None = None
    reason: str | None = None
    metadata: Mapping[str, Any] = Field(default_factory=dict)
    simulation: Mapping[str, Any] | None = None
    order: Mapping[str, Any] | None = None


class ExitSettingsPayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    rule_id: str | None = None
    symbol: str
    enabled: bool = True
    position_limit: PositionLimitPayload | None = None
    loss_limit: LossLimitPayload | None = None
    max_time_span: int | None = None
    template_id: str | None = None
    stop_loss_price: float | None = None
    take_profit_price: float | None = None
    stop_loss_offset: float | None = None
    take_profit_offset: float | None = None
    exit_mode: str | None = None
    atr_timeframe: str | None = None
    stop_loss_mode: str | None = None
    take_profit_mode: str | None = None
    trailing_enabled: bool | None = None
    trailing_offset: float | None = None
    break_even_enabled: bool | None = None
    break_even_trigger_r: float | None = None
    partial_take_profits: Sequence[Mapping[str, Any]] | None = None
    exit_cooldown_seconds: float | None = None
    strategy_signal_exit_enabled: bool | None = None
    dom_signal_exit_enabled: bool | None = None
    candle_signal_exit_enabled: bool | None = None
    reverse_signal_policy: str | None = None
    reverse_signal_min_hold_seconds: float | None = None
    reverse_signal_cooldown_seconds: float | None = None
    reverse_signal_confirm_ticks: int | None = None
    reverse_signal_max_triggers_per_window: int | None = None
    reverse_signal_window_seconds: float | None = None
    reverse_signal_min_favorable_pnl: float | None = None
    rule_type: str = "strategy_exit"
    notes: str | None = None


class ExitTemplatePayload(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = None
    name: str
    description: str | None = None
    enabled: bool = True
    exit_mode: str = "fixed_rr"
    atr_timeframe: str | None = "5m"
    stop_loss_mode: str = "fixed_price"
    take_profit_mode: str = "fixed_price"
    stop_loss_offset: float | None = None
    take_profit_offset: float | None = None
    stop_loss_price: float | None = None
    take_profit_price: float | None = None
    trailing_enabled: bool | None = None
    trailing_offset: float | None = None
    break_even_enabled: bool | None = None
    break_even_trigger_r: float | None = None
    partial_take_profits: Sequence[Mapping[str, Any]] | None = None


class ExitTemplateRecord(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    description: str | None = None
    enabled: bool = True
    settings: Mapping[str, Any] = Field(default_factory=dict)


class ExitSymbolSummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    symbol: str
    settings: Mapping[str, Any] = Field(default_factory=dict)
    runtime: Mapping[str, Any] = Field(default_factory=dict)
    stats: Mapping[str, int] = Field(default_factory=dict)
    order_runner_exit_protection: Mapping[str, Any] = Field(
        default_factory=dict,
        alias="orderRunnerExitProtection",
    )


class ExitSummaryResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    items: Sequence[ExitSymbolSummary] = Field(default_factory=tuple)
    logs: Sequence[Mapping[str, Any]] = Field(default_factory=tuple)
    orders: Sequence[Mapping[str, Any]] = Field(default_factory=tuple)
    intents: Sequence[ExitIntentRecord] = Field(default_factory=tuple)
    timestamp: str | None = None


class GlobalRiskSettingsPayload(BaseModel):
    """Global risk guardrails configuration shared across strategies."""

    model_config = ConfigDict(extra="ignore")

    max_drawdown_ratio: float
    max_loss_streak_trades: int
    consecutive_loss_days_threshold: int
    halt_duration_days: int
    single_trade_max_loss: float | None = None
    daily_max_loss: float | None = None
    weekend_force_close: bool | None = None
    stop_loss_execution: Literal["broker_stp", "risk_market"] | None = None
    position_quantity_limits: PositionQuantityCaps | None = None


class GlobalRiskSettingsResponse(BaseModel):
    """Envelope for global settings responses."""

    model_config = ConfigDict(extra="ignore")

    broker_account_id: str | None = None
    settings: GlobalRiskSettingsPayload
    defaults: GlobalRiskSettingsPayload | None = None
    defaultsVersion: str | None = None


class PositionExitLevelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    symbol: str = Field(min_length=1, max_length=30)
    contract_id: int = Field(gt=0)
    position_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    field: Literal["sl", "tp"]
    price: float = Field(gt=0)


class PositionTrailUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(min_length=1, max_length=30)
    contract_id: StrictInt = Field(gt=0)
    position_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    enabled: StrictBool
    expected_revision: StrictInt = Field(ge=0)


class CopilotTrailUpdate(PositionTrailUpdate):
    operation_id: str = Field(pattern=r"^[a-f0-9]{64}$")


class AccountRiskIdentityDiagnostics(BaseModel):
    """Allowlisted verified identity evidence; legacy services may omit it."""

    model_config = ConfigDict(extra="ignore")

    schemaVersion: Literal["account-risk-identity.v2"]
    verified: StrictBool
    equityBaselineReady: StrictBool
    scopeHash: str | None = None
    legacyIdentityUnverified: StrictBool
    tradeLossStreakEvidence: Literal["VERIFIED", "UNVERIFIED"]


class GlobalRiskStatusResponse(BaseModel):
    """Runtime status payload for global risk controls."""

    model_config = ConfigDict(extra="ignore")
    haltRelease: Mapping[str, Any] | None = None

    riskIdentity: AccountRiskIdentityDiagnostics | None = None
    broker_account_id: str | None = None
    daily_halt: bool
    halt_until: str | None = None
    loss_streak_trades: int
    loss_streak_days: int
    today_drawdown_ratio: float
    day_date: str | None = None
    adapter_id: str | None = None
    daily_equity: Mapping[str, Any] | None = None
    timestamp: str


class GlobalRiskHaltClearResponse(BaseModel):
    """Response payload for clearing the global halt flag."""

    model_config = ConfigDict(extra="ignore")
    haltRelease: Mapping[str, Any] | None = None

    riskIdentity: AccountRiskIdentityDiagnostics | None = None
    broker_account_id: str | None = None
    cleared: bool
    legacyCleared: StrictBool | None = None
    currentAccountRiskStillApplies: StrictBool | None = None
    resetScopeHash: str | None = None
    targetChanged: StrictBool | None = None
    resetRequestId: str | None = None
    replayed: StrictBool | None = None
    haltStateHash: str | None = None
    requiresLegacyAcknowledgement: StrictBool | None = None


class GlobalRiskHaltThresholds(BaseModel):
    model_config = ConfigDict(extra="ignore")

    max_drawdown_ratio: float | None
    max_loss_streak_trades: int | None
    consecutive_loss_days_threshold: int | None
    daily_max_loss: float | None = None
    single_trade_max_loss: float | None = None


class GlobalRiskHaltMetrics(BaseModel):
    model_config = ConfigDict(extra="ignore")

    drawdown_ratio: float
    daily_pnl: float | None = None
    loss_streak_trades: int
    loss_streak_days: int
    opening_equity: float | None = None
    latest_equity: float | None = None
    equity_change: float | None = None
    broker_daily_pnl: float | None = None
    equity_sample_count: int = 0


class GlobalRiskHaltTriggers(BaseModel):
    model_config = ConfigDict(extra="ignore")

    drawdown: bool | None
    loss_streak_trades: bool | None
    daily_max_loss: bool | None = None
    loss_streak_days: bool | None


class GlobalRiskHaltSnapshot(BaseModel):
    model_config = ConfigDict(extra="ignore")

    captured_at: str | None = None
    scope: str | None = None
    halt_until: str | None = None
    halt_reason_summary: str | None = None
    active_reasons: Sequence[str] = ()
    thresholds: GlobalRiskHaltThresholds | None = None
    metrics: GlobalRiskHaltMetrics | None = None
    triggers: GlobalRiskHaltTriggers | None = None


class GlobalRiskHaltDiagnosticsResponse(BaseModel):
    """Diagnostics payload for global halt evaluation."""

    model_config = ConfigDict(extra="ignore")
    haltRelease: Mapping[str, Any] | None = None

    riskIdentity: AccountRiskIdentityDiagnostics | None = None
    haltStateHash: str | None = None
    broker_account_id: str | None = None
    settings_status: str | None = None
    evaluation_status: str | None = None
    settings_problem: Mapping[str, Any] | None = None
    daily_halt: bool
    halt_active: bool | None = None
    halt_scope: str | None = None
    halt_until: str | None = None
    remaining_seconds: int | None = None
    remaining_duration: str | None = None
    halt_reason_summary: str | None = None
    active_reasons: Sequence[str] = ()
    timestamp: str
    thresholds: GlobalRiskHaltThresholds
    metrics: GlobalRiskHaltMetrics
    triggers: GlobalRiskHaltTriggers
    trigger_snapshot: GlobalRiskHaltSnapshot | None = None


class RiskServiceError(RuntimeError):
    """Base exception for risk service proxy failures."""


@dataclass(slots=True)
class RiskServiceResponseError(RiskServiceError):
    """Raised when the downstream service returns a non-success response."""

    status_code: int
    detail: str | None = None

    def __str__(self) -> str:  # pragma: no cover - trivial formatting helper
        message = self.detail or "Risk service returned an error"
        return f"{message} (status={self.status_code})"


class RiskServiceUnavailable(RiskServiceError):
    """Raised when the downstream risk service cannot be reached."""


class RiskServiceClient:
    """HTTP client wrapper for communicating with the risk microservice."""

    _EXIT_SETTINGS_TIMEOUT_SECONDS = 20.0

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        price_normalizer: PriceNormalizer | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
        retry_attempts: int = 2,
        retry_backoff: float = 0.25,
        retry_max_backoff: float = 2.0,
        evaluation_retry_attempts: int = 2,
        readiness_timeout: float = 1.5,
        readiness_retry_backoff: float = 0.5,
        readiness_max_wait: float = 8.0,
        readiness_cache_ttl: float = 1.0,
    ) -> None:
        self._base_url = self.normalize_base_url(base_url)
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._request_id_manager = ContextRequestIdManager()
        self._normalizer = price_normalizer or PriceNormalizer()
        self._base_url_resolver = base_url_resolver
        self._base_url_lock = asyncio.Lock()
        self._retry_attempts = max(0, int(retry_attempts))
        self._retry_backoff = max(0.0, float(retry_backoff))
        self._retry_max_backoff = max(0.0, float(retry_max_backoff))
        self._evaluation_retry_attempts = max(0, int(evaluation_retry_attempts))
        self._readiness_timeout = max(0.1, float(readiness_timeout))
        self._readiness_retry_backoff = max(0.1, float(readiness_retry_backoff))
        self._readiness_max_wait = max(self._readiness_timeout, float(readiness_max_wait))
        self._readiness_cache_ttl = max(0.0, float(readiness_cache_ttl))
        self._ready_until = 0.0

    async def aclose(self) -> None:
        """Close the underlying HTTP client if it was created."""

        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        self._base_url_resolver = resolver

    async def _refresh_base_url(self, *, force: bool = False) -> None:
        if self._base_url_resolver is None:
            return
        async with self._base_url_lock:
            try:
                resolved = await self._resolve_base_url(force=force)
            except Exception:
                return
            if not resolved:
                return
            normalized = self.normalize_base_url(resolved)
            if not normalized or normalized == self._base_url:
                return
            self._base_url = normalized
            if self._client is not None:
                await self._client.aclose()
                self._client = None

    async def _resolve_base_url(self, *, force: bool = False) -> str | None:
        resolver = self._base_url_resolver
        if resolver is None:
            return None
        if force:
            owner = getattr(resolver, "__self__", None)
            refresh = getattr(owner, "refresh", None) if owner is not None else None
            if callable(refresh):
                try:
                    refreshed = await refresh(force=True)
                except TypeError:
                    refreshed = await refresh()
                if isinstance(refreshed, str):
                    return refreshed
                if refreshed is not None:
                    return str(refreshed)
                current = getattr(owner, "current", None)
                if callable(current):
                    existing = current()
                    if isinstance(existing, str):
                        return existing
                    if existing is not None:
                        return str(existing)
        return await resolver()

    async def list_rules(self) -> RiskRuleListResponse:
        payload = await self._request("GET", "/risk/rules")
        normalized = self._normalise_rule_collection(payload)
        return RiskRuleListResponse.model_validate(normalized)

    async def get_rule(self, id: str) -> RiskRuleResponse:
        payload = await self._request("GET", f"/risk/rules/{id}")
        normalized = self._normalise_rule_envelope(payload)
        return RiskRuleResponse.model_validate(normalized)

    async def create_rule(
        self, rule: RiskRuleCreatePayload | RiskRulePayload
    ) -> RiskRuleResponse:
        payload = await self._request(
            "POST",
            "/risk/rules",
            json=rule.model_dump(mode="json", exclude_none=True),
        )
        normalized = self._normalise_rule_envelope(payload)
        return RiskRuleResponse.model_validate(normalized)

    async def update_rule(self, id: str, rule: RiskRulePayload) -> RiskRuleResponse:
        payload = await self._request(
            "PUT",
            f"/risk/rules/{id}",
            json=rule.model_dump(mode="json", exclude_none=True),
        )
        normalized = self._normalise_rule_envelope(payload)
        return RiskRuleResponse.model_validate(normalized)

    async def delete_rule(self, id: str) -> None:
        await self._request("DELETE", f"/risk/rules/{id}")

    async def evaluate_order(
        self, payload: OrderEvaluationRequest
    ) -> OrderEvaluationResponse:
        response = await self._request(
            "POST",
            "/risk/evaluate/order",
            json=payload.model_dump(mode="json", by_alias=True, exclude_none=True),
            retry_attempts=self._evaluation_retry_attempts,
        )
        normalised = self._normalise_events_envelope(response, key="events")
        return OrderEvaluationResponse.model_validate(normalised)

    async def register_spec_runtime(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        return await self._request(
            "POST",
            "/risk/spec-runtime/register",
            json=dict(payload),
            retry_attempts=self._evaluation_retry_attempts,
        )

    async def reload_spec_runtime(self, symbols: Sequence[str]) -> Mapping[str, Any]:
        return await self._request(
            "POST",
            "/risk/spec-runtime/reload",
            json={"symbols": [str(symbol).strip().upper() for symbol in symbols if str(symbol).strip()]},
            retry_attempts=self._evaluation_retry_attempts,
        )

    async def unregister_spec_runtime(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        return await self._request(
            "POST",
            "/risk/spec-runtime/unregister",
            json=dict(payload),
            retry_attempts=self._evaluation_retry_attempts,
        )

    async def evaluate_pre_entry(
        self, payload: PreEntryEvaluationRequest
    ) -> PreEntryEvaluationResponse:
        response = await self._request(
            "POST",
            "/risk/pre-entry/evaluate",
            json=payload.model_dump(mode="json", by_alias=True, exclude_none=True),
            retry_attempts=self._evaluation_retry_attempts,
        )
        return PreEntryEvaluationResponse.model_validate(response)

    async def evaluate_position(
        self, payload: PositionEvaluationRequest
    ) -> PositionEvaluationResponse:
        response = await self._request(
            "POST",
            "/risk/evaluate/position",
            json=payload.model_dump(mode="json"),
            retry_attempts=self._evaluation_retry_attempts,
        )
        normalised = self._normalise_events_envelope(response, key="events")
        return PositionEvaluationResponse.model_validate(normalised)

    async def evaluate_strategy_signals(
        self, payload: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """Evaluate a strategy signal batch through the canonical risk service."""

        response = await self._request(
            "POST",
            "/risk/evaluate/strategy-signals",
            json=dict(payload),
            retry_attempts=self._evaluation_retry_attempts,
        )
        if not isinstance(response, Mapping):
            raise RiskServiceResponseError(
                502, "Risk service returned an invalid strategy signals evaluation"
            )
        return response

    async def get_spec_summary(
        self,
        *,
        symbol: str | None = None,
    ) -> RiskSpecSummaryResponse:
        params: dict[str, object] | None = None
        if symbol:
            params = {"symbol": symbol}
        payload = await self._request("GET", "/risk/spec-summary", params=params)
        if not isinstance(payload, Mapping):
            raise RiskServiceResponseError(502, "Risk service returned an unexpected Spec summary payload")
        return RiskSpecSummaryResponse.model_validate(payload)

    async def get_spec_counts(self) -> Mapping[str, Any]:
        payload = await self._request("GET", "/risk/spec-counts")
        if not isinstance(payload, Mapping):
            raise RiskServiceResponseError(502, "Risk service returned invalid Spec counts")
        return payload

    async def list_events(self, *, limit: int | None = None) -> RiskEventsResponse:
        params = {"limit": limit} if limit is not None else None
        payload = await self._request("GET", "/risk/events", params=params)
        normalised = self._normalise_events_envelope(payload)
        return RiskEventsResponse.model_validate(normalised)

    async def list_rule_events(
        self,
        id: str,
        *,
        limit: int | None = None,
        action: str | None = None,
    ) -> RiskEventsResponse:
        params: dict[str, object] = {}
        if limit is not None:
            params["limit"] = limit
        if action is not None:
            params["action"] = action
        payload = await self._request(
            "GET",
            f"/risk/rules/{id}/events",
            params=params or None,
        )
        normalised = self._normalise_events_envelope(payload)
        return RiskEventsResponse.model_validate(normalised)

    async def metrics_summary(self) -> RiskPerformanceSummary:
        payload = await self._request("GET", "/risk/metrics")
        normalised = self._normalise_metrics_payload(payload)
        return RiskPerformanceSummary.model_validate(normalised)

    async def exit_summary(
        self,
        *,
        symbol: str | None = None,
        limit: int | None = None,
        include_details: bool = False,
    ) -> ExitSummaryResponse:
        params: dict[str, object] = {}
        if symbol:
            params["symbol"] = symbol
        if limit is not None:
            params["limit"] = limit
        if include_details:
            params["include_details"] = "true"
        payload = await self._request("GET", "/risk/exit/summary", params=params or None)
        return ExitSummaryResponse.model_validate(payload or {})

    async def exit_page_overview(
        self,
        *,
        start: str | None = None,
        end: str | None = None,
    ) -> Mapping[str, Any]:
        params = {
            key: value
            for key, value in {"start": start, "end": end}.items()
            if value is not None
        }
        payload = await self._request(
            "GET",
            "/risk/exit/page-overview",
            params=params or None,
        )
        if not isinstance(payload, Mapping):
            raise RiskServiceResponseError(502, "Risk service returned an invalid Exit overview")
        return payload

    async def list_exit_logs(
        self,
        *,
        page: int,
        page_size: int,
        start: str | None = None,
        end: str | None = None,
    ) -> Mapping[str, Any]:
        params: dict[str, object] = {"page": page, "page_size": page_size}
        if start is not None:
            params["start"] = start
        if end is not None:
            params["end"] = end
        payload = await self._request("GET", "/risk/exit/logs", params=params)
        if not isinstance(payload, Mapping):
            raise RiskServiceResponseError(502, "Risk service returned an invalid Exit log page")
        return payload

    async def exit_simulation_overview(self) -> Mapping[str, Any]:
        payload = await self._request("GET", "/risk/exit/simulation-overview")
        if not isinstance(payload, Mapping):
            raise RiskServiceResponseError(502, "Risk service returned an invalid simulation overview")
        return payload

    async def list_exit_intents(
        self,
        *,
        symbol: str | None = None,
        limit: int | None = None,
    ) -> Sequence[ExitIntentRecord]:
        params: dict[str, object] = {}
        if symbol:
            params["symbol"] = symbol
        if limit is not None:
            params["limit"] = limit
        payload = await self._request("GET", "/risk/exit/intents", params=params or None)
        if not isinstance(payload, Mapping):
            return ()
        items = payload.get("items")
        if not isinstance(items, Sequence):
            return ()
        return tuple(
            ExitIntentRecord.model_validate(item) for item in items if isinstance(item, Mapping)
        )

    async def create_exit_intent(self, payload: ExitIntentPayload) -> ExitIntentRecord:
        data = await self._request(
            "POST",
            "/risk/exit/intents",
            json=payload.model_dump(mode="json", exclude_none=True),
        )
        return ExitIntentRecord.model_validate(data or {})

    async def upsert_exit_settings(self, payload: ExitSettingsPayload) -> Mapping[str, Any]:
        data = await self._request(
            "POST",
            "/risk/exit/settings",
            json=payload.model_dump(mode="json", exclude_none=True),
            timeout=max(self._timeout, self._EXIT_SETTINGS_TIMEOUT_SECONDS),
        )
        return data or {}

    async def activate_exit_rule(self, rule_id: str) -> Mapping[str, Any]:
        payload = await self._request("POST", f"/risk/exit/rules/{rule_id}/activate")
        if isinstance(payload, Mapping):
            return dict(payload)
        return {}

    async def list_exit_templates(self) -> Sequence[ExitTemplateRecord]:
        payload = await self._request("GET", "/risk/exit/templates")
        if not isinstance(payload, Mapping):
            return ()
        items = payload.get("items")
        if not isinstance(items, Sequence):
            return ()
        return tuple(
            ExitTemplateRecord.model_validate(item)
            for item in items
            if isinstance(item, Mapping)
        )

    async def upsert_exit_template(
        self, payload: ExitTemplatePayload
    ) -> ExitTemplateRecord | None:
        data = await self._request(
            "POST",
            "/risk/exit/templates",
            json=payload.model_dump(mode="json", exclude_none=True),
        )
        if not isinstance(data, Mapping):
            return None
        item = data.get("item")
        if not isinstance(item, Mapping):
            return None
        return ExitTemplateRecord.model_validate(item)

    async def delete_exit_template(self, template_id: str) -> Mapping[str, Any]:
        payload = await self._request("DELETE", f"/risk/exit/templates/{template_id}")
        return dict(payload) if isinstance(payload, Mapping) else {}

    async def get_global_settings(self, broker_account_id: str) -> GlobalRiskSettingsResponse:
        payload = await self._request("GET", "/risk/global-settings", params={"broker_account_id": broker_account_id})
        return GlobalRiskSettingsResponse.model_validate(payload or {"settings": {}})

    async def update_global_settings(
        self, broker_account_id: str, payload: GlobalRiskSettingsPayload
    ) -> GlobalRiskSettingsResponse:
        response = await self._request(
            "POST",
            "/risk/global-settings",
            params={"broker_account_id": broker_account_id},
            json=payload.model_dump(mode="json", exclude_none=True),
        )
        return GlobalRiskSettingsResponse.model_validate(response or {"settings": {}})

    async def update_position_exit_level(
        self, broker_account_id: str, payload: PositionExitLevelUpdate,
    ) -> Mapping[str, Any]:
        return await self._request(
            "PUT", "/risk/exit/position-level",
            params={"broker_account_id": broker_account_id}, json=payload.model_dump(mode="json"),
        )

    async def update_copilot_trail(
        self, broker_account_id: str, payload: CopilotTrailUpdate,
    ) -> Mapping[str, Any]:
        return await self._request(
            "PUT", "/risk/exit/copilot-trail",
            params={"broker_account_id": broker_account_id},
            json=payload.model_dump(mode="json"), retry_attempts=0,
        )

    async def update_manual_position_trail(
        self, broker_account_id: str, payload: PositionTrailUpdate,
    ) -> Mapping[str, Any]:
        return await self._request(
            "PUT", "/risk/exit/manual-trail",
            params={"broker_account_id": broker_account_id},
            json=payload.model_dump(mode="json"), retry_attempts=0,
        )

    async def get_global_status(self, broker_account_id: str) -> GlobalRiskStatusResponse:
        payload = await self._request("GET", "/risk/global-status", params={"broker_account_id": broker_account_id})
        return GlobalRiskStatusResponse.model_validate(payload or {})

    async def clear_global_halt(self, broker_account_id: str, *, expected_scope_hash: str | None = None,
                                reset_request_id: str | None = None, expected_halt_state_hash: str | None = None) -> GlobalRiskHaltClearResponse:
        params = {"broker_account_id": broker_account_id}
        if expected_scope_hash is not None:
            params["expected_scope_hash"] = expected_scope_hash
        if reset_request_id is not None:
            params["reset_request_id"] = reset_request_id
        if expected_halt_state_hash is not None:
            params["expected_halt_state_hash"] = expected_halt_state_hash
        # An unknown response must not silently clear a later, genuine risk event.
        payload = await self._request("POST", "/risk/global-halt/clear", params=params, retry_attempts=0)
        return GlobalRiskHaltClearResponse.model_validate(payload or {"cleared": False})

    async def acknowledge_legacy_global_halt(
        self, broker_account_id: str, *, expected_scope_hash: str,
        acknowledge_legacy_identity_unverified: bool,
    ) -> GlobalRiskHaltClearResponse:
        if acknowledge_legacy_identity_unverified is not True or not expected_scope_hash.strip():
            raise ValueError("Explicit legacy acknowledgement and diagnosed scope are required")
        payload = await self._request(
            "POST", "/risk/global-halt/acknowledge-legacy",
            params={"broker_account_id": broker_account_id,
                    "acknowledge_legacy_identity_unverified": "true",
                    "expected_scope_hash": expected_scope_hash},
            retry_attempts=0,
        )
        return GlobalRiskHaltClearResponse.model_validate(payload or {"cleared": False})

    async def get_global_halt_diagnostics(self, broker_account_id: str) -> GlobalRiskHaltDiagnosticsResponse:
        # The account-scoped read supplies its own authoritative response.
        # A short, separate health probe can time out while this read succeeds.
        payload = await self._request(
            "GET", "/risk/global-halt/diagnostics",
            params={"broker_account_id": broker_account_id}, check_readiness=False,
        )
        return GlobalRiskHaltDiagnosticsResponse.model_validate(payload or {})

    async def is_ready(self) -> bool:
        try:
            payload = await self._request("GET", "/healthz")
        except RiskServiceError:
            return False
        if not isinstance(payload, Mapping):
            return False
        status = str(payload.get("status") or "").strip().lower()
        return status in {"ok", "ready", "healthy", "up", "degraded"}

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self._transport,
            )
        return self._client

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        retry_attempts: int | None = None,
        timeout: float | None = None,
        check_readiness: bool = True,
    ) -> Mapping[str, Any] | None:
        await self._refresh_base_url(force=False)
        normalized_method = method.upper().strip()
        if retry_attempts is not None:
            effective_retries = max(0, int(retry_attempts))
        elif normalized_method in {"GET", "HEAD", "OPTIONS"}:
            effective_retries = self._retry_attempts
        else:
            effective_retries = 0
        if check_readiness:
            await self._wait_until_ready()
        request_headers: dict[str, str] = {}
        request_id = self._request_id_manager.get_request_id()
        if request_id:
            request_headers["X-Request-ID"] = request_id
        try:
            response = await request_with_retry(
                send_request=lambda: self._send_request(
                    method=method,
                    path=path,
                    params=params,
                    json=json,
                    headers=request_headers or None,
                    timeout=timeout,
                ),
                refresh_base_url=lambda: self._refresh_base_url(force=True),
                retry_attempts=effective_retries,
                retry_backoff=self._retry_backoff,
                retry_max_backoff=self._retry_max_backoff,
            )
        except httpx.RequestError as exc:
            raise RiskServiceUnavailable("Risk service request failed") from exc

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            raise RiskServiceResponseError(response.status_code, detail)

        if response.status_code == 204 or not response.content:
            return None

        try:
            data = response.json()
        except ValueError as exc:
            raise RiskServiceResponseError(
                response.status_code,
                "Risk service returned invalid JSON",
            ) from exc

        if not isinstance(data, Mapping):
            raise RiskServiceResponseError(
                response.status_code,
                "Risk service returned an unexpected payload",
            )

        return data

    async def _wait_until_ready(self) -> None:
        self._ready_until = await await_service_readiness(
            ready_until=self._ready_until,
            refresh_base_url=lambda: self._refresh_base_url(force=True),
            probe_ready=self._probe_ready,
            readiness_max_wait=self._readiness_max_wait,
            readiness_retry_backoff=self._readiness_retry_backoff,
            readiness_cache_ttl=self._readiness_cache_ttl,
            unavailable_error_factory=lambda: RiskServiceUnavailable("Risk service is not ready"),
        )

    async def _send_request(
        self,
        *,
        method: str,
        path: str,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        client = await self._ensure_client()
        return await client.request(
            method,
            path,
            params=params,
            json=json,
            headers=headers,
            timeout=timeout,
        )

    async def _probe_ready(self) -> bool:
        if not self._base_url:
            return False
        timeout_value = self._readiness_timeout
        timeout = httpx.Timeout(
            connect=timeout_value,
            read=timeout_value,
            write=timeout_value,
            pool=timeout_value,
        )
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                timeout=timeout,
                transport=self._transport,
            ) as probe:
                response = await probe.get("/healthz")
        except Exception as exc:
            # Do not log exception text/URLs: transport errors can contain
            # credentials or account-scoped query parameters. Keep enough
            # evidence to distinguish a timeout from connection/startup failure.
            LOGGER.warning(
                "Risk readiness probe failed",
                extra={"event": "risk.readiness.probe_failed",
                       "reason": "transport_error" if isinstance(exc, httpx.RequestError) else "probe_error",
                       "error_type": type(exc).__name__},
            )
            return False
        if response.status_code >= 500:
            LOGGER.warning(
                "Risk readiness probe rejected by upstream",
                extra={"event": "risk.readiness.probe_failed", "reason": "http_error",
                       "status_code": response.status_code},
            )
            return False
        try:
            payload = response.json()
        except ValueError:
            return response.status_code < 500
        if not isinstance(payload, Mapping):
            return response.status_code < 500
        status = str(payload.get("status") or "").strip().lower()
        if not status:
            return response.status_code < 500
        if status in {"ok", "ready", "healthy", "up", "degraded"}:
            return True
        if status in {"down", "error", "unavailable", "failed", "critical"}:
            LOGGER.warning(
                "Risk readiness probe reported unavailable",
                extra={"event": "risk.readiness.probe_failed", "reason": "unavailable_status",
                       "health_status": status},
            )
            return False
        return response.status_code < 500

    @staticmethod
    def normalize_base_url(base_url: str) -> str:
        normalized = base_url.rstrip("/")
        return normalized or "/"

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str | None:
        try:
            payload = response.json()
        except ValueError:
            return response.text or None
        if isinstance(payload, Mapping):
            detail = payload.get("detail")
            if isinstance(detail, str):
                return detail
        return response.text or None

    def _normalise_rule_collection(
        self, payload: Mapping[str, Any] | None
    ) -> Mapping[str, Any]:
        if not payload:
            return {"items": ()}
        items = payload.get("items")
        result: MutableMapping[str, Any] = dict(payload)
        if not isinstance(items, Sequence):
            result["items"] = ()
            return result
        normalised_items = [
            self._normalise_rule_mapping(item) for item in items if isinstance(item, Mapping)
        ]
        result["items"] = normalised_items
        return result

    def _normalise_rule_envelope(
        self, payload: Mapping[str, Any] | None
    ) -> Mapping[str, Any]:
        if not payload:
            return {"rule": {}}
        result: MutableMapping[str, Any] = dict(payload)
        rule_payload = payload.get("rule")
        if not isinstance(rule_payload, Mapping):
            result["rule"] = {}
            return result
        result["rule"] = self._normalise_rule_mapping(rule_payload)
        return result

    def _normalise_rule_mapping(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        if self._normalizer is None:
            rule = dict(payload)
            legacy_id = rule.pop("rule_id", None)
            if "id" not in rule and legacy_id is not None:
                rule["id"] = legacy_id
            return rule
        rule: MutableMapping[str, Any] = dict(payload)
        legacy_id = rule.pop("rule_id", None)
        if "id" not in rule and legacy_id is not None:
            rule["id"] = legacy_id
        existing_scale = rule.get("price_scale")
        existing_source = rule.get("price_scale_source")
        try:
            numeric_scale = float(existing_scale) if existing_scale is not None else None
        except (TypeError, ValueError):
            numeric_scale = None
        if numeric_scale is not None and numeric_scale > 0:
            rule["price_scale"] = numeric_scale
            rule["price_scale_source"] = existing_source or "payload.price_scale"
            return rule
        symbol = rule.get("symbol")
        sec_type = rule.get("sec_type")
        metadata = rule.get("metadata") if isinstance(rule.get("metadata"), Mapping) else None
        context = self._normalizer.resolve(symbol, sec_type, metadata)

        def _apply(value: Any) -> float | None:
            if value is None:
                return None
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                return value  # type: ignore[return-value]
            normalised = context.apply(numeric)
            if normalised is None:
                return numeric
            return normalised

        for field in ("stop_loss_price", "take_profit_price", "stop_loss_offset", "take_profit_offset"):
            rule[field] = _apply(rule.get(field))

        loss_limit = rule.get("loss_limit")
        if isinstance(loss_limit, Mapping):
            loss_dict: MutableMapping[str, Any] = dict(loss_limit)
            loss_dict["max_unrealized"] = _apply(loss_limit.get("max_unrealized"))
            rule["loss_limit"] = loss_dict

        trailing_stop = rule.get("trailing_stop")
        if isinstance(trailing_stop, Mapping):
            trailing_dict: MutableMapping[str, Any] = dict(trailing_stop)
            trailing_dict["price_distance"] = _apply(trailing_stop.get("price_distance"))
            rule["trailing_stop"] = trailing_dict

        rule["price_scale"] = context.scale
        rule["price_scale_source"] = context.source
        return rule

    def _normalise_events_envelope(
        self, payload: Mapping[str, Any] | None, *, key: str = "items"
    ) -> Mapping[str, Any]:
        if not payload:
            return {key: ()}
        result: MutableMapping[str, Any] = dict(payload)
        items = payload.get(key)
        if not isinstance(items, Sequence):
            result[key] = ()
            return result
        result[key] = [
            self._normalise_event_mapping(item) for item in items if isinstance(item, Mapping)
        ]
        return result

    def _normalise_event_mapping(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        event = dict(payload)
        legacy_rule_id = event.pop("rule_id", None)
        if "id" not in event and legacy_rule_id is not None:
            event["id"] = legacy_rule_id
        return event

    def _normalise_metrics_payload(
        self, payload: Mapping[str, Any] | None
    ) -> Mapping[str, Any]:
        if not payload:
            return {}
        result: MutableMapping[str, Any] = dict(payload)
        rules_payload = payload.get("rules")
        if isinstance(rules_payload, Mapping):
            normalised_rules: MutableMapping[str, Mapping[str, Any]] = {}
            for key, value in rules_payload.items():
                if not isinstance(value, Mapping):
                    continue
                entry = dict(value)
                entry.setdefault("id", key)
                normalised_rules[str(key)] = entry
            result["rules"] = normalised_rules
        return result


