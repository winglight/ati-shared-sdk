"""HTTP client and payload schemas for the Orders service proxy layer."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Mapping, Sequence

import httpx
from pydantic import BaseModel, ConfigDict, Field
from ati_shared_sdk.common.service_client_retry import await_service_readiness, request_with_retry
try:
    from ati_shared_sdk.app_logging.context import ContextRequestIdManager
except Exception:  # pragma: no cover
    from ati_shared_sdk.app_logging.context import ContextRequestIdManager

__all__ = [
    "OrderCommandResponse",
    "OrderExecutionResultPayload",
    "OrderRecordPayload",
    "OrderListResponse",
    "AccountOrderHistoryScope",
    "OrderSyncResponse",
    "OrderServiceClient",
    "OrderServiceError",
    "OrderServiceResponseError",
    "OrderServiceUnavailable",
]


class OrderRecordPayload(BaseModel):
    """Representation of an order record returned by the downstream service."""

    model_config = ConfigDict(extra="allow")

    id: int = Field(..., description="Internal identifier for the order record")
    adapter_id: str = Field(..., description="Immutable adapter execution namespace")
    adapter_order_id: str | None = None
    adapter_order_ref: str | None = None
    adapter_metadata: dict[str, Any] = Field(default_factory=dict)
    symbol: str = Field(..., description="Symbol the order targets")
    side: str | None = Field(
        None, description="Side of the order (BUY/SELL or similar enumerations)",
    )
    status: str = Field(..., description="Current lifecycle status reported by the broker adapter")
    quantity: float | None = Field(None, description="Original order quantity")
    filled_quantity: float | None = Field(
        None, description="Total quantity filled so far",
    )
    order_type: str | None = Field(None, description="Order execution type")
    created_at: datetime | None = Field(
        None, description="Timestamp when the record was created",
    )
    updated_at: datetime | None = Field(
        None, description="Timestamp when the record was last updated",
    )
    executed_at: datetime | None = Field(
        None, description="Timestamp when the order was first executed",
    )
    commission: float | None = Field(None, description="Total commission reported by the broker adapter")
    pnl: float | None = Field(None, description="Combined realized and unrealized PnL")
    realized_pnl: float | None = Field(None, description="Realized profit and loss")
    unrealized_pnl: float | None = Field(None, description="Unrealized profit and loss")
    rejection_reason: str | None = Field(None, description="Latest rejection explanation from IB")
    metrics_owner_id: str | None = Field(
        None, description="Identifier used when aggregating performance metrics"
    )
    order_source: str | None = Field(None, description="Origin of the order (e.g. strategy, risk)")
    strategy: str | None = Field(None, description="Strategy identifier associated with the order")
    strategy_name: str | None = Field(None, description="Human-readable strategy name")
    rule_id: str | None = Field(None, description="Rule identifier for risk-driven orders")
    notes: str | None = Field(None, description="Additional context displayed in UI order cards")
    workflow_id: str | None = Field(None, description="Strategy Spec workflow identifier")
    spec_hash: str | None = Field(None, description="Effective Strategy Spec hash applied at submission time")
    decision_trace_id: str | None = Field(
        None, description="Decision trace identifier propagated from Risk/Simulation"
    )
    sim_run_id: str | None = Field(
        None, description="Simulation run identifier associated with the order"
    )
    exec_plan_id: str | None = Field(
        None, description="Execution plan identifier applied to the order"
    )
    pricing_trace_json: dict[str, Any] | None = Field(
        None, description="Runtime pricing/simulation trace associated with the order"
    )
    execution_kind: str | None = Field(
        None,
        description="Execution path kind derived from runtime objects (intent or exit)",
    )
    intent_id: str | None = Field(
        None,
        description="Runtime order intent identifier when the order comes from OrderIntent",
    )
    exit_id: str | None = Field(
        None,
        description="Runtime exit signal identifier when the order comes from ExitSignal",
    )


class OrderExecutionResultPayload(BaseModel):
    """Standardized order execution result returned by intent/exit endpoints."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    execution_id: str = Field(..., alias="executionId")
    status: str = Field(..., description="Execution result status")
    ts: datetime = Field(..., description="Execution result timestamp")
    order_id: str | None = Field(None, alias="orderId")
    intent_id: str | None = Field(None, alias="intentId")
    exit_id: str | None = Field(None, alias="exitId")
    reason: str | None = Field(None, description="Optional rejection/failure reason")
    metadata: dict[str, Any] = Field(default_factory=dict)


