"""HTTP client and response models for the Account service aggregation layer."""

from __future__ import annotations

from dataclasses import dataclass
import asyncio
from datetime import datetime
import logging
from typing import Any, Mapping, Sequence, Callable, Awaitable

import httpx
from pydantic import BaseModel, ConfigDict, Field
from ati_shared_sdk.common.service_client_retry import await_service_readiness, request_with_retry

try:
    from ati_shared_sdk.app_logging.context import ContextRequestIdManager
except Exception:  # pragma: no cover
    from ati_shared_sdk.app_logging.context import ContextRequestIdManager

LOGGER = logging.getLogger(__name__)

__all__ = [
    "AccountField",
    "AccountPosition",
    "AccountPositionsResponse",
    "AccountMarketSubscriptionRecord",
    "AccountMarketSubscriptionsResponse",
    "AccountServiceClient",
    "AccountServiceError",
    "AccountServiceResponseError",
    "AccountServiceUnavailable",
    "AccountSubscriptionStatus",
    "AccountSummaryResponse",
]


class AccountField(BaseModel):
    """Representation of a single account summary field."""

    value: str | None = Field(None, description="Raw value reported by IB")
    currency: str | None = Field(None, description="Currency associated with the value")


class AccountSummaryResponse(BaseModel):
    """Parsed payload for the account summary endpoint."""

    model_config = ConfigDict(extra="ignore")

    account: str = Field(..., description="Account identifier")
    currency: str | None = Field(None, description="Base currency for the account")
    updated_at: datetime = Field(..., description="Timestamp of the snapshot")
    fields: dict[str, AccountField] = Field(
        default_factory=dict, description="Raw account fields keyed by IB tag"
    )
    metrics: dict[str, float] = Field(
        default_factory=dict,
        description="Numeric metrics mapped from the raw account fields",
    )


class AccountPosition(BaseModel):
    """Representation of a single position snapshot."""

    model_config = ConfigDict(extra="ignore")

    account: str = Field(..., description="Account identifier")
    contract_id: int | None = Field(None, description="IB contract identifier")
    symbol: str | None = Field(None, description="Contract symbol")
    sec_type: str | None = Field(None, description="Security type (STK, FUT, etc.)")
    local_symbol: str | None = Field(None, description="Broker local symbol")
    trading_class: str | None = Field(None, description="Broker trading class")
    exchange: str | None = Field(None, description="Primary exchange")
    primary_exchange: str | None = Field(None, description="Contract primary exchange")
    currency: str | None = Field(None, description="Position currency")
    position: float = Field(..., description="Net position size")
    avg_cost: float = Field(..., description="Average fill cost")
    price_scale: float = Field(1.0, description="Scaling factor applied to avg_cost")
    price_scale_source: str | None = Field(
        None, description="Origin of the price normalisation rule"
    )
    market_price: float | None = Field(
        None,
        description="Latest normalised market price for the position",
    )
    mark_price: float | None = Field(
        None,
        description="Latest normalised mark price for the position",
    )
    unrealized_pnl: float | None = Field(
        None,
        description="Latest computed unrealized PnL for the position",
    )
    loss_started_at: datetime | None = Field(
        None,
        description="Timestamp when unrealized PnL most recently turned negative",
    )
    loss_duration: float | None = Field(
        None,
        description="Continuous duration in seconds that unrealized PnL has been negative",
    )


class AccountPositionsResponse(BaseModel):
    """Parsed payload for the account positions endpoint."""

    model_config = ConfigDict(extra="ignore")

    account: str = Field(..., description="Account identifier")
    currency: str | None = Field(None, description="Base currency for the account")
    updated_at: datetime = Field(..., description="Timestamp of the snapshot")
    positions: list[AccountPosition] = Field(
        default_factory=list, description="Collection of position entries"
    )
    count: int = Field(..., description="Number of positions in the snapshot")


class AccountMarketSubscriptionRecord(BaseModel):
    """Subscription snapshot returned by the account service."""

    model_config = ConfigDict(extra="ignore")

    subscription_id: str | None = Field(
        None, description="Downstream market data subscription identifier"
    )
    symbol: str = Field(..., description="Requested market data symbol")
    owner_id: str | None = Field(
        None, description="Owner identifier used when provisioning the stream"
    )
    streams: Sequence[str | Mapping[str, Any]] | Mapping[str, Any] = Field(
        default_factory=list,
        description="Collection of requested downstream stream types",
    )
    metadata: dict[str, Any] | None = Field(
        None, description="Additional metadata supplied by the account service"
    )
    requested_at: datetime | None = Field(
        None, description="Timestamp when the account service last refreshed the entry"
    )
    source: str | None = Field(
        None, description="Origin identifier recorded by the account service"
    )


