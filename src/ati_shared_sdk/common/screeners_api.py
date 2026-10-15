"""Typed, discovery-only client for the local Screeners service."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "ScreenerDefinitionList",
    "ScreenerSummaryItem",
    "ScreenerRuntimeSnapshot",
    "ScreenersServiceClient",
    "ScreenersServiceError",
    "ScreenersServiceResponseError",
    "ScreenersServiceUnavailable",
]


class ScreenerDefinitionList(BaseModel):
    """Definition collection used to build reconnect snapshots."""

    model_config = ConfigDict(extra="ignore")

    items: list[dict[str, Any]] = Field(default_factory=list)


class ScreenerRuntimeSnapshot(BaseModel):
    """Gateway-owned snapshot envelope for a single Screener runtime."""

    model_config = ConfigDict(extra="forbid")

    screenerId: str
    runtime: dict[str, Any]


class ScreenerSummaryItem(BaseModel):
    """Dashboard summary composed by the Gateway in one browser request."""

    model_config = ConfigDict(extra="forbid")

    definition: dict[str, Any]
    runtime: dict[str, Any] | None = None


class ScreenersServiceError(RuntimeError):
    """Base error for Screeners service calls."""


class ScreenersServiceUnavailable(ScreenersServiceError):
    """Raised when discovery or transport cannot reach Screeners."""


@dataclass(slots=True)
class ScreenersServiceResponseError(ScreenersServiceError):
    status_code: int
    content: bytes
    content_type: str | None = None


class ScreenersServiceClient:
    """Call Screeners through a service-discovery resolver, never a static URL."""

    def __init__(
        self,
        *,
        base_url_resolver: Callable[[], Awaitable[str | None]],
        timeout: float = 10.0,
        gateway_secret: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url_resolver = base_url_resolver
        self._timeout = timeout
        self._gateway_secret = (gateway_secret or "").strip() or None
        self._transport = transport

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        base_url = await self._base_url_resolver()
        if not base_url:
            raise ScreenersServiceUnavailable(
                "Screeners service endpoint is not registered"
            )
        forwarded_headers = dict(headers or {})
        if self._gateway_secret:
            forwarded_headers["X-Screeners-Gateway-Secret"] = self._gateway_secret
        try:
            async with httpx.AsyncClient(
                base_url=base_url.rstrip("/"),
                timeout=self._timeout,
                transport=self._transport,
            ) as client:
                return await client.request(
                    method,
                    path,
                    params=params,
                    content=content,
                    headers=forwarded_headers or None,
                )
        except httpx.RequestError as exc:
            raise ScreenersServiceUnavailable(
                "Screeners service request failed"
            ) from exc

    async def _get_json(self, path: str, *, headers: Mapping[str, str] | None = None) -> Any:
        response = await self.request("GET", path, headers=headers)
        if response.status_code >= 400:
            raise ScreenersServiceResponseError(
                response.status_code, response.content, response.headers.get("content-type"),
            )
        try:
            return response.json()
        except ValueError as exc:
            raise ScreenersServiceUnavailable("Screeners service returned invalid JSON") from exc

    async def list_definitions(self, *, headers: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
        payload = await self._get_json("/screeners/definitions", headers=headers)
        try:
            return ScreenerDefinitionList.model_validate(payload).items
        except ValueError as exc:
            raise ScreenersServiceUnavailable("Screeners service returned invalid definitions") from exc

    async def get_definition(self, screener_id: str, *, headers: Mapping[str, str] | None = None) -> dict[str, Any]:
        payload = await self._get_json(f"/screeners/definitions/{quote(screener_id, safe='')}", headers=headers)
        if not isinstance(payload, dict):
            raise ScreenersServiceUnavailable("Screeners service returned an invalid definition")
        return payload

    async def runtime_snapshots(self) -> list[ScreenerRuntimeSnapshot]:
        items = await self.summary_items()
        return [
            ScreenerRuntimeSnapshot(
                screenerId=str(item.definition["id"]), runtime=item.runtime
            )
            for item in items
            if item.runtime is not None and item.definition.get("id")
        ]

    async def summary_items(self) -> list[ScreenerSummaryItem]:
        response = await self.request("GET", "/screeners/definitions")
        if response.status_code >= 400:
            raise ScreenersServiceResponseError(
                response.status_code,
                response.content,
                response.headers.get("content-type"),
            )
        try:
            definitions = ScreenerDefinitionList.model_validate(response.json())
        except ValueError as exc:
            raise ScreenersServiceUnavailable(
                "Screeners service returned invalid definition data"
            ) from exc

        summaries: list[ScreenerSummaryItem] = []
        for definition in definitions.items:
            screener_id = str(
                definition.get("id") or definition.get("screener_id") or ""
            ).strip()
            if not screener_id:
                continue
            definition = {**definition, "id": screener_id}
            runtime_response = await self.request(
                "GET", f"/screeners/definitions/{screener_id}/runtime"
            )
            if runtime_response.status_code == 404:
                summaries.append(
                    ScreenerSummaryItem(definition=definition, runtime=None)
                )
                continue
            if runtime_response.status_code >= 400:
                raise ScreenersServiceResponseError(
                    runtime_response.status_code,
                    runtime_response.content,
                    runtime_response.headers.get("content-type"),
                )
            try:
                runtime = runtime_response.json()
            except ValueError as exc:
                raise ScreenersServiceUnavailable(
                    "Screeners service returned invalid runtime data"
                ) from exc
            if not isinstance(runtime, Mapping):
                raise ScreenersServiceUnavailable(
                    "Screeners service returned invalid runtime data"
                )
            summaries.append(
                ScreenerSummaryItem(definition=definition, runtime=dict(runtime))
            )
        return summaries
