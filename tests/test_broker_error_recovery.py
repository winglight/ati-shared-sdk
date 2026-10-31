import httpx
import pytest
from datetime import datetime,timezone
from unittest.mock import AsyncMock

from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from algo_trader_broker_sdk.errors import BrokerError, BrokerConnectionError, is_transport_failure


@pytest.mark.parametrize('recovery,transport', [('WAIT_SOURCE',False), ('RECONNECT_STREAM',True)])
def test_503_preserves_adapter_recovery_instead_of_promoting_business_rejection(recovery,transport):
    response = httpx.Response(503,json={'code':'broker_market_data_error','message':'native error',
        'details':{'recovery':recovery,'nativeCode':1234}})
    with pytest.raises(BrokerError) as result:
        BrokerRunnerClient._handle_response(response)
    assert not isinstance(result.value,BrokerConnectionError)
    assert result.value.details['nativeCode'] == 1234
    assert is_transport_failure(result.value) is transport


def test_explicit_connection_failure_remains_transport_error():
    with pytest.raises(BrokerConnectionError):
        BrokerRunnerClient._handle_response(httpx.Response(503,json={'code':'broker_connection_error','message':'offline'}))


@pytest.mark.asyncio
async def test_calendar_client_forwards_opaque_contract_to_own_runner():
    client = BrokerRunnerClient(object())
    client._post = AsyncMock(return_value=[{'normalized':'native-window'}])
    now = datetime(2026,11,27,15,tzinfo=timezone.utc)
    assert await client.request_session_calendar({'opaqueContractKey':'native'},symbol='SPY',session='RTH',timestamp=now) == [{'normalized':'native-window'}]
    client._post.assert_awaited_once_with('/broker/contracts/session-calendar',dict(contract={'opaqueContractKey':'native'},
        symbol='SPY',session='RTH',session_profile=None,timestamp=now.isoformat()))

@pytest.mark.parametrize('status', [409, 422, 503])
def test_runner_domain_error_envelope_retains_reason_and_is_not_transport_failure(status):
    from ati_shared_sdk.common.options.errors import OptionDomainError
    payload = OptionDomainError('ACCOUNT_REGISTRY_UNAVAILABLE', 'Selected account binding is unavailable.').response('request-123')
    with pytest.raises(BrokerError) as result:
        BrokerRunnerClient._handle_response(httpx.Response(status, json=payload))
    error = result.value
    assert error.code == 'ACCOUNT_REGISTRY_UNAVAILABLE'
    assert str(error) == 'Selected account binding is unavailable.'
    assert error.details['correlation_id'] == 'request-123'
    assert error.details['retryable'] is False
    assert error.details['payload'] == payload
    assert not is_transport_failure(error)

@pytest.mark.asyncio
async def test_execution_preparation_port_contains_business_fields_only():
    client=BrokerRunnerClient(object())
    client._post=AsyncMock(return_value={'orderType':'MKT'})
    assert await client.prepare_execution(contract={'symbol':'MNQ','secType':'FUT'},instrument_id='conid:1',
        side='SELL',position_effect='OPEN')=={'orderType':'MKT'}
    client._post.assert_awaited_once_with('/broker/execution/prepare', {
        'contract':{'symbol':'MNQ','secType':'FUT'},'instrument_id':'conid:1',
        'side':'SELL','position_effect':'OPEN','preferences':None})
