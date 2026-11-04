import httpx
import pytest

from ati_shared_sdk.common.strategy_orders_api import AsyncOrdersClient, OrdersClientResponseError


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['Submitted', 'Rejected', 'Filled', 'Cancelled'])
async def test_order_detail_reads_retained_state_without_execution_context(status):
    calls = []
    def handler(request):
        if request.url.path == '/healthz':
            return httpx.Response(200, json={'status': 'ok'})
        calls.append(request)
        return httpx.Response(200, json={'order': {'id': 653, 'status': status}})
    client = AsyncOrdersClient('http://orders', transport=httpx.MockTransport(handler))
    try:
        assert await client.get_order(653) == {'id': 653, 'status': status}
        assert len(calls) == 1 and calls[0].method == 'GET'
        assert calls[0].url.path == '/orders/653'
        assert 'X-Spec-Exit-Scope' not in calls[0].headers
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('supported', [True, False])
async def test_spec_exit_capability_is_read_only_and_preserves_supported_false(supported):
    calls = []
    async def handler(request):
        if request.url.path == '/healthz':
            return httpx.Response(200, json={'status': 'ok'})
        calls.append(request)
        return httpx.Response(200, json={'specExitAdmission': {'supported': supported, 'version': 'v1'}})
    client = AsyncOrdersClient('http://orders', transport=httpx.MockTransport(handler))
    try:
        assert await client.spec_exit_admission_capability() == {'supported': supported, 'version': 'v1'}
        assert len(calls) == 1
        assert calls[0].method == 'GET'
        assert calls[0].url.path == '/orders'
        assert calls[0].url.params['include_spec_exit_capability'] == 'true'
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_spec_exit_capability_rejects_non_mapping_response():
    async def handler(request):
        return httpx.Response(200, json={'status': 'ok'} if request.url.path == '/healthz' else [])
    client = AsyncOrdersClient('http://orders', transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(OrdersClientResponseError):
            await client.spec_exit_admission_capability()
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_existing_order_detail_scope_stays_out_of_url_and_requires_verified_marker():
    import json
    calls = []
    scope = {'expected_account': 'DU123', 'expected_contract_id': 987,
             'expected_deployment_id': 38, 'expected_workflow_id': 'wf', 'expected_spec_hash': 'hash'}
    async def handler(request):
        if request.url.path == '/healthz':
            return httpx.Response(200, json={'status': 'ok'})
        calls.append(request)
        return httpx.Response(200, json={'order': {'id': 41}, 'scopeVerified': 'spec-exit.v1'})
    client = AsyncOrdersClient('http://orders', transport=httpx.MockTransport(handler))
    try:
        assert await client.get_order_for_spec_exit(41, scope) == {'id': 41, 'scopeVerified': 'spec-exit.v1'}
        assert calls[0].url.path == '/orders/41'
        assert not calls[0].url.query
        assert 'DU123' not in str(calls[0].url)
        assert json.loads(calls[0].headers['X-Spec-Exit-Scope']) == scope
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('payload', [{'order': {'id': 41}}, {'order': {'id': 41}, 'scopeVerified': 'old'},
                                    {'scopeVerified': 'spec-exit.v1'}])
async def test_old_or_malformed_detail_server_cannot_silently_skip_scope_verification(payload):
    async def handler(request):
        return httpx.Response(200, json={'status': 'ok'} if request.url.path == '/healthz' else payload)
    client = AsyncOrdersClient('http://orders', transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(OrdersClientResponseError, match='Unverified'):
            await client.get_order_for_spec_exit(41, {'expected_account': 'DU123'})
    finally:
        await client.aclose()