class AccountMarketSubscriptionsResponse(BaseModel):
    """Wrapper response for account service market data subscriptions."""

    model_config = ConfigDict(extra="ignore")

    owner_id: str | None = Field(
        None, description="Owner identifier configured for market data requests"
    )
    count: int = Field(0, description="Number of tracked subscription entries")
    updated_at: datetime = Field(
        ..., description="Timestamp when the snapshot was generated"
    )
    items: list[AccountMarketSubscriptionRecord] = Field(
        default_factory=list,
        description="Tracked market data subscription entries",
    )


class AccountSubscriptionStatus(BaseModel):
    """Payload returned by the subscription control endpoints."""

    model_config = ConfigDict(extra="ignore")

    status: str = Field(..., description="Subscription state")
    subscriptions: int = Field(..., description="Active subscription count")


class AccountSubscriptionRequest(BaseModel):
    """Client-identified subscribe/unsubscribe request."""

    model_config = ConfigDict(extra="ignore")

    client_id: str = Field(..., min_length=1, description="Stable client identifier")


class AccountServiceError(RuntimeError):
    """Base exception for account aggregation failures."""


@dataclass(slots=True)
class AccountServiceResponseError(AccountServiceError):
    """Raised when the downstream service responds with a non-success status."""

    status_code: int
    detail: str | None = None

    def __str__(self) -> str:  # pragma: no cover - trivial string repr
        message = self.detail or "Account service returned an error"
        return f"{message} (status={self.status_code})"


class AccountServiceUnavailable(AccountServiceError):
    """Raised when the downstream account service cannot be reached."""


