"""Workload-neutral execution backend contract.

The contract deliberately stops at scheduling semantics. Business payloads and
result interpretation remain owned by the submitting service, which lets Studio
backtests, simulations, and ML jobs share placement without sharing domain code.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Any, Protocol

import httpx

from pydantic import BaseModel, ConfigDict, Field, model_serializer


class ExecutionContract(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class ExecutionState(StrEnum):
    QUEUED = "QUEUED"
    ASSIGNED = "ASSIGNED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ExecutionLocation(StrEnum):
    LOCAL = "LOCAL"
    NETWORK = "NETWORK"
    CLOUD = "CLOUD"


class ExecutionSubmission(ExecutionContract):
    upstream_service: str = Field(alias="upstreamService", min_length=1, max_length=191)
    upstream_task_ref: str = Field(alias="upstreamTaskRef", min_length=1, max_length=191)
    workload_kind: str = Field(alias="workloadKind", min_length=1, max_length=128)
    input_artifacts: list[dict[str, Any]] = Field(default_factory=list, alias="inputArtifacts")
    output_contract: dict[str, Any] = Field(default_factory=dict, alias="outputContract")
    required_capabilities: set[str] = Field(default_factory=set, alias="requiredCapabilities")
    preferred_locations: list[ExecutionLocation] = Field(
        default_factory=list, alias="preferredLocations"
    )
    allowed_locations: list[ExecutionLocation] | None = Field(default=None, min_length=1, alias="allowedLocations")
    allowed_worker_ids: set[str] | None = Field(default=None, min_length=1, alias="allowedWorkerIds")
    execution_scope: dict[str, str] | None = Field(default=None, alias="executionScope")
    image_template_id: str = Field(alias="imageTemplateId", min_length=1, max_length=191)
    command: list[str] = Field(min_length=1)
    environment_refs: list[str] = Field(default_factory=list, alias="environmentRefs")
    priority: int = Field(default=100, ge=0, le=1000)
    max_attempts: int = Field(default=1, alias="maxAttempts", ge=1, le=20)


    @model_serializer(mode="wrap")
    def serialize_placement(self, handler, info):
        # Preserve existing submission hashes when no hard placement is supplied.
        payload = handler(self)
        for name, alias in (("allowed_locations", "allowedLocations"),
                            ("allowed_worker_ids", "allowedWorkerIds"),
                            ("execution_scope", "executionScope")):
            if getattr(self, name) is None:
                payload.pop(alias if info.by_alias else name, None)
        return payload


class ExecutionHandle(ExecutionContract):
    backend: str
    execution_id: str = Field(alias="executionId", min_length=1)
    upstream_task_ref: str = Field(alias="upstreamTaskRef", min_length=1)
    state: ExecutionState
    attempt: int = Field(default=0, ge=0)
    assigned_worker_id: str | None = Field(default=None, alias="assignedWorkerId")
    error: dict[str, Any] | None = None


class PlacementDecision(ExecutionContract):
    accepted: bool
    location: ExecutionLocation | None = None
    worker_id: str | None = Field(default=None, alias="workerId")
    reasons: list[str] = Field(default_factory=list)


class ExecutionBackend(Protocol):
    """A duplicate-free execution backend.

    A caller chooses exactly one backend for execution. ``dry_run`` may be
    invoked on another backend for shadow placement, but it must never execute.
    """

    async def submit(self, request: ExecutionSubmission) -> ExecutionHandle: ...

    async def get(self, execution_id: str) -> ExecutionHandle: ...

    async def cancel(self, execution_id: str) -> ExecutionHandle: ...

    async def dry_run(self, request: ExecutionSubmission) -> PlacementDecision: ...


SubmitCallable = Callable[[ExecutionSubmission], Awaitable[ExecutionHandle]]
GetCallable = Callable[[str], Awaitable[ExecutionHandle]]
CancelCallable = Callable[[str], Awaitable[ExecutionHandle]]
PlacementCallable = Callable[[ExecutionSubmission], Awaitable[PlacementDecision]]


class CallbackExecutionBackend:
    """Adapter for an existing queue/runner without changing its behaviour."""

    def __init__(
        self,
        *,
        submit: SubmitCallable,
        get: GetCallable,
        cancel: CancelCallable,
        dry_run: PlacementCallable,
    ) -> None:
        self._submit = submit
        self._get = get
        self._cancel = cancel
        self._dry_run = dry_run

    async def submit(self, request: ExecutionSubmission) -> ExecutionHandle:
        return await self._submit(request)

    async def get(self, execution_id: str) -> ExecutionHandle:
        return await self._get(execution_id)

    async def cancel(self, execution_id: str) -> ExecutionHandle:
        return await self._cancel(execution_id)

    async def dry_run(self, request: ExecutionSubmission) -> PlacementDecision:
        return await self._dry_run(request)


class ShadowPlacementBackend:
    """Execute once on the primary backend and observe placement on a shadow.

    The shadow receives only ``dry_run``. This invariant prevents the migration
    comparison path from accidentally running or charging for a workload twice.
    """

    def __init__(
        self,
        *,
        primary: ExecutionBackend,
        shadow: ExecutionBackend,
        record: Callable[[ExecutionSubmission, PlacementDecision], Awaitable[None]] | None = None,
    ) -> None:
        self._primary = primary
        self._shadow = shadow
        self._record = record

    async def submit(self, request: ExecutionSubmission) -> ExecutionHandle:
        decision = await self._shadow.dry_run(request)
        if self._record is not None:
            await self._record(request, decision)
        return await self._primary.submit(request)

    async def get(self, execution_id: str) -> ExecutionHandle:
        return await self._primary.get(execution_id)

    async def cancel(self, execution_id: str) -> ExecutionHandle:
        return await self._primary.cancel(execution_id)

    async def dry_run(self, request: ExecutionSubmission) -> PlacementDecision:
        return await self._primary.dry_run(request)


_ORCHESTRATOR_STATES = {
    "QUEUED": ExecutionState.QUEUED,
    "WAITING_FOR_EXECUTOR": ExecutionState.QUEUED,
    "ASSIGNED": ExecutionState.ASSIGNED,
    "RUNNING": ExecutionState.RUNNING,
    "SUCCEEDED": ExecutionState.SUCCEEDED,
    "FAILED": ExecutionState.FAILED,
    "CANCELLED": ExecutionState.CANCELLED,
}


class OrchestratorExecutionBackend:
    """HTTP adapter for the internal ATI worker orchestrator API."""

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._client = client
        self._timeout_seconds = timeout_seconds

    @staticmethod
    def _task_spec(request: ExecutionSubmission) -> dict[str, Any]:
        payload = request.model_dump(mode="json", by_alias=True)
        payload["taskType"] = payload.pop("workloadKind")
        return payload

    @staticmethod
    def _handle(task: dict[str, Any]) -> ExecutionHandle:
        return ExecutionHandle(
            backend="orchestrator",
            executionId=task["taskId"],
            upstreamTaskRef=task["spec"]["upstreamTaskRef"],
            state=_ORCHESTRATOR_STATES[task["state"]],
            attempt=int(task.get("attempt") or 0),
            assignedWorkerId=task.get("assignedWorkerId"),
            error=dict(task["error"]) if isinstance(task.get("error"), dict) else None,
        )

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if self._client is not None:
            response = await self._client.request(method, path, **kwargs)
        else:
            async with httpx.AsyncClient(
                base_url=self._base_url, timeout=self._timeout_seconds
            ) as client:
                response = await client.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()

    async def submit(self, request: ExecutionSubmission) -> ExecutionHandle:
        body = await self._request(
            "POST",
            "/v1/tasks",
            json=self._task_spec(request),
            headers={"Idempotency-Key": request.upstream_task_ref},
        )
        return self._handle(body["task"])

    async def get(self, execution_id: str) -> ExecutionHandle:
        body = await self._request("GET", f"/v1/tasks/{execution_id}")
        return self._handle(body["task"])

    async def cancel(self, execution_id: str) -> ExecutionHandle:
        body = await self._request(
            "POST",
            f"/v1/tasks/{execution_id}:cancel",
            headers={"Idempotency-Key": f"cancel:{execution_id}"},
        )
        return self._handle(body["task"])

    async def dry_run(self, request: ExecutionSubmission) -> PlacementDecision:
        body = await self._request("POST", "/v1/placements:dry-run", json=self._task_spec(request))
        return PlacementDecision.model_validate(body["placement"])


__all__ = [
    "CallbackExecutionBackend",
    "ExecutionBackend",
    "ExecutionHandle",
    "ExecutionLocation",
    "ExecutionState",
    "ExecutionSubmission",
    "OrchestratorExecutionBackend",
    "PlacementDecision",
    "ShadowPlacementBackend",
]
