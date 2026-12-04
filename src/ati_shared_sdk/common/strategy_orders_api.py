"""Shared order submission contract and HTTP client for service consumers."""
from __future__ import annotations
import asyncio
import json
import logging
from dataclasses import dataclass, fields
from typing import Any, Awaitable, Callable, Mapping
import httpx
from ati_shared_sdk.common.orders import OrderSide, OrderType, OrderSource
from ati_shared_sdk.common.order_submission_validation import normalize_order_submission_payload
from ati_shared_sdk.common.strategy_types import StrategyIdentifier
from ati_shared_sdk.common.service_client_retry import await_service_readiness, request_with_retry
LOGGER = logging.getLogger(__name__)

class OrdersClientError(RuntimeError):
    """Base exception raised for downstream orders client failures."""

@dataclass(slots=True)
class OrdersClientResponseError(OrdersClientError):
    """Raised when the downstream orders service returns an error response."""

    status_code: int
    detail: Any = None

    def __str__(self) -> str:  # pragma: no cover - formatting helper
        if isinstance(self.detail, str) and self.detail:
            message = self.detail
        elif self.detail is None:
            message = "Orders service returned an error"
        else:
            message = str(self.detail)
        return f"{message} (status={self.status_code})"

class OrdersClientUnavailable(OrdersClientError):
    """Raised when the downstream orders service cannot be reached."""

@dataclass(slots=True)
class OrderSubmissionRequest:
    """Dataclass mirroring the orders service submission payload."""

    symbol: str
    side: OrderSide
    quantity: float
    order_type: OrderType = OrderType.MARKET
    limit_price: float | None = None
    stop_price: float | None = None
    tif: str | None = None
    exchange: str | None = None
    currency: str | None = None
    account: str | None = None
    sec_type: str = "STK"
    last_trade_date: str | None = None
    strike: float | None = None
    right: str | None = None
    underlying_symbol: str | None = None
    multiplier: str | None = None
    primary_exchange: str | None = None
    local_symbol: str | None = None
    trading_class: str | None = None
    contract_fingerprint: str | None = None
    command_id: str | None = None
    client_order_id: str | None = None
    order_source: OrderSource = OrderSource.STRATEGY
    strategy: str | None = None
    strategy_name: str | None = None
    rule_id: str | None = None
    parent_order_id: str | None = None
    notes: str | None = None
    raw_payload: Mapping[str, Any] | None = None
    workflow_id: str | None = None
    spec_hash: str | None = None
    decision_trace_id: str | None = None
    sim_run_id: str | None = None
    exec_plan_id: str | None = None
    position_effect: str | None = None
    package_id: int | None = None
    package_version_id: int | None = None
    deployment_id: int | None = None
    position_group_id: int | None = None
    order_spec_id: str | None = None
    signal_node_id: str | None = None
    ee_rule_id: str | None = None
    intent_type: str | None = None
    intent_id: str | None = None
    correlation_id: str | None = None
    pricing_policy: str | None = None
    pricing_trace_json: Mapping[str, Any] | None = None
    invoker: str | None = None
    invoker_type: str | None = None
    invoker_price: float | None = None
    metrics_owner_id: StrategyIdentifier | None = None
    outside_rth: bool | None = None

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for field in fields(self):
            value = getattr(self, field.name)
            if value is None:
                continue
            if isinstance(value, (OrderSide, OrderType, OrderSource)):
                payload[field.name] = value.value
            elif field.name == "metrics_owner_id":
                payload[field.name] = str(value)
            else:
                payload[field.name] = value
        return payload