class AccountServiceClient:
    """Thin HTTP client used by the main service to reach the account microservice."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
        retry_attempts: int = 2,
        retry_backoff: float = 0.25,
        retry_max_backoff: float = 2.0,
        readiness_timeout: float = 1.5,
        readiness_retry_backoff: float = 0.5,
        readiness_max_wait: float = 8.0,
        readiness_cache_ttl: float = 1.0,
    ) -> None:
        self._base_url = self.normalize_base_url(base_url)
        self._timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._base_url_resolver = base_url_resolver
        self._base_url_lock = asyncio.Lock()
        self._request_id_manager = ContextRequestIdManager()
        self._retry_attempts = max(0, int(retry_attempts))
        self._retry_backoff = max(0.0, float(retry_backoff))
        self._retry_max_backoff = max(0.0, float(retry_max_backoff))
        self._readiness_timeout = max(0.1, float(readiness_timeout))
        self._readiness_retry_backoff = max(0.1, float(readiness_retry_backoff))
        self._readiness_max_wait = max(
            self._readiness_timeout, float(readiness_max_wait)
        )
        self._readiness_cache_ttl = max(0.0, float(readiness_cache_ttl))
        self._ready_until = 0.0

    async def aclose(self) -> None:
        """Close the underlying HTTP client if it was created."""

        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def base_url(self) -> str:
        """Return the normalized base URL for the downstream service."""

        return self._base_url

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        self._base_url_resolver = resolver

    async def reset(self) -> None:
        """Close the cached client and transport so the instance can be reused."""

        await self.aclose()
        self._transport = None

    async def fetch_summary(self, *, refresh: bool = False) -> AccountSummaryResponse:
        """Fetch the latest account summary snapshot."""

        params = {"refresh": "true"} if refresh else None
        payload = await self._request("GET", "/account/summary", params=params)
        return AccountSummaryResponse.model_validate(payload)

    async def fetch_positions(
        self, *, refresh: bool = False
    ) -> AccountPositionsResponse:
        """Fetch the latest positions snapshot."""

        params = {"refresh": "true"} if refresh else None
        payload = await self._request("GET", "positions", params=params)
        return AccountPositionsResponse.model_validate(payload)

    async def fetch_market_subscriptions(self) -> AccountMarketSubscriptionsResponse:
        """Fetch market data subscriptions tracked by the account service."""

        payload = await self._request("GET", "/market/subscriptions")
        return AccountMarketSubscriptionsResponse.model_validate(payload)

    async def subscribe(
        self, *, client_id: str = "server-account-client"
    ) -> AccountSubscriptionStatus:
        """Request the downstream service to start publishing account updates."""

        payload = await self._request(
            "POST", "/account/subscribe", json={"client_id": client_id}
        )
        return AccountSubscriptionStatus.model_validate(payload)

    async def unsubscribe(
        self, *, client_id: str = "server-account-client"
    ) -> AccountSubscriptionStatus:
        """Request the downstream service to stop publishing account updates."""

        payload = await self._request(
            "POST", "/account/unsubscribe", json={"client_id": client_id}
        )
        return AccountSubscriptionStatus.model_validate(payload)

    async def request_watchlist(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Call the Account-owned watchlist API."""
        return await self._request(method, path, json=dict(body) if body is not None else None)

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
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        await self._maybe_refresh_base_url()
        for attempt in range(self._retry_attempts + 1):
            try:
                await self._wait_until_ready()
                break
            except AccountServiceUnavailable:
                if attempt >= self._retry_attempts:
                    raise
                await self._maybe_refresh_base_url()
                delay = min(
                    self._retry_max_backoff, self._retry_backoff * (2**attempt)
                )
                if delay > 0:
                    await asyncio.sleep(delay)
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
                ),
                refresh_base_url=self._maybe_refresh_base_url,
                retry_attempts=self._retry_attempts,
                retry_backoff=self._retry_backoff,
                retry_max_backoff=self._retry_max_backoff,
            )
        except httpx.RequestError as exc:
            LOGGER.warning(
                "Account service request failed",
                exc_info=exc,
                extra={
                    "account_service.base_url": self._base_url,
                    "account_service.method": method,
                    "account_service.path": path,
                    "account_service.params": params or {},
                },
            )
            raise AccountServiceUnavailable("Account service request failed") from exc

        if response.status_code >= 400:
            detail = self._extract_error_detail(response)
            if (
                response.status_code >= 500
                and detail is not None
                and ("timed out" in detail.lower() or "not ready" in detail.lower())
            ):
                raise AccountServiceUnavailable(detail)
            LOGGER.warning(
                "Account service returned error response",
                extra={
                    "account_service.base_url": self._base_url,
                    "account_service.method": method,
                    "account_service.path": path,
                    "account_service.params": params or {},
                    "account_service.status_code": response.status_code,
                    "account_service.detail": detail,
                    "account_service.url": str(response.request.url),
                },
            )
            raise AccountServiceResponseError(response.status_code, detail)

        try:
            data = response.json()
        except ValueError as exc:
            raise AccountServiceResponseError(
                response.status_code,
                "Account service returned invalid JSON",
            ) from exc

        if not isinstance(data, dict):
            raise AccountServiceResponseError(
                response.status_code,
                "Account service returned an unexpected payload",
            )

        return data

    async def _wait_until_ready(self) -> None:
        self._ready_until = await await_service_readiness(
            ready_until=self._ready_until,
            refresh_base_url=self._maybe_refresh_base_url,
            probe_ready=self._probe_ready,
            readiness_max_wait=self._readiness_max_wait,
            readiness_retry_backoff=self._readiness_retry_backoff,
            readiness_cache_ttl=self._readiness_cache_ttl,
            unavailable_error_factory=lambda: AccountServiceUnavailable(
                "Account service is not ready"
            ),
        )

    async def _send_request(
        self,
        *,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        client = await self._ensure_client()
        return await client.request(
            method,
            path,
            params=params,
            json=json,
            headers=headers,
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
        except Exception:
            return False
        if response.status_code >= 500:
            return False
        try:
            payload = response.json()
        except ValueError:
            return False
        if not isinstance(payload, dict):
            return False
        return str(payload.get("status") or "").strip().lower() == "ok"

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str | None:
        detail: str | None = None
        try:
            payload = response.json()
        except ValueError:
            payload = None

        if isinstance(payload, dict):
            error_detail = payload.get("detail")
            if isinstance(error_detail, str):
                detail = error_detail
        if detail is None:
            detail = response.text or None
        if detail is None:
            detail = f"Account service responded with status {response.status_code}"
        return detail

    @staticmethod
    def normalize_base_url(base_url: str) -> str:
        normalized = base_url.rstrip("/")
        if normalized.lower().endswith("/account"):
            normalized = normalized[: -len("/account")]
        return normalized or "/"

    async def _maybe_refresh_base_url(self) -> None:
        resolver = self._base_url_resolver
        if resolver is None:
            return
        async with self._base_url_lock:
            resolver = self._base_url_resolver
            if resolver is None:
                return
            try:
                resolved = await resolver()
            except Exception:
                LOGGER.exception("Account base URL resolver failed")
                return
            if not isinstance(resolved, str):
                return
            normalized = self.normalize_base_url(resolved)
            if normalized and normalized != self._base_url:
                await self.aclose()
                self._base_url = normalized
                try:
                    LOGGER.info("Account client base URL updated to %s", normalized)
                except Exception:
                    pass
