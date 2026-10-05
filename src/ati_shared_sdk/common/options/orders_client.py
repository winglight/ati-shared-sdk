"""Typed private Orders control client; explicit service token, no write retries."""

from urllib.parse import quote

import httpx
from pydantic import ValidationError

from .account_evidence import account_key
from .canonical import canonical_bytes, strict_json_loads
from .errors import OptionDomainError, require
from .models import ExecutionTarget
from .orders_control import WriterLease, WriterLeaseClaim, WriterLeaseRenew


class OptionOrdersClient:
    def __init__(self, base_url: str, *, service_token: str, client: httpx.AsyncClient | None = None, timeout: float = 10):
        require(bool(base_url) and bool(service_token), "SERVICE_AUTH_UNCONFIGURED", "Orders URL and service credential are required.")
        self._client = client or httpx.AsyncClient(base_url=base_url, timeout=timeout)
        self._owns_client = client is None
        self._token, self._timeout = service_token, timeout

    async def close(self):
        if self._owns_client:
            await self._client.aclose()

    async def _request(self, session_id, target, operation=None, request=None):
        require(type(session_id) is str and 0 < len(session_id) <= 128 and session_id == session_id.strip(),
                "WRITER_REQUEST_INVALID", "A bounded protection session ID is required.")
        path = "/internal/options/v1/order-groups/protection-leases/" + quote(session_id, safe="")
        headers = {"Authorization": "Bearer " + self._token, "Content-Type": "application/json"}
        try:
            if operation:
                response = await self._client.post(path + "/" + operation, content=canonical_bytes(request.model_dump(mode="json")),
                    headers=headers, timeout=self._timeout)
            else:
                params = {**target.model_dump(mode="json"), "execution_target": account_key(target)}
                response = await self._client.get(path, params=params, headers=headers, timeout=self._timeout)
        except httpx.TransportError as exc:
            # For writes, the caller retains the same command ID and queries or
            # replays it explicitly; a timeout never means the write failed.
            raise OptionDomainError("ORDERS_CONTROL_TRANSPORT_UNAVAILABLE", "Orders control response is unavailable.", status=503) from exc
        try:
            payload = strict_json_loads(response.content)
        except OptionDomainError as exc:
            raise OptionDomainError("ORDERS_CONTROL_RESPONSE_INVALID", "Orders did not return strict JSON.", status=502) from exc
        if response.status_code >= 400:
            error = payload.get("error") if isinstance(payload, dict) else None
            if not isinstance(error, dict) or not isinstance(error.get("code"), str) or not isinstance(error.get("message"), str):
                raise OptionDomainError("ORDERS_CONTROL_RESPONSE_INVALID", "Orders returned an invalid error envelope.", status=502)
            raise OptionDomainError(error["code"], error["message"], status=response.status_code)
        if response.status_code != 200:
            raise OptionDomainError("ORDERS_CONTROL_RESPONSE_INVALID", "Unexpected Orders control response status.", status=502)
        try:
            result = WriterLease.model_validate(payload)
            require(result.execution_target == target and result.protection_session_id == session_id,
                    "EXECUTION_TARGET_CHANGED", "Orders returned another lease scope.")
            if request:
                require(result.guardian_instance_id == request.guardian_instance_id, "WRITER_FENCED", "Orders returned another writer.")
                if operation == "renew":
                    require(result.guardian_epoch == request.guardian_epoch, "WRITER_FENCED", "Orders returned another writer epoch.")
                elif request.expected_epoch is not None:
                    require(result.guardian_epoch in {max(1, request.expected_epoch), request.expected_epoch + 1},
                            "WRITER_FENCED", "Orders returned an unexpected claim epoch.")
        except (ValidationError, OptionDomainError) as exc:
            raise OptionDomainError("ORDERS_CONTROL_RESPONSE_INVALID", "Orders returned an invalid or mismatched writer lease.", status=502) from exc
        return result

    async def claim_writer(self, session_id: str, request: WriterLeaseClaim) -> WriterLease:
        require(type(request) is WriterLeaseClaim, "WRITER_REQUEST_INVALID", "Expected a typed writer claim.")
        checked = WriterLeaseClaim.model_validate(request.model_dump(mode="json"))
        return await self._request(session_id, checked.context, "claim", checked)

    async def renew_writer(self, session_id: str, request: WriterLeaseRenew) -> WriterLease:
        require(type(request) is WriterLeaseRenew, "WRITER_REQUEST_INVALID", "Expected a typed writer renewal.")
        checked = WriterLeaseRenew.model_validate(request.model_dump(mode="json"))
        return await self._request(session_id, checked.context, "renew", checked)

    async def writer_lease(self, session_id: str, target: ExecutionTarget) -> WriterLease:
        checked = ExecutionTarget.model_validate(target.model_dump(mode="json"))
        return await self._request(session_id, checked)