class AsyncOrdersClient:
    """Minimal async HTTP client targeting the orders service API."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float | httpx.Timeout = 10.0,
        headers: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
        max_retries: int = 2,
        retry_backoff: float = 0.2,
        retry_max_backoff: float = 2.0,
        readiness_timeout: float = 1.5,
        readiness_retry_backoff: float = 0.5,
        readiness_max_wait: float = 8.0,
        readiness_cache_ttl: float = 1.0,
    ) -> None:
        self._base_url = self._normalize_base_url(base_url) or ""
        if isinstance(timeout, (int, float)):
            base = float(timeout)
            self._timeout = httpx.Timeout(
                connect=min(5.0, base),
                read=base,
                write=base,
                pool=min(5.0, base),
            )
        else:
            self._timeout = timeout
        self._headers = dict(headers or {})
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._base_url_resolver = base_url_resolver
        self._resolver_endpoint = (
            getattr(base_url_resolver, "__self__", None)
            if base_url_resolver is not None
            else None
        )
        self._base_url_lock = asyncio.Lock()
        self._client_lock = asyncio.Lock()
        self._max_retries = max(0, int(max_retries))
        self._retry_backoff = retry_backoff if retry_backoff > 0 else 0.0
        self._retry_max_backoff = max(0.0, float(retry_max_backoff))
        self._readiness_timeout = max(0.1, float(readiness_timeout))
        self._readiness_retry_backoff = max(0.1, float(readiness_retry_backoff))
        self._readiness_max_wait = max(self._readiness_timeout, float(readiness_max_wait))
        self._readiness_cache_ttl = max(0.0, float(readiness_cache_ttl))
        self._ready_until = 0.0

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        """Assign a coroutine used to refresh the downstream base URL."""

        self._base_url_resolver = resolver
        self._resolver_endpoint = (
            getattr(resolver, "__self__", None) if resolver is not None else None
        )

    async def aclose(self) -> None:
        """Close the underlying HTTP client if it has been created."""

        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()

    async def submit_order(self, submission: OrderSubmissionRequest) -> Mapping[str, Any]:
        """Submit an order and return the orders service response."""

        payload = submission.as_payload()
        try:
            payload = normalize_order_submission_payload(payload)
        except ValueError as exc:
            raise OrdersClientResponseError(400, str(exc)) from exc
        LOGGER.debug(
            "Dispatching orders service request",
            extra={
                "event": "orders_client.request",
                "payload": {k: v for k, v in payload.items() if k not in {"raw_payload"}},
            },
        )
        command_id = str(payload.get("command_id") or "").strip() or None
        try:
            response = await self._request("POST", "/orders", json=payload)
        except OrdersClientUnavailable:
            if command_id:
                recovered = await self._find_order_by_command_id(command_id)
                if recovered is not None:
                    return recovered
            raise
        record = response.get("order") if isinstance(response, Mapping) else None
        if not isinstance(record, Mapping):
            raise OrdersClientResponseError(
                502, "Orders service returned an unexpected payload",
            )
        LOGGER.debug(
            "Received orders service response",
            extra={
                "event": "orders_client.response",
                "order_id": record.get("id"),
                "status": record.get("status"),
            },
        )
        return record

    async def query_strategy_performance(self, query: Mapping[str, Any]) -> Mapping[str, Any]:
        response = await self._request("POST", "/orders/strategy-performance/query", json=dict(query))
        if not isinstance(response, Mapping):
            raise OrdersClientResponseError(502, "Invalid strategy performance response")
        return response

    async def spec_exit_admission_capability(self) -> Mapping[str, Any]:
        """Read the durable spec-exit schema capability; never apply migrations."""
        response = await self._request("GET", "/orders", params={
            "include_spec_exit_capability": "true", "page_size": 1,
        })
        capability = response.get("specExitAdmission") if isinstance(response, Mapping) else None
        if not isinstance(capability, Mapping):
            raise OrdersClientResponseError(502, "Invalid spec exit admission capability")
        return capability

    async def get_order(self, order_id: int) -> Mapping[str, Any]:
        """Read an existing order through the ordinary redacted detail API."""
        response = await self._request("GET", f"/orders/{int(order_id)}")
        if not isinstance(response, Mapping) or not isinstance(response.get("order"), Mapping):
            raise OrdersClientResponseError(502, "Invalid order detail response")
        return response["order"]

    async def get_order_for_spec_exit(self, order_id: int, expected_scope: Mapping[str, Any]) -> Mapping[str, Any]:
        """Verify expected position scope without placing account data in URLs."""
        response = await self._request("GET", f"/orders/{int(order_id)}", headers={
            "X-Spec-Exit-Scope": json.dumps(dict(expected_scope), separators=(",", ":")),
        })
        if (not isinstance(response, Mapping) or response.get("scopeVerified") != "spec-exit.v1"
                or not isinstance(response.get("order"), Mapping)):
            raise OrdersClientResponseError(502, "Unverified spec exit order scope")
        return {**response["order"], "scopeVerified": response["scopeVerified"]}

    async def strategy_positions(self, symbol: str) -> Mapping[str, Any]:
        response = await self._request("GET", "/orders/strategy-positions", params={"symbol": symbol})
        if not isinstance(response, Mapping) or response.get("schemaVersion") != "strategy-positions.v1":
            raise OrdersClientResponseError(502, "Invalid native strategy position projection")
        return response

    async def list_orders(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        """Fetch orders from the downstream orders service."""

        # The repository-backed read reports its own availability. Overall
        # service health can fail while this snapshot is still readable.
        return await self._request("GET", "/orders", params=dict(params), require_readiness=False)

    async def cancel_order(
        self,
        *,
        id: int | None = None,
        adapter_order_id: str | None = None,
        client_order_id: str | None = None,
        reason: str | None = None,
    ) -> Mapping[str, Any]:
        """Cancel an order through the downstream orders service."""

        payload: dict[str, Any] = {}
        if id is not None:
            payload["id"] = id
        if adapter_order_id:
            payload["adapter_order_id"] = adapter_order_id
        if client_order_id:
            payload["client_order_id"] = client_order_id
        if reason:
            payload["reason"] = reason
        if not any(key in payload for key in ("id", "adapter_order_id", "client_order_id")):
            raise OrdersClientResponseError(400, "order identifier is required")
        response = await self._request("POST", "/orders/cancel", json=payload)
        record = response.get("order") if isinstance(response, Mapping) else None
        if isinstance(record, Mapping):
            return record
        return response

    async def cancel_matching_exit_orders(
        self,
        *,
        symbol: str,
        account: str | None = None,
        side: str | None = None,
        contract_id: int | None = None,
        local_symbol: str | None = None,
        reason: str | None = None,
    ) -> Mapping[str, Any]:
        """Cancel broker-side exit orders that match a hard close request."""

        payload: dict[str, Any] = {"symbol": symbol}
        if account:
            payload["account"] = account
        if side:
            payload["side"] = side
        if contract_id is not None:
            payload["contract_id"] = int(contract_id)
        if local_symbol:
            payload["local_symbol"] = local_symbol
        if reason:
            payload["reason"] = reason
        response = await self._request(
            "POST",
            "/orders/cancel_matching_exit_orders",
            json=payload,
        )
        return response

    async def modify_stop_order(
        self,
        *,
        id: int | None = None,
        adapter_order_id: str | None = None,
        client_order_id: str | None = None,
        stop_price: float,
        reason: str | None = None,
        remaining_quantity: float | None = None,
        position_scope: Mapping[str, Any] | None = None,
        manual_price: bool = False,
    ) -> Mapping[str, Any]:
        """Modify an active stop order through the downstream orders service."""

        payload: dict[str, Any] = {"stop_price": stop_price}
        if remaining_quantity is not None:
            payload["remaining_quantity"] = remaining_quantity
        if position_scope is not None:
            payload["position_scope"] = dict(position_scope)
        if manual_price:
            payload["manual_price"] = True
        if id is not None:
            payload["id"] = id
        if adapter_order_id:
            payload["adapter_order_id"] = adapter_order_id
        if client_order_id:
            payload["client_order_id"] = client_order_id
        if reason:
            payload["reason"] = reason
        if not any(key in payload for key in ("id", "adapter_order_id", "client_order_id")):
            raise OrdersClientResponseError(400, "order identifier is required")
        response = await self._request("POST", "/orders/modify_stop", json=payload)
        record = response.get("order") if isinstance(response, Mapping) else None
        if isinstance(record, Mapping):
            return record
        return response

    async def managed_stop_observation(self, *, symbol: str, account: str, adapter_id: str,
                                       position_id: str, owner_id: str, contract_id: int) -> Mapping[str, Any]:
        return await self._request("GET", "/orders/managed-stop/observation", params={
            "symbol": symbol, "account": account, "adapter_id": adapter_id,
            "position_id": position_id, "owner_id": owner_id, "contract_id": contract_id,
        })

    async def _find_order_by_command_id(self, command_id: str) -> Mapping[str, Any] | None:
        try:
            payload = await self.list_orders(
                {
                    "command_id": command_id,
                    "page": 1,
                    "page_size": 1,
                    "include_deleted": True,
                }
            )
        except OrdersClientError:
            return None
        items = payload.get("items")
        if not isinstance(items, list) or not items:
            return None
        record = items[0]
        return record if isinstance(record, Mapping) else None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        require_readiness: bool = True,
    ) -> Mapping[str, Any]:
        await self._maybe_refresh_base_url(force=False)
        if require_readiness:
            await self._wait_until_ready()
        params_payload = dict(params or {})
        json_payload = dict(json or {}) if json is not None else None
        method_name = method.upper()
        retry_attempts = self._max_retries if method_name in {"GET", "HEAD"} else 0
        try:
            response = await request_with_retry(
                send_request=lambda: self._send_request(
                    method,
                    path,
                    params=params,
                    json=json,
                    **({"headers": headers} if headers else {}),
                ),
                refresh_base_url=lambda: self._maybe_refresh_base_url(force=True),
                retry_attempts=retry_attempts,
                retry_backoff=self._retry_backoff,
                retry_max_backoff=self._retry_max_backoff,
            )
        except httpx.RequestError as exc:  # pragma: no cover - network failure path
            self._log_request_failure(
                exc,
                method,
                path,
                params_payload,
                json_payload,
                retry_attempts,
            )
            raise OrdersClientUnavailable("Orders service request failed") from exc

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            raise OrdersClientResponseError(response.status_code, detail)

        try:
            data = response.json()
        except ValueError as exc:
            raise OrdersClientResponseError(
                response.status_code, "Orders service returned invalid JSON",
            ) from exc

        if not isinstance(data, Mapping):
            raise OrdersClientResponseError(
                response.status_code, "Orders service response is not a JSON object",
            )
        return data

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> Any:
        try:
            payload = response.json()
        except ValueError:
            return response.text or None
        detail = payload.get("detail") if isinstance(payload, Mapping) else None
        return detail or payload

    def _log_request_failure(
        self,
        exc: httpx.RequestError,
        method: str,
        path: str,
        params: Mapping[str, Any],
        json_payload: Mapping[str, Any] | None,
        attempt: int,
    ) -> None:
        extra = {
            "orders_client.base_url": self._base_url,
            "orders_client.method": method,
            "orders_client.path": path,
            "orders_client.params": dict(params),
            "orders_client.headers": dict(self._headers),
            "orders_client.attempt": attempt + 1,
            "orders_client.max_attempts": self._max_retries + 1,
        }
        if json_payload is not None:
            extra["orders_client.json"] = dict(json_payload)
        LOGGER.warning(
            "Orders service request failed (%s)",
            exc.__class__.__name__,
            exc_info=exc,
            extra=extra,
        )

    @staticmethod
    def _normalize_base_url(base_url: str | None) -> str | None:
        if base_url is None:
            return None
        text = base_url.strip()
        if not text:
            return None
        return text.rstrip("/")

    async def _maybe_refresh_base_url(self, *, force: bool = False) -> None:
        resolver = self._base_url_resolver
        endpoint = self._resolver_endpoint
        if resolver is None and endpoint is None:
            return
        async with self._base_url_lock:
            resolver = self._base_url_resolver
            endpoint = self._resolver_endpoint
            if resolver is None and endpoint is None:
                return
            resolved: str | None = None
            if endpoint is not None and hasattr(endpoint, "refresh") and hasattr(endpoint, "resolve"):
                try:
                    if force:
                        resolved = await endpoint.refresh(force=True)
                    else:
                        resolved = await endpoint.resolve()
                except Exception:
                    LOGGER.exception("Orders endpoint resolver failed")
                    resolved = None
            if resolved is None and resolver is not None:
                try:
                    resolved = await resolver()
                except Exception:
                    LOGGER.exception("Orders base URL resolver failed")
                    resolved = None
            normalized = self._normalize_base_url(resolved)
            if normalized and normalized != self._base_url:
                await self.aclose()
                self._base_url = normalized
                LOGGER.info("Orders client base URL updated to %s", normalized)

    async def is_ready(self) -> bool:
        try:
            await self._maybe_refresh_base_url(force=False)
            return await self._probe_ready()
        except Exception:
            return False

    async def _wait_until_ready(self) -> None:
        self._ready_until = await await_service_readiness(
            ready_until=self._ready_until,
            refresh_base_url=lambda: self._maybe_refresh_base_url(force=True),
            probe_ready=self._probe_ready,
            readiness_max_wait=self._readiness_max_wait,
            readiness_retry_backoff=self._readiness_retry_backoff,
            readiness_cache_ttl=self._readiness_cache_ttl,
            unavailable_error_factory=lambda: OrdersClientUnavailable("Orders service is not ready"),
        )

    async def _send_request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        client = await self._ensure_client()
        return await client.request(method, path, params=params, json=json, headers=headers)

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

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is not None:
            return self._client
        async with self._client_lock:
            if self._client is not None:
                return self._client
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                headers=dict(self._headers),
                transport=self._transport,
            )
            return self._client
