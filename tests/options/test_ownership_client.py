import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import httpx
import pytest

from ati_shared_sdk.common.options.account_evidence import OrdersOwnershipEvidence, account_key
from ati_shared_sdk.common.options.canonical import canonical_bytes, digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.order_events import native_order_reference
from ati_shared_sdk.common.options.orders_client import OptionOrdersClient
from tests.options.test_orders_control import TARGET


EVIDENCE = OrdersOwnershipEvidence(execution_target=TARGET, checkpoint="checkpoint", as_of="2026-10-05T14:00:00Z",
    complete=False, lots=[], allocated_lifecycle_refs=[], unresolved_order_refs=["unknown"], quality_reasons=["ORDER_STATE_UNRESOLVED"])


def test_ownership_transport_preserves_explicit_scope_incomplete_evidence_and_service_identity():
    async def scenario():
        def handle(request):
            assert request.url.path == "/internal/options/v1/ownership" and request.method == "GET"
            assert request.headers["authorization"] == "Bearer " + "a" * 32
            assert request.url.params["execution_target"] == account_key(TARGET)
            assert request.url.params["profile_id"] == TARGET.profile_id
            assert request.url.params["expected_generation"] == "1"
            return httpx.Response(200, content=canonical_bytes(EVIDENCE.model_dump(mode="json")))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://orders") as http:
            client = OptionOrdersClient("http://orders", service_token="a" * 32, client=http)
            assert await client.option_ownership(TARGET) == EVIDENCE
            await client.aclose()
            assert not http.is_closed
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["account", "broker", "environment", "profile", "generation", "extra", "complete", "float", "duplicates"])
def test_malformed_ownership_cannot_become_account_evidence(case):
    async def scenario():
        value = deepcopy(EVIDENCE.model_dump(mode="json"))
        changes = {"account": ("account_id", "other"), "broker": ("broker", "IBKR"), "environment": ("environment", "LIVE"),
                   "profile": ("profile_id", "other"), "generation": ("expected_generation", 2)}
        if case in changes:
            field, changed = changes[case]
            value["execution_target"][field] = changed
        if case == "extra": value["allow_trading"] = True
        if case == "complete": value["complete"] = True
        content = canonical_bytes(value)
        if case == "float": content = content.replace(b'"expected_generation":1', b'"expected_generation":1.0')
        if case == "duplicates": content = b'{"complete":true,"complete":false}'
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=content)), base_url="http://orders") as http:
            with pytest.raises(OptionDomainError, match="ORDERS_CONTROL_RESPONSE_INVALID"):
                await OptionOrdersClient("http://orders", service_token="a" * 32, client=http).option_ownership(TARGET)
    asyncio.run(scenario())


def test_discovery_is_lazy_refreshes_without_stale_endpoint_fallback_and_does_not_retry():
    async def scenario():
        calls = []
        def handle(request):
            calls.append(request.url.host)
            if request.url.host == "offline": raise httpx.ReadTimeout("fixture")
            return httpx.Response(200, content=canonical_bytes(EVIDENCE.model_dump(mode="json")))
        resolver = AsyncMock(side_effect=["http://one", "http://two", None, "http://offline"])
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = OptionOrdersClient("", service_token="a" * 32, client=http, base_url_resolver=resolver)
            resolver.assert_not_awaited()
            assert await client.option_ownership(TARGET) == EVIDENCE
            assert await client.option_ownership(TARGET) == EVIDENCE
            for _ in range(2):
                with pytest.raises(OptionDomainError, match="ORDERS_CONTROL_TRANSPORT_UNAVAILABLE"):
                    await client.option_ownership(TARGET)
            assert calls == ["one", "two", "offline"] and resolver.await_count == 4
    asyncio.run(scenario())


def test_native_order_reference_is_stable_across_profiles_but_not_accounts_or_native_sessions():
    initial = native_order_reference(TARGET, "ib-client7-sessionA", "17")
    assert len(initial) <= 128 and initial.startswith("order_")
    assert native_order_reference(TARGET.model_copy(update={"profile_id": "changed", "expected_generation": 9}), "ib-client7-sessionA", "17") == initial
    assert native_order_reference(TARGET.model_copy(update={"account_id": "other"}), "ib-client7-sessionA", "17") != initial
    assert native_order_reference(TARGET, "ib-client7-sessionB", "17") != initial
    assert native_order_reference(TARGET, "ib-client7-sessionA", "17::full") != initial


def test_empty_quality_extension_does_not_change_old_evidence_wire():
    value = EVIDENCE.model_dump(mode="json")
    del value["quality_reasons"]
    assert OrdersOwnershipEvidence.model_validate(value).model_dump(mode="json") == value


def test_order_identity_transport_retains_exact_scope_and_rejects_foreign_echo():
    from ati_shared_sdk.common.options.order_identity import OrderIdentityQuery
    async def scenario():
        query = OrderIdentityQuery(context=TARGET, protection_session_id='session', basket_id='basket',
            round_id='round', plan_hash='a'*64, order_group_id='group')
        foreign = False
        def handle(request):
            assert request.method == 'POST' and request.url.path == '/internal/options/v1/order-groups/identity'
            assert request.content == canonical_bytes(query.model_dump(mode='json'))
            wire = dict(query=query.model_dump(mode='json'), client_order_ref=None, links=[], as_of='2026-10-05T14:00:00Z')
            if foreign:
                wire['query']['order_group_id'] = 'foreign'
            return httpx.Response(200, content=canonical_bytes(dict(wire, checkpoint=digest(wire))))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url='http://orders') as http:
            client = OptionOrdersClient('http://orders', service_token='o'*32, client=http)
            assert (await client.order_identity(query)).query == query
            foreign = True
            with pytest.raises(OptionDomainError, match='ORDER_IDENTITY_RESPONSE_INVALID'):
                await client.order_identity(query)
    asyncio.run(scenario())


def test_research_history_accepts_an_older_orders_peer_on_the_same_request():
    from ati_shared_sdk.common.options.protection import ProtectionOrdersQuery
    from ati_shared_sdk.common.options.research_evidence import RESEARCH_GROUP_HISTORY_MEDIA_TYPE

    async def scenario():
        query = ProtectionOrdersQuery(context=TARGET, protection_session_id='session', basket_id='basket',
                                      round_id='round', plan_hash='a'*64)
        ownership = dict(query=query.model_dump(mode='json'), ownership=EVIDENCE.model_dump(mode='json'),
                         financial_sequence=0, raw_sequence=0, groups=[], lots=[])
        evidence = dict(protection=dict(ownership, checkpoint=digest(ownership)), fills=[], fee_revisions=[])
        calls = []
        def handle(request):
            calls.append(request.headers['accept'])
            assert request.url.path == '/internal/options/v1/order-groups/research-snapshot'
            assert request.content == canonical_bytes(query.model_dump(mode='json'))
            return httpx.Response(200, content=canonical_bytes(dict(evidence, checkpoint=digest(evidence))))
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url='http://orders') as http:
            client = OptionOrdersClient('http://orders', service_token='o'*32, client=http)
            assert not (await client.research_snapshot(query, include_group_history=True)).group_history
            assert not (await client.research_snapshot(query)).group_history
        assert calls == [RESEARCH_GROUP_HISTORY_MEDIA_TYPE, '*/*']
    asyncio.run(scenario())
