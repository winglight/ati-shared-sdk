"""Database-backed orchestration for the Simulation service."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import uuid4

from ati_shared_sdk.common.simulation_model import estimate_asset_execution

from .config import SimulationServiceSettings
from .repository import SimulationRepository
from .schemas import (
    SimEstimateRequest,
    SimRunDetailResponse,
    SimEstimateResponse,
    SimRunCreateRequest,
    SimRunResultResponse,
    SimRunStatusResponse,
    SimTemplatePayload,
)

__all__ = ["SimulationService"]


class SimulationService:
    """Provide deterministic simulation estimates backed by persistent storage."""

    def __init__(
        self,
        settings: SimulationServiceSettings | None = None,
        repository: SimulationRepository | None = None,
    ) -> None:
        self.settings = settings or SimulationServiceSettings()
        if repository is None:
            raise RuntimeError("SimulationService requires a database-backed repository")
        self._repository = repository
        self._calibration_profile_cache: dict[tuple[str, str, str, str, int, int], dict[str, Any]] = {}

    async def estimate(self, payload: SimEstimateRequest) -> SimEstimateResponse:
        return await self._estimate_with_priority(payload, priority=0)

    async def create_run(self, payload: SimRunCreateRequest) -> SimRunStatusResponse:
        result = await self._estimate_with_priority(
            payload.request,
            priority=payload.priority or 0,
        )
        status = await self._repository.get_run(result.sim_run_id)
        if status is None:
            raise RuntimeError("Simulation run was not persisted")
        return status

    async def _estimate_with_priority(
        self,
        payload: SimEstimateRequest,
        *,
        priority: int,
    ) -> SimEstimateResponse:
        now = datetime.now(timezone.utc)
        sim_run_id = f"sr_{uuid4().hex[:12]}"
        exec_plan_id = f"ep_{uuid4().hex[:12]}"
        payoff_spec = dict(payload.payoff_spec)
        if "calibrationProfile" not in payoff_spec and "calibration_profile" not in payoff_spec:
            min_samples = int(payoff_spec.get("calibrationMinSamples") or payoff_spec.get("calibration_min_samples") or 20)
            payoff_spec["calibrationProfile"] = await self._calibration_profile(
                correlation_id=payload.correlation_id,
                trade_candidate=payload.trade_candidate,
                min_samples=max(1, min_samples),
                limit=500,
            )
        estimate = estimate_asset_execution(
            trade_candidate=payload.trade_candidate,
            payoff_spec=payoff_spec,
            timeout_ms=payload.timeout_ms,
            default_timeout_ms=self.settings.default_timeout_ms,
            evaluated_at=now,
        )
        result = SimEstimateResponse(
            status="ok",
            sim_run_id=sim_run_id,
            cache_hit=False,
            summary=estimate.summary,
            recommendations=estimate.recommendations,
            diagnostics=estimate.diagnostics,
            exec_plan_id=exec_plan_id,
        )
        await self._repository.create_completed_run(
            request=payload,
            result=result,
            priority=priority,
        )
        return result

    async def _calibration_profile(
        self,
        *,
        correlation_id: str,
        trade_candidate: Mapping[str, Any],
        min_samples: int,
        limit: int,
    ) -> dict[str, Any]:
        key = (
            str(correlation_id or "").strip(),
            str(trade_candidate.get("symbol") or "").strip().upper(),
            str(trade_candidate.get("strategy_id") or trade_candidate.get("strategy") or "").strip(),
            str(trade_candidate.get("order_type") or "").strip().upper(),
            min_samples,
            limit,
        )
        cached = self._calibration_profile_cache.get(key)
        if cached is not None:
            return dict(cached)
        profile = await self._repository.build_execution_calibration_profile(
            trade_candidate=trade_candidate,
            min_samples=min_samples,
            limit=limit,
        )
        self._calibration_profile_cache[key] = dict(profile)
        return dict(profile)

    async def get_run(self, sim_run_id: str) -> SimRunStatusResponse | None:
        return await self._repository.get_run(sim_run_id)

    async def list_runs(
        self,
        *,
        limit: int = 20,
        sim_run_id: str | None = None,
        decision_trace_id: str | None = None,
        status: str | None = None,
        symbol: str | None = None,
        strategy_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> list[SimRunStatusResponse]:
        return await self._repository.list_runs(
            limit=limit,
            sim_run_id=sim_run_id,
            decision_trace_id=decision_trace_id,
            status=status,
            symbol=symbol,
            strategy_id=strategy_id,
            created_from=created_from,
            created_to=created_to,
        )

    async def list_run_details(
        self,
        *,
        limit: int = 20,
        sim_run_id: str | None = None,
        decision_trace_id: str | None = None,
        status: str | None = None,
        symbol: str | None = None,
        strategy_id: str | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
    ) -> list[SimRunDetailResponse]:
        return await self._repository.list_run_details(
            limit=limit,
            sim_run_id=sim_run_id,
            decision_trace_id=decision_trace_id,
            status=status,
            symbol=symbol,
            strategy_id=strategy_id,
            created_from=created_from,
            created_to=created_to,
        )

    async def get_run_result(self, sim_run_id: str) -> SimRunResultResponse | None:
        return await self._repository.get_run_result(sim_run_id)

    async def cancel_run(self, sim_run_id: str) -> SimRunStatusResponse | None:
        return await self._repository.cancel_run(sim_run_id)

    async def list_templates(self) -> list[SimTemplatePayload]:
        return await self._repository.list_templates()

    async def upsert_template(self, payload: SimTemplatePayload) -> SimTemplatePayload:
        return await self._repository.upsert_template(payload)

    async def delete_template(self, template_id: str) -> bool:
        return await self._repository.delete_template(template_id)
