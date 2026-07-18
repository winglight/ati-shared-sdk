"""Pydantic schemas for the Simulation service."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Mapping

from pydantic import BaseModel, Field

from ati_shared_sdk.common.monte_carlo.schemas import MonteCarloAnalysisConfig, MonteCarloInputSet, MonteCarloReport

__all__ = [
    "LocalMonteCarloAnalysisRequest",
    "SimEstimateRequest",
    "SimEstimateResponse",
    "SimRunCreateRequest",
    "SimRunStatusResponse",
    "SimRunDetailResponse",
    "SimRunResultResponse",
    "SimTemplatePayload",
]


class LocalMonteCarloAnalysisRequest(BaseModel):
    analysisId: str | None = None
    inputSet: MonteCarloInputSet
    config: MonteCarloAnalysisConfig = Field(default_factory=MonteCarloAnalysisConfig)


class SimEstimateRequest(BaseModel):
    correlation_id: str
    decision_trace_id: str | None = None
    run_mode: Literal["sync", "async"] = "sync"
    timeout_ms: int | None = Field(default=None, ge=1)
    budget: Mapping[str, Any] = Field(default_factory=dict)
    model_versions: Mapping[str, str] = Field(default_factory=dict)
    trade_candidate: Mapping[str, Any] = Field(default_factory=dict)
    payoff_spec: Mapping[str, Any] = Field(default_factory=dict)


class SimEstimateResponse(BaseModel):
    status: Literal["ok", "timeout", "degraded"]
    sim_run_id: str
    cache_hit: bool = False
    summary: Mapping[str, Any]
    recommendations: Mapping[str, Any]
    diagnostics: Mapping[str, Any]
    exec_plan_id: str | None = None


class SimRunCreateRequest(BaseModel):
    request: SimEstimateRequest
    priority: int | None = Field(default=0, ge=0)


class SimRunStatusResponse(BaseModel):
    sim_run_id: str
    status: Literal["queued", "running", "completed", "cancelled", "failed"]
    created_at: datetime
    updated_at: datetime


class SimRunDetailResponse(BaseModel):
    sim_run_id: str
    status: str
    created_at: datetime
    updated_at: datetime
    decision_trace_id: str | None = None
    exec_plan_id: str | None = None
    trade_candidate: Mapping[str, Any] = Field(default_factory=dict)
    result: SimEstimateResponse | None = None


class SimRunResultResponse(BaseModel):
    sim_run_id: str
    status: Literal["completed", "cancelled", "failed"]
    result: SimEstimateResponse | None = None


class SimTemplatePayload(BaseModel):
    template_id: str
    name: str
    enabled: bool = True
    config: Mapping[str, Any] = Field(default_factory=dict)
