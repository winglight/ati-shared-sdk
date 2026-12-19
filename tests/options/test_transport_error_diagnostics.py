import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import httpx
import pytest
from ati_shared_sdk.app_logging.context import bind_request_id
from ati_shared_sdk.common.broker.options_client import OptionsReadClientMixin
from ati_shared_sdk.common.options.errors import OptionDomainError

@pytest.mark.parametrize('path', ['/history', '/underlying/history', '/snapshots', '/context/current', '/guard'])
@pytest.mark.parametrize('error_type,label', [(httpx.ReadTimeout,'READ_TIMEOUT'), (httpx.ConnectTimeout,'CONNECT_TIMEOUT'), (httpx.ConnectError,'CONNECT_ERROR'), (httpx.PoolTimeout,'POOL_TIMEOUT'), (httpx.RemoteProtocolError,'REMOTE_PROTOCOL_ERROR')])
def test_read_diagnostics_are_allowlisted_and_never_retry(path,error_type,label):
    async def run():
        remote=OptionsReadClientMixin()
        remote._options_service_token='private-fixture-token'
        remote._timeout=5
        client=SimpleNamespace(post=AsyncMock(side_effect=error_type('https://private-host/?token=secret account=private')))
        remote._ensure_client=AsyncMock(return_value=client)
        with bind_request_id('orders-request'), pytest.raises(OptionDomainError) as caught:
            await remote._options_http(path, {})
        error=caught.value.response('correlation')['error']
        assert error['code']=='BROKER_OPTIONS_TRANSPORT_UNAVAILABLE'
        assert label in error['message']
        assert error['retryable'] is False
        assert 'verify any state-changing outcome' in error['next_action']
        assert 'secret' not in str(error) and 'private' not in str(error)
        client.post.assert_awaited_once()
        assert client.post.await_args.kwargs['headers']['X-Request-ID'] == 'orders-request'
    asyncio.run(run())

@pytest.mark.parametrize('path', ['/context','/quotes/subscriptions','/orders','/control','/history/not-allowlisted'])
def test_mutations_and_unknown_paths_keep_generic_fail_closed_semantics(path):
    async def run():
        remote=OptionsReadClientMixin(); remote._options_service_token='fixture';remote._timeout=5
        client=SimpleNamespace(post=AsyncMock(side_effect=httpx.ReadTimeout('sensitive')))
        remote._ensure_client=AsyncMock(return_value=client)
        with pytest.raises(OptionDomainError) as caught: await remote._options_http(path,{})
        wire=caught.value.response('correlation')['error']
        assert wire['message']=='Options read transport is unavailable.'
        assert wire['retryable'] is False
        client.post.assert_awaited_once()
    asyncio.run(run())

def test_default_domain_and_state_changing_errors_are_not_retryable():
    for code in ['INPUT_INVALID','BROKER_OPTIONS_TRANSPORT_UNAVAILABLE','OPTION_CATALOG_BUSY','COMMAND_OUTCOME_UNKNOWN']:
        wire=OptionDomainError(code,'original').response('c')['error']
        assert wire['retryable'] is False
        assert ('Review the rejected input' in wire['next_action']) == (code not in {'BROKER_OPTIONS_TRANSPORT_UNAVAILABLE','OPTION_CATALOG_BUSY'})

def test_hints_survive_code_only_remote_error_reconstruction():
    for code in ['BROKER_OPTIONS_TRANSPORT_UNAVAILABLE','OPTION_CATALOG_BUSY']:
        origin=OptionDomainError(code,'source message',status=503,next_action='source-specific hint')
        wire=origin.response('source')['error']
        propagated=OptionDomainError(wire['code'],wire['message'],status=503).response('peer')['error']
        assert propagated['retryable'] is False
        assert 'Review the rejected input' not in propagated['next_action']
        assert 'before' in propagated['next_action']
