import asyncio
from copy import deepcopy

import httpx
import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.canonical import canonical_bytes, strict_json_loads
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from ati_shared_sdk.common.options.orders_control import WriterLease, WriterLeaseClaim, WriterLeaseRenew

TARGET = ExecutionTarget(account_id="account", broker="ALPACA", environment="PAPER", profile_id="profile", expected_generation=1)
CLAIM = WriterLeaseClaim(context=TARGET, guardian_instance_id="guardian", command_id="command", expected_epoch=0)
RENEW = WriterLeaseRenew(context=TARGET, guardian_instance_id="guardian", command_id="heartbeat", guardian_epoch=1)
RESULT = WriterLease(execution_target=TARGET, protection_session_id="session", guardian_instance_id="guardian", guardian_epoch=1,
                     expires_at="2026-10-05T14:00:15Z", resource_version=1).model_dump(mode="json")


def test_typed_lease_transport_preserves_exact_scope_command_and_explicit_service_credential():
    async def scenario():
        calls = []
        async def handle(request):
            calls.append(request)
            assert request.headers["authorization"] == "Bearer " + "r" * 32
            return httpx.Response(200, content=canonical_bytes(RESULT))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://orders") as http:
            client = OptionOrdersClient("http://orders", service_token="r" * 32, client=http)
            assert (await client.claim_writer("session", CLAIM)).guardian_epoch == 1
            assert (await client.renew_writer("session", RENEW)).guardian_epoch == 1
            assert (await client.writer_lease("session", TARGET)).execution_target == TARGET
            assert strict_json_loads(calls[0].content) == CLAIM.model_dump(mode="json")
            assert strict_json_loads(calls[1].content) == RENEW.model_dump(mode="json")
            assert calls[2].url.params["account_id"] == TARGET.account_id
            await client.close()
            assert not http.is_closed  # caller retains ownership of injected client
    asyncio.run(scenario())


@pytest.mark.parametrize("field", ["account", "profile", "session", "owner", "epoch", "unknown", "float", "duplicates", "status", "bad-json", "error-shape"])
def test_malformed_or_mismatched_orders_response_cannot_establish_writer_authority(field):
    async def scenario():
        body = deepcopy(RESULT)
        if field == "account": body["execution_target"]["account_id"] = "other"
        if field == "profile": body["execution_target"]["profile_id"] = "other"
        if field == "session": body["protection_session_id"] = "other"
        if field == "owner": body["guardian_instance_id"] = "other"
        if field == "epoch": body["guardian_epoch"] = 3
        if field == "unknown": body["authorized_to_trade"] = True
        content = canonical_bytes(body)
        if field == "float": content = content.replace(b'"guardian_epoch":1', b'"guardian_epoch":1.0')
        if field == "duplicates": content = b'{"guardian_epoch":1,"guardian_epoch":2}'
        if field == "bad-json": content = b'<html>error</html>'
        status = 202 if field == "status" else 503 if field == "error-shape" else 200
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(status, content=content)), base_url="http://orders") as http:
            client = OptionOrdersClient("http://orders", service_token="r" * 32, client=http)
            with pytest.raises(OptionDomainError, match="ORDERS_CONTROL_RESPONSE_INVALID") as exc:
                await client.claim_writer("session", CLAIM)
            assert exc.value.status == 502
    asyncio.run(scenario())


def test_lease_receipt_can_retain_a_previous_connection_on_the_same_account():
    async def scenario():
        body = deepcopy(RESULT)
        body["execution_target"]["expected_generation"] = 2
        transport = httpx.MockTransport(lambda request: httpx.Response(200, content=canonical_bytes(body)))
        async with httpx.AsyncClient(transport=transport, base_url="http://orders") as http:
            client = OptionOrdersClient("http://orders", service_token="r" * 32, client=http)
            result = await client.claim_writer("session", CLAIM)
            assert result.execution_target.expected_generation == 2

    asyncio.run(scenario())


def test_transport_timeout_does_not_retry_or_invent_new_command():
    async def scenario():
        calls = []
        def handle(request):
            calls.append(request)
            raise httpx.ReadTimeout("fixture lost response")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://orders") as http:
            client = OptionOrdersClient("http://orders", service_token="r" * 32, client=http)
            with pytest.raises(OptionDomainError, match="ORDERS_CONTROL_TRANSPORT_UNAVAILABLE"):
                await client.claim_writer("session", CLAIM)
            assert len(calls) == 1 and strict_json_loads(calls[0].content)["command_id"] == "command"
    asyncio.run(scenario())


def test_domain_conflicts_keep_original_code_and_http_status():
    async def scenario():
        error = OptionDomainError("WRITER_FENCED", "Writer changed", status=409)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(409, json=error.response("fixture"))), base_url="http://orders") as http:
            client = OptionOrdersClient("http://orders", service_token="r" * 32, client=http)
            with pytest.raises(OptionDomainError, match="WRITER_FENCED") as exc:
                await client.renew_writer("session", RENEW)
            assert exc.value.status == 409
    asyncio.run(scenario())


def test_shared_envelopes_reject_implicit_context_numeric_coercion_and_extra_authority():
    for change in ({"guardian_epoch": True}, {"guardian_epoch": 1.0}, {"guardian_epoch": 0}, {"guardian_epoch": 2**53}, {"authorized": True}):
        with pytest.raises((ValidationError, OptionDomainError)):
            WriterLeaseRenew.model_validate({**RENEW.model_dump(mode="json"), **change})
    with pytest.raises((ValidationError, OptionDomainError)):
        WriterLeaseClaim.model_validate({"guardian_instance_id": "guardian", "command_id": "command"})
