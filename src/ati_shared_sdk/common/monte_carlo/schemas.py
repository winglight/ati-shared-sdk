"""Shared schemas for Monte Carlo analysis."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


MonteCarloSourceType = Literal["backtest", "backtest_batch", "studio_simulation", "local_simulation"]


class MonteCarloTrade(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    trade_id: str = Field(alias="tradeId")
    symbol: str | None = None
    side: str | None = None
    quantity: float = 1.0
    entry_time: datetime | None = Field(default=None, alias="entryTime")
    exit_time: datetime | None = Field(default=None, alias="exitTime")
    pnl: float
    mae: float | None = None
    mfe: float | None = None


class MonteCarloAnalysisConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    seed: int = 20260613
    iteration_count: int = Field(default=2000, ge=100, le=20000, alias="iterationCount")
    methods: list[str] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)
    stress: dict[str, Any] = Field(default_factory=dict)
    position_sizing: dict[str, Any] = Field(default_factory=dict, alias="positionSizing")


class MonteCarloInputSet(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    source_type: MonteCarloSourceType = Field(alias="sourceType")
    source_run_id: str = Field(alias="sourceRunId")
    workflow_id: str | None = Field(default=None, alias="workflowId")
    workflow_version: int | None = Field(default=None, alias="workflowVersion")
    initial_cash: float = Field(default=100000.0, alias="initialCash")
    ending_equity: float | None = Field(default=None, alias="endingEquity")
    current_quantity: float = Field(default=1.0, alias="currentQuantity")
    commission: float = 0.0
    tick_value: float = Field(default=1.0, alias="tickValue")
    trades: list[MonteCarloTrade] = Field(default_factory=list)
    daily_pnl: list[dict[str, Any]] = Field(default_factory=list, alias="dailyPnl")
    equity_curve: list[dict[str, Any]] = Field(default_factory=list, alias="equityCurve")
    signal_events: list[dict[str, Any]] = Field(default_factory=list, alias="signalEvents")
    risk_events: list[dict[str, Any]] = Field(default_factory=list, alias="riskEvents")
    exit_events: list[dict[str, Any]] = Field(default_factory=list, alias="exitEvents")
    order_events: list[dict[str, Any]] = Field(default_factory=list, alias="orderEvents")
    simulation_report: dict[str, Any] = Field(default_factory=dict, alias="simulationReport")
    batch_runs: list[dict[str, Any]] = Field(default_factory=list, alias="batchRuns")
    metadata: dict[str, Any] = Field(default_factory=dict)


class MonteCarloReport(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")

    analysis_id: str = Field(alias="analysisId")
    source: dict[str, Any]
    config: dict[str, Any]
    verdict: str
    reliability_score: float = Field(alias="reliabilityScore")
    sample_quality: dict[str, Any] = Field(alias="sampleQuality")
    reliability: dict[str, Any] = Field(default_factory=dict)
    drawdown: dict[str, Any] = Field(default_factory=dict)
    risk_of_ruin: dict[str, Any] = Field(default_factory=dict, alias="riskOfRuin")
    cost_stress: dict[str, Any] = Field(default_factory=dict, alias="costStress")
    overfit: dict[str, Any] = Field(default_factory=dict)
    recommendations: list[dict[str, Any]] = Field(default_factory=list)
    compare_metrics: dict[str, Any] = Field(default_factory=dict, alias="compareMetrics")
    generated_at: datetime = Field(alias="generatedAt")
