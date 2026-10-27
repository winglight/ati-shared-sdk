import json
from unittest.mock import AsyncMock
import pytest
from ati_shared_sdk.common.account_risk_routing import resolve_account_risk_scope


@pytest.mark.asyncio
@pytest.mark.parametrize('metadata,expected', [
    ({'broker_account_id':'A'},'active'),
    ({'routing_broker_account_id':'A','broker_account_id':'legacy'},'active'),
    ({'broker_account_id':'B'},'account:A'),
    ({'identity_verified':True},'account:A'),
    ([], 'account:A'),
])
async def test_missing_index_only_uses_matching_trusted_account_metadata(metadata,expected):
    values={'risk:global:active_scope':b'active','risk:global:scope_identity:active':json.dumps(metadata)}
    client=AsyncMock(); client.get.side_effect=lambda key:values.get(key)
    assert await resolve_account_risk_scope(client,'A')==expected


@pytest.mark.asyncio
async def test_registered_index_never_redirects_to_other_active_account():
    values={'risk:global:broker_account_scope:A':b'scope-A','risk:global:active_scope':'scope-B'}
    client=AsyncMock();client.get.side_effect=lambda key:values.get(key)
    assert await resolve_account_risk_scope(client,'A')=='scope-A'
    assert client.get.await_count==1


@pytest.mark.asyncio
async def test_empty_target_is_not_an_active_account_fallback():
    client=AsyncMock()
    assert await resolve_account_risk_scope(client,' ' ) is None
    client.get.assert_not_awaited()

@pytest.mark.asyncio
async def test_clear_unknown_transport_result_is_not_automatically_retried():
    from ati_shared_sdk.common.risk_api import RiskServiceClient
    client = object.__new__(RiskServiceClient)
    client._request = AsyncMock(side_effect=TimeoutError('response unknown'))
    with pytest.raises(TimeoutError):
        await client.clear_global_halt('A', expected_scope_hash='scope',
                                      expected_halt_state_hash='state', reset_request_id='request')
    client._request.assert_awaited_once_with(
        'POST', '/risk/global-halt/clear',
        params={'broker_account_id':'A','expected_scope_hash':'scope',
                'expected_halt_state_hash':'state','reset_request_id':'request'}, retry_attempts=0)