class OrderCommandResponse(BaseModel):
    """Envelope returned by standardized order execution endpoints."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    order: OrderRecordPayload
    execution_result: OrderExecutionResultPayload | None = Field(
        default=None,
        alias="executionResult",
    )


class AccountOrderHistoryScope(BaseModel):
    """Receipt proving that an order query applied an exact verified account."""

    model_config = ConfigDict(extra="forbid", strict=True)

    schemaVersion: Literal["account-order-history.v1"]
    adapter_id: str = Field(min_length=1)
    broker_account_id: str = Field(min_length=1)
    account_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class OrderListResponse(BaseModel):
    """Response payload structure for the order listing endpoint."""

    model_config = ConfigDict(extra="ignore")

    items: list[OrderRecordPayload] = Field(
        default_factory=list,
        description="Collection of order records returned by the downstream service",
    )
    total: int = Field(..., ge=0, description="Total count matching the query")
    page: int = Field(..., ge=1, description="Current page number")
    page_size: int = Field(..., ge=1, description="Configured page size")
    has_next: bool = Field(..., description="Whether more records are available")
    account_scope: AccountOrderHistoryScope | None = Field(
        default=None, description="Exact verified account filter receipt, when requested",
    )


class OrderSyncResponse(BaseModel):
    """Response payload structure for the order synchronisation endpoint."""

    model_config = ConfigDict(extra="ignore")

    accepted: bool = Field(
        default=True,
        description="Whether the manual synchronisation request was accepted",
    )
    job_id: str = Field(
        ...,
        description="Identifier of the background synchronisation job",
    )
    started: bool = Field(
        default=True,
        description="Whether a new background job was started",
    )
    status: str = Field(
        default="running",
        description="Current state of the background synchronisation request",
    )
    received_at: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="Timestamp reported by the downstream service",
    )


class OrderServiceError(RuntimeError):
    """Base exception raised for proxy errors."""


@dataclass(slots=True)
class OrderServiceResponseError(OrderServiceError):
    """Raised when the downstream service responds with an error."""

    status_code: int
    detail: Any = None

    def __str__(self) -> str:  # pragma: no cover - trivial formatting helper
        if self.detail is None:
            message = "Orders service returned an error"
        elif isinstance(self.detail, str):
            message = self.detail or "Orders service returned an error"
        else:
            try:
                message = json.dumps(self.detail, ensure_ascii=False)
            except TypeError:
                message = str(self.detail)
        return f"{message} (status={self.status_code})"


class OrderServiceUnavailable(OrderServiceError):
    """Raised when the downstream orders service cannot be reached."""


class OrderServiceClient:
    """HTTP client wrapper used to communicate with the orders microservice."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_attempts: int = 2,
        retry_backoff: float = 0.25,
        retry_max_backoff: float = 2.0,
        readiness_timeout: float = 1.5,
        readiness_retry_backoff: float = 0.5,
        readiness_max_wait: float = 8.0,
        readiness_cache_ttl: float = 1.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._base_url_resolver: Any | None = None
        self._base_url_lock = asyncio.Lock()
        self._base_url_resolved_until = 0.0
        self._base_url_resolver_ttl = 2.0
        self._request_id_manager = ContextRequestIdManager()
        self._retry_attempts = max(0, int(retry_attempts))
        self._retry_backoff = max(0.0, float(retry_backoff))
        self._retry_max_backoff = max(0.0, float(retry_max_backoff))
        self._readiness_timeout = max(0.1, float(readiness_timeout))
        self._readiness_retry_backoff = max(0.1, float(readiness_retry_backoff))
        self._readiness_max_wait = max(self._readiness_timeout, float(readiness_max_wait))
        self._readiness_cache_ttl = max(0.0, float(readiness_cache_ttl))
        self._ready_until = 0.0

    def set_base_url_resolver(self, resolver: Any | None) -> None:
        """Set a dynamic resolver callback for the base URL."""
        self._base_url_resolver = resolver
        self._base_url_resolved_until = 0.0

    async def _maybe_refresh_base_url(self) -> None:
        resolver = self._base_url_resolver
        if resolver is None:
            return
        now = time.monotonic()
        if now < self._base_url_resolved_until:
            return
        async with self._base_url_lock:
            resolver = self._base_url_resolver
            if resolver is None:
                return
            now = time.monotonic()
            if now < self._base_url_resolved_until:
                return
            try:
                resolved = await resolver()
            except Exception:
                self._base_url_resolved_until = time.monotonic() + 0.5
                return
            text = (resolved or "").strip().rstrip("/")
            if text and text != self._base_url:
                await self.aclose()
                self._base_url = text
            if text:
                self._base_url_resolved_until = (
                    time.monotonic() + self._base_url_resolver_ttl
                )

    async def aclose(self) -> None:
        """Close the underlying HTTP client if it exists."""

        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def list_orders(self, params: Mapping[str, Any]) -> OrderListResponse:
        """Fetch a paginated list of orders from the downstream service."""

        payload = await self._request("GET", "/orders", params=dict(params))
        return OrderListResponse.model_validate(payload)

    async def get_order(self, order_id: int) -> OrderRecordPayload:
        """Fetch a single order from the downstream service."""

        payload = await self._request("GET", f"/orders/{order_id}")
        record = payload.get("order") if isinstance(payload, dict) else None
        if not isinstance(record, Mapping):
            raise OrderServiceResponseError(
                502,
                "Orders service returned an unexpected payload",
            )
        return OrderRecordPayload.model_validate(record)

    async def get_spec_daily_metrics(self, deployment_ids: Sequence[int]) -> Any:
        """Fetch today's server-side totals for SPEC deployment cards."""
        return await self._request(
            "GET",
            "/orders/spec-daily-metrics",
            params={"deployment_ids": [int(deployment_id) for deployment_id in deployment_ids]},
        )

    async def get_performance_snapshot(self, params: Mapping[str, Any] | None = None) -> Any:
        return await self._request("GET", "/orders/performance/v2/snapshot", params=dict(params or {}),
                                   ensure_ready=False, retry_attempts=0)

    async def get_performance_ledger(self, *, matched_reporting: bool = False):
        """Read one canonical Orders replay shared by all SPEC report scopes."""
        from ati_shared_sdk.common.accounting.performance import PerformanceLedger

        payload = await self._request("GET", "/orders/performance/v2/ledger",
                                      params={"matched_reporting": "true"} if matched_reporting else None,
                                      ensure_ready=False, retry_attempts=0)
        try:
            return PerformanceLedger.from_read_model(payload)
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            raise OrderServiceResponseError(502, "Orders service returned an invalid performance ledger") from exc

    async def get_pnl_calendar_overview(self, params: Mapping[str, Any] | None = None) -> Any:
        """Fetch aggregated PnL calendar data from the downstream service."""

        return await self._request(
            "GET",
            "/orders/pnl-calendar/overview",
            params=dict(params or {}),
            ensure_ready=False,
            retry_attempts=0,
        )

    async def get_pnl_calendar_calendar(self, params: Mapping[str, Any] | None = None) -> Any:
        """Fetch PnL calendar day aggregates from the downstream service."""

        return await self._request(
            "GET",
            "/orders/pnl-calendar/calendar",
            params=dict(params or {}),
            ensure_ready=False,
            retry_attempts=0,
        )

    async def get_pnl_calendar_performance(self, params: Mapping[str, Any] | None = None) -> Any:
        """Fetch PnL performance statistics from the downstream service."""

        return await self._request(
            "GET",
            "/orders/pnl-calendar/performance",
            params=dict(params or {}),
            ensure_ready=False,
            retry_attempts=0,
        )

    async def get_pnl_calendar_trades(self, params: Mapping[str, Any] | None = None) -> Any:
        """Fetch PnL calendar trade details from the downstream service."""

        return await self._request(
            "GET",
            "/orders/pnl-calendar/trades",
            params=dict(params or {}),
            ensure_ready=False,
            retry_attempts=0,
        )

    async def get_pnl_calendar_chart(self, chart: str, params: Mapping[str, Any] | None = None) -> Any:
        """Fetch one PnL chart series from the downstream service."""

        normalized = chart.strip().strip("/")
        return await self._request(
            "GET",
            f"/orders/pnl-calendar/charts/{normalized}",
            params=dict(params or {}),
            ensure_ready=False,
            retry_attempts=0,
        )

    async def submit_order(self, order: Mapping[str, Any]) -> OrderRecordPayload:
        """Submit a new order and return the persisted record."""

        command_id = str(order.get("command_id") or "").strip() or None
        submit_timeout = max(self._timeout, 20.0)
        try:
            payload = await self._request(
                "POST",
                "/orders",
                json=dict(order),
                timeout=submit_timeout,
            )
        except OrderServiceUnavailable:
            if command_id:
                recovered = await self._find_order_by_command_id(command_id)
                if recovered is not None:
                    return recovered
            raise
        record = payload.get("order") if isinstance(payload, dict) else None
        if not isinstance(record, Mapping):
            raise OrderServiceResponseError(
                502,
                "Orders service returned an unexpected payload",
            )
        return OrderRecordPayload.model_validate(record)

    async def submit_order_intent(self, intent: Mapping[str, Any]) -> OrderCommandResponse:
        """Submit a standardized OrderIntent payload."""

        intent_id = str(intent.get("intentId") or intent.get("intent_id") or "").strip() or None
        submit_timeout = max(self._timeout, 20.0)
        try:
            payload = await self._request(
                "POST",
                "/orders/intent",
                json=dict(intent),
                timeout=submit_timeout,
            )
        except OrderServiceUnavailable:
            if intent_id:
                recovered = await self._find_order_by_command_id(intent_id)
                if recovered is not None:
                    return OrderCommandResponse(order=recovered)
            raise
        return OrderCommandResponse.model_validate(payload)

    async def submit_exit_signal(self, signal: Mapping[str, Any]) -> OrderCommandResponse:
        """Submit a standardized ExitSignal payload."""

        exit_id = str(signal.get("exitId") or signal.get("exit_id") or "").strip() or None
        submit_timeout = max(self._timeout, 20.0)
        try:
            payload = await self._request(
                "POST",
                "/orders/exit",
                json=dict(signal),
                timeout=submit_timeout,
            )
        except OrderServiceUnavailable:
            if exit_id:
                recovered = await self._find_order_by_command_id(exit_id)
                if recovered is not None:
                    return OrderCommandResponse(order=recovered)
            raise
        return OrderCommandResponse.model_validate(payload)

    async def _find_order_by_command_id(self, command_id: str) -> OrderRecordPayload | None:
        payload = await self._request(
            "GET",
            "/orders",
            params={
                "command_id": command_id,
                "page": 1,
                "page_size": 1,
                "include_deleted": True,
                "include_child_orders": True,
            },
            timeout=min(self._timeout, 2.0),
        )
        if not isinstance(payload, Mapping):
            return None
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            return None
        record = items[0]
        if not isinstance(record, Mapping):
            return None
        return OrderRecordPayload.model_validate(record)

    async def cancel_order(
        self,
        order_id: int,
        *,
        reason: str | None = None,
    ) -> OrderRecordPayload:
        """Cancel a single order and return the updated record."""

        params = {"reason": reason} if reason else None
        payload = await self._request("DELETE", f"/orders/{order_id}", params=params)
        record = payload.get("order") if isinstance(payload, dict) else None
        if not isinstance(record, Mapping):
            raise OrderServiceResponseError(
                502,
                "Orders service returned an unexpected payload",
            )
        return OrderRecordPayload.model_validate(record)

    async def modify_copilot_entry_limit(self, order_id: int, limit_price: float) -> OrderRecordPayload:
        payload = await self._request("PATCH", f"/orders/{order_id}/copilot-entry-limit", json={"limit_price": limit_price})
        record = payload.get("order") if isinstance(payload, Mapping) else None
        if not isinstance(record, Mapping):
            raise OrderServiceResponseError(502, "Orders service returned an unexpected payload")
        return OrderRecordPayload.model_validate(record)

    async def cancel_all(
        self,
        *,
        reason: str | None = None,
    ) -> Mapping[str, Any]:
        """Request cancellation of all active orders."""

        body = {"reason": reason} if reason else None
        payload = await self._request("POST", "/orders/cancel_all", json=body)
        if not isinstance(payload, Mapping):
            raise OrderServiceResponseError(
                502,
                "Orders service returned an unexpected payload",
            )
        return payload

    async def cancel_order_by_identifier(
        self,
        *,
        id: int | None = None,
        adapter_id: str | None = None,
        adapter_order_id: str | None = None,
        client_order_id: str | None = None,
        reason: str | None = None,
    ) -> OrderRecordPayload:
        """Cancel an order by any known identifier."""

        body = {
            key: value
            for key, value in (
                ("id", id),
                ("adapter_id", adapter_id),
                ("adapter_order_id", adapter_order_id),
                ("client_order_id", client_order_id),
                ("reason", reason),
            )
            if value is not None
        }
        adapter_pair = "adapter_id" in body and "adapter_order_id" in body
        if ("adapter_id" in body) != ("adapter_order_id" in body):
            raise OrderServiceResponseError(400, "adapter_id and adapter_order_id are required together")
        if sum(("id" in body, "client_order_id" in body, adapter_pair)) != 1:
            raise OrderServiceResponseError(400, "Exactly one order identifier is required")
        payload = await self._request("POST", "/orders/cancel", json=body)
        record = payload.get("order") if isinstance(payload, Mapping) else None
        if not isinstance(record, Mapping):
            raise OrderServiceResponseError(
                502,
                "Orders service returned an unexpected payload",
            )
        return OrderRecordPayload.model_validate(record)

    async def modify_stop_order(
        self,
        *,
        id: int | None = None,
        adapter_id: str | None = None,
        adapter_order_id: str | None = None,
        client_order_id: str | None = None,
        stop_price: float,
        reason: str | None = None,
    ) -> OrderRecordPayload:
        """Modify an active broker stop order price."""

        body = {
            key: value
            for key, value in (
                ("id", id),
                ("adapter_id", adapter_id),
                ("adapter_order_id", adapter_order_id),
                ("client_order_id", client_order_id),
                ("stop_price", stop_price),
                ("reason", reason),
            )
            if value is not None
        }
        adapter_pair = "adapter_id" in body and "adapter_order_id" in body
        if ("adapter_id" in body) != ("adapter_order_id" in body):
            raise OrderServiceResponseError(400, "adapter_id and adapter_order_id are required together")
        if sum(("id" in body, "client_order_id" in body, adapter_pair)) != 1:
            raise OrderServiceResponseError(400, "Exactly one order identifier is required")
        payload = await self._request("POST", "/orders/modify_stop", json=body)
        record = payload.get("order") if isinstance(payload, Mapping) else None
        if not isinstance(record, Mapping):
            raise OrderServiceResponseError(
                502,
                "Orders service returned an unexpected payload",
            )
        return OrderRecordPayload.model_validate(record)

    async def get_current_strategy_positions(self, symbol: str) -> Mapping[str, Any]:
        """Read Orders-owned current lots, without syncing or changing broker state."""
        payload = await self._request("GET", "/orders/strategy-positions", params={"symbol": symbol})
        if (not isinstance(payload, Mapping)
                or payload.get("schemaVersion") != "strategy-positions.v1"
                or not isinstance(payload.get("ledgerRevision"), str)
                or not isinstance(payload.get("positions"), list)):
            raise OrderServiceResponseError(502, "Current strategy position projection unavailable")
        return payload

    async def sync_orders(self, *, timeout: float | None = None) -> OrderSyncResponse:
        """Request synchronisation with the downstream broker service."""

        payload = await self._request("POST", "/orders/sync", timeout=timeout)
        return OrderSyncResponse.model_validate(payload)

    async def list_trade_logs(
        self,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """Fetch trade logs from the downstream service."""

        return await self._request("GET", "/trade_logs", params=params, headers=headers)

    async def get_trade_log(
        self,
        log_id: int,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """Fetch a single trade log from the downstream service."""

        return await self._request("GET", f"/trade_logs/{log_id}", params=params, headers=headers)

    async def create_trade_log(
        self,
        payload: Mapping[str, Any],
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """Create a trade log in the downstream service."""

        return await self._request(
            "POST",
            "/trade_logs",
            params=params,
            json=dict(payload),
            headers=headers,
        )

    async def update_trade_log(
        self,
        log_id: int,
        payload: Mapping[str, Any],
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        """Update a trade log in the downstream service."""

        return await self._request(
            "PATCH",
            f"/trade_logs/{log_id}",
            params=params,
            json=dict(payload),
            headers=headers,
        )

    async def delete_trade_log(
        self,
        log_id: int,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        """Delete a trade log in the downstream service."""

        await self._request("DELETE", f"/trade_logs/{log_id}", params=params, headers=headers)

    async def is_ready(self) -> bool:
        try:
            await self._maybe_refresh_base_url()
            return await self._probe_ready()
        except Exception:
            return False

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
        headers: Mapping[str, str] | None = None,
        timeout: float | None = None,
        ensure_ready: bool = True,
        refresh_base_url: bool = True,
        retry_attempts: int | None = None,
    ) -> Any:
        if refresh_base_url:
            await self._maybe_refresh_base_url()
        if ensure_ready:
            await self._wait_until_ready()
        request_kwargs: dict[str, Any] = {}
        if params:
            request_kwargs["params"] = params
        if json:
            request_kwargs["json"] = json
        if headers:
            request_headers = dict(headers)
        else:
            request_headers = {}
        request_id = self._request_id_manager.get_request_id()
        if request_id and "X-Request-ID" not in request_headers:
            request_headers["X-Request-ID"] = request_id
        if request_headers:
            request_kwargs["headers"] = request_headers
        if timeout is not None:
            request_kwargs["timeout"] = timeout
        normalized_method = method.upper().strip()
        if normalized_method in {"GET", "HEAD", "OPTIONS"}:
            effective_retries = self._retry_attempts
        else:
            # Order submission/cancellation endpoints are not safe to replay
            # automatically after a transport error.
            effective_retries = 0
        if retry_attempts is not None:
            effective_retries = max(0, int(retry_attempts))
        try:
            response = await request_with_retry(
                send_request=lambda: self._send_request(method, path, request_kwargs),
                refresh_base_url=self._maybe_refresh_base_url,
                retry_attempts=effective_retries,
                retry_backoff=self._retry_backoff,
                retry_max_backoff=self._retry_max_backoff,
            )
        except httpx.RequestError as exc:
            raise OrderServiceUnavailable("Orders service request failed") from exc

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            raise OrderServiceResponseError(response.status_code, detail)

        if response.status_code == 204 or not response.content:
            return None

        try:
            data = response.json()
        except ValueError as exc:
            raise OrderServiceResponseError(
                response.status_code,
                "Orders service returned invalid JSON",
            ) from exc

        return data

    async def _wait_until_ready(self) -> None:
        self._ready_until = await await_service_readiness(
            ready_until=self._ready_until,
            refresh_base_url=self._maybe_refresh_base_url,
            probe_ready=self._probe_ready,
            readiness_max_wait=self._readiness_max_wait,
            readiness_retry_backoff=self._readiness_retry_backoff,
            readiness_cache_ttl=self._readiness_cache_ttl,
            unavailable_error_factory=lambda: OrderServiceUnavailable("Orders service is not ready"),
        )

    async def _send_request(
        self,
        method: str,
        path: str,
        request_kwargs: Mapping[str, Any],
    ) -> httpx.Response:
        client = await self._ensure_client()
        return await client.request(method, path, **request_kwargs)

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
        except Exception:
            return False
        if response.status_code >= 500:
            return False
        try:
            payload = response.json()
        except ValueError:
            return False
        if not isinstance(payload, Mapping):
            return False
        return str(payload.get("status") or "").strip().lower() == "ok"

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> Any:
        try:
            payload = response.json()
        except ValueError:
            return _maybe_parse_json(response.text)

        if isinstance(payload, Mapping):
            detail = payload.get("detail")
            parsed = _maybe_parse_json(detail)
            if parsed is not None:
                return parsed
            return payload

        parsed_payload = _maybe_parse_json(payload)
        if parsed_payload is not None:
            return parsed_payload
        return response.text or None


def _maybe_parse_json(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return None
    if text[0] in "{[":
        try:
            return json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return value
    return value

