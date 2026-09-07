from __future__ import annotations

import asyncio

import httpx

from ati_shared_sdk.common.execution_backend import (
    CallbackExecutionBackend,
    ExecutionHandle,
    ExecutionLocation,
    ExecutionState,
    ExecutionSubmission,
    OrchestratorExecutionBackend,
    PlacementDecision,
    ShadowPlacementBackend,
)


def _submission() -> ExecutionSubmission:
    return ExecutionSubmission(
        upstreamService="strategy-studio",
        upstreamTaskRef="backtest:one",
        workloadKind="BACKTEST",
        imageTemplateId="ati-core",
        command=["run", "backtest:one"],
        requiredCapabilities={"ati-core", "cpu"},
    )


def test_shadow_placement_never_submits_to_shadow() -> None:
    calls = {"primary_submit": 0, "shadow_submit": 0, "shadow_dry_run": 0}

    async def primary_submit(request: ExecutionSubmission) -> ExecutionHandle:
        calls["primary_submit"] += 1
        return ExecutionHandle(
            backend="legacy",
            executionId="legacy-1",
            upstreamTaskRef=request.upstream_task_ref,
            state=ExecutionState.QUEUED,
        )

    async def shadow_submit(request: ExecutionSubmission) -> ExecutionHandle:
        calls["shadow_submit"] += 1
        return ExecutionHandle(
            backend="orchestrator",
            executionId="forbidden",
            upstreamTaskRef=request.upstream_task_ref,
            state=ExecutionState.QUEUED,
        )

    async def get(execution_id: str) -> ExecutionHandle:
        return ExecutionHandle(
            backend="test",
            executionId=execution_id,
            upstreamTaskRef="backtest:one",
            state=ExecutionState.RUNNING,
        )

    async def cancel(execution_id: str) -> ExecutionHandle:
        return ExecutionHandle(
            backend="test",
            executionId=execution_id,
            upstreamTaskRef="backtest:one",
            state=ExecutionState.CANCELLED,
        )

    async def primary_dry_run(_: ExecutionSubmission) -> PlacementDecision:
        return PlacementDecision(accepted=True, location=ExecutionLocation.LOCAL)

    async def shadow_dry_run(_: ExecutionSubmission) -> PlacementDecision:
        calls["shadow_dry_run"] += 1
        return PlacementDecision(
            accepted=True,
            location=ExecutionLocation.NETWORK,
            workerId="worker-2",
        )

    primary = CallbackExecutionBackend(
        submit=primary_submit,
        get=get,
        cancel=cancel,
        dry_run=primary_dry_run,
    )
    shadow = CallbackExecutionBackend(
        submit=shadow_submit,
        get=get,
        cancel=cancel,
        dry_run=shadow_dry_run,
    )
    backend = ShadowPlacementBackend(primary=primary, shadow=shadow)

    result = asyncio.run(backend.submit(_submission()))

    assert result.execution_id == "legacy-1"
    assert calls == {"primary_submit": 1, "shadow_submit": 0, "shadow_dry_run": 1}


def test_execution_submission_contains_no_business_domain_foreign_keys() -> None:
    fields = set(ExecutionSubmission.model_fields)
    assert not fields.intersection(
        {"model_strategy_id", "audit_project_id", "backtest_id", "simulation_id"}
    )


def test_orchestrator_adapter_maps_contract_and_waiting_state() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/placements:dry-run":
            return httpx.Response(
                200,
                json={
                    "placement": {
                        "accepted": True,
                        "location": "LOCAL",
                        "workerId": "worker-1",
                        "reasons": [],
                    }
                },
            )
        return httpx.Response(
            201,
            json={
                "task": {
                    "taskId": "task-1",
                    "state": "WAITING_FOR_EXECUTOR",
                    "spec": {"upstreamTaskRef": "backtest:one"},
                }
            },
        )

    async def run() -> tuple[ExecutionHandle, PlacementDecision]:
        async with httpx.AsyncClient(
            base_url="http://orchestrator", transport=httpx.MockTransport(handler)
        ) as client:
            backend = OrchestratorExecutionBackend("http://orchestrator", client=client)
            return await backend.submit(_submission()), await backend.dry_run(_submission())

    handle, placement = asyncio.run(run())
    assert handle.state is ExecutionState.QUEUED
    assert placement.worker_id == "worker-1"
    assert requests[0].headers["Idempotency-Key"] == "backtest:one"
    assert "modelStrategyId" not in requests[0].read().decode()


def test_orchestrator_cancel_uses_stable_idempotency_key() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "task": {
                    "taskId": "task-1",
                    "state": "CANCELLED",
                    "spec": {"upstreamTaskRef": "backtest:one"},
                }
            },
        )

    async def run() -> tuple[ExecutionHandle, ExecutionHandle]:
        async with httpx.AsyncClient(
            base_url="http://orchestrator", transport=httpx.MockTransport(handler)
        ) as client:
            backend = OrchestratorExecutionBackend("http://orchestrator", client=client)
            first = await backend.cancel("task-1")
            second = await backend.cancel("task-1")
            return first, second

    first, second = asyncio.run(run())

    assert first.state is ExecutionState.CANCELLED
    assert second.state is ExecutionState.CANCELLED
    assert [request.headers["Idempotency-Key"] for request in requests] == [
        "cancel:task-1",
        "cancel:task-1",
    ]
