import asyncio

import httpx
import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.options.activity_backfill import ActivityBackfillRequest, ActivityBackfillProgress
from ati_shared_sdk.common.options.activity_backfill import ActivityInterpretRequest
from ati_shared_sdk.common.options.canonical import canonical_bytes
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget

TARGET = ExecutionTarget(broker="ALPACA", environment="PAPER", account_id="account", profile_id="profile", expected_generation=1)


def query():
    return ActivityBackfillRequest(context=TARGET, scan_id="fixture", range_start="2026-10-01T00:00:00Z",
        range_end="2026-10-04T00:00:00Z", page_budget=2)


@pytest.mark.parametrize("change", [dict(page_budget=True), dict(page_budget=11), dict(cursor="skip"),
    dict(range_start="2026-01-01T00:00:00Z"), dict(range_start="2026-10-04T00:00:00Z"),
    dict(range_end="2026-10-04T00:00:00+00:00"), dict(scan_id=""), dict(context={})])
def test_backfill_request_cannot_bypass_bounds_or_control_native_cursor(change):
    with pytest.raises((ValidationError, OptionDomainError)):
        ActivityBackfillRequest.model_validate({**query().model_dump(mode="json"), **change})


@pytest.mark.parametrize("case", ["good", "scope", "scan", "complete", "missing-reasons", "float", "transport", "no-auth"])
def test_authenticated_backfill_client_rejects_false_completeness_scope_changes_and_does_not_retry(case):
    async def scenario():
        calls = []
        body = dict(context=TARGET.model_dump(mode="json"), scan_id="fixture", query_hash="a" * 64,
            pages_indexed=2, records_indexed=99, pagination_exhausted=True, source_complete=False, unresolved_refs=["ACTIVITY_NORMALIZATION_PENDING"])
        if case == "scope": body["context"]["expected_generation"] = 2
        if case == "scan": body["scan_id"] = "another"
        if case == "complete": body["source_complete"] = True
        if case == "missing-reasons": body["unresolved_refs"] = []
        if case == "float": body["pages_indexed"] = 2.5
        def handler(request):
            calls.append(request)
            assert request.url.path == "/broker/options/v1/activities/backfill"
            assert request.headers["authorization"] == "Bearer " + "d" * 32
            if case == "transport": raise httpx.ReadTimeout("fixture response lost")
            return httpx.Response(200, content=canonical_bytes(body))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://runner") as http:
            client = BrokerRunnerClient(object(), options_service_token=None if case == "no-auth" else "d" * 32)
            async def connected(): return http
            client._ensure_client = connected
            if case == "good":
                assert await client.backfill_option_activities(query()) == ActivityBackfillProgress(**body)
            else:
                with pytest.raises(OptionDomainError): await client.backfill_option_activities(query())
        assert len(calls) == (0 if case == "no-auth" else 1)
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["good", "scope", "limit", "complete", "transport"])
def test_typed_interpretation_client_limits_authority_and_does_not_retry(case):
    async def scenario():
        calls = []
        body = dict(context=TARGET.model_dump(mode="json"), attempted=1, published=1, non_option=0, pending=2, source_complete=False)
        if case == "scope": body["context"]["account_id"] = "other"
        if case == "limit": body["attempted"] = 2
        if case == "complete": body["source_complete"] = True
        def handler(request):
            calls.append(request)
            assert request.url.path == "/broker/options/v1/activities/interpret"
            if case == "transport": raise httpx.ReadTimeout("fixture lost response")
            return httpx.Response(200, content=canonical_bytes(body))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://runner") as http:
            client = BrokerRunnerClient(object(), options_service_token="d" * 32)
            async def connected(): return http
            client._ensure_client = connected
            request = ActivityInterpretRequest(context=TARGET, limit=1)
            if case == "good": assert (await client.interpret_option_activities(request)).published == 1
            else:
                with pytest.raises(OptionDomainError): await client.interpret_option_activities(request)
        assert len(calls) == 1
    asyncio.run(scenario())
