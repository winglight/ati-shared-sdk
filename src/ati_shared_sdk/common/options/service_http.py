"""Strict authenticated internal service HTTP; no implicit retries or endpoint fallback."""

from typing import Awaitable, Callable

import httpx

from .account_evidence import account_key
from .canonical import canonical_bytes, strict_json_loads
from .errors import OptionDomainError, require


class OptionServiceHttpClient:
    error_prefix = "OPTIONS_SERVICE"

    def __init__(self, base_url: str, *, service_token: str, client: httpx.AsyncClient | None = None, timeout: float = 10,
                 base_url_resolver: Callable[[], Awaitable[str | None]] | None = None):
        require(bool(base_url or base_url_resolver) and bool(service_token), "SERVICE_AUTH_UNCONFIGURED", "Service endpoint and service credential are required.")
        self._client = client or httpx.AsyncClient(base_url=base_url, timeout=timeout)
        self._owns_client = client is None
        self._token, self._timeout = service_token, timeout
        self._base_url_resolver = base_url_resolver

    async def close(self):
        if self._owns_client:
            await self._client.aclose()

    async def aclose(self):
        await self.close()

    def set_base_url_resolver(self, resolver):
        self._base_url_resolver = resolver

    async def _path(self, path):
        if self._base_url_resolver is None:
            return path
        try:
            endpoint = await self._base_url_resolver()
            url = httpx.URL(endpoint or "")
            if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment:
                raise OptionDomainError(self.error_prefix + "_TRANSPORT_UNAVAILABLE", "Service discovery has no usable endpoint.", status=503)
        except OptionDomainError:
            raise
        except Exception as exc:
            raise OptionDomainError(self.error_prefix + "_TRANSPORT_UNAVAILABLE", "Service discovery is unavailable.", status=503) from exc
        return str(url).rstrip("/") + path

    def _service_error(self, error, status):
        return OptionDomainError(error["code"], error["message"], status=status,
            next_action=error.get("next_action") if isinstance(error.get("next_action"), str) else None)

    async def _response(self, path, target, body=None, *, expected_status=200, query_params=None, timeout=None, accept=None):
        path = await self._path(path)
        headers = {"Authorization": "Bearer " + self._token, "Content-Type": "application/json"}
        if accept is not None:
            headers["Accept"] = accept
        try:
            if body is not None:
                response = await self._client.post(path, content=canonical_bytes(body), headers=headers, timeout=self._timeout if timeout is None else timeout, follow_redirects=False)
            else:
                params = {**(query_params or {}), **target.model_dump(mode="json"), "execution_target": account_key(target)}
                response = await self._client.get(path, params=params, headers=headers, timeout=self._timeout if timeout is None else timeout, follow_redirects=False)
        except httpx.TransportError as exc:
            raise OptionDomainError(self.error_prefix + "_TRANSPORT_UNAVAILABLE", "Service control response is unavailable.", status=503) from exc
        try:
            payload = strict_json_loads(response.content)
        except OptionDomainError as exc:
            raise OptionDomainError(self.error_prefix + "_RESPONSE_INVALID", "Service did not return strict JSON.", status=502) from exc
        if response.status_code >= 400:
            error = payload.get("error") if isinstance(payload, dict) else None
            if not isinstance(error, dict) or not isinstance(error.get("code"), str) or not isinstance(error.get("message"), str):
                raise OptionDomainError(self.error_prefix + "_RESPONSE_INVALID", "Service returned an invalid error envelope.", status=502)
            raise self._service_error(error, response.status_code)
        if response.status_code != expected_status:
            raise OptionDomainError(self.error_prefix + "_RESPONSE_INVALID", "Unexpected Service control response status.", status=502)
        return payload
