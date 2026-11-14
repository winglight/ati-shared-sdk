"""Retain actionable original domain errors without retries or flag changes."""
import httpx
import pytest

from ati_shared_sdk.common.broker.client import BrokerRunnerClient
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.service_http import OptionServiceHttpClient


@pytest.mark.asyncio
@pytest.mark.parametrize('kind',['service','runner'])
@pytest.mark.parametrize('hint',['Original CLOSE refused; inspect current profile component gaps.',None,{'not':'text'}])
async def test_domain_next_action_survives_both_native_http_transports(kind,hint):
    calls=[]
    payload=dict(error=dict(code='BROKER_OPTIONS_CONTRACT_INVALID',message='Original broker CLOSE201 refused.'))
    if hint is not None:payload['error']['next_action']=hint
    def reply(request):
        calls.append(request)
        return httpx.Response(422,json=payload)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply),base_url='http://fixture') as http:
        if kind=='service':
            remote=OptionServiceHttpClient('http://fixture',service_token='t'*32,client=http)
            invoke=lambda:remote._response('/read',None,{})
        else:
            remote=BrokerRunnerClient(object(),options_service_token='t'*32)
            async def connected():return http
            remote._ensure_client=connected
            invoke=lambda:remote._options_http('/read',{})
        with pytest.raises(OptionDomainError) as caught:
            await invoke()
    error=caught.value
    assert (error.code,error.message,error.status)==('BROKER_OPTIONS_CONTRACT_INVALID','Original broker CLOSE201 refused.',422)
    wire=error.response('fixture')['error']
    assert wire['next_action']==(hint if isinstance(hint,str) else 'Review the rejected input and retry.')
    assert wire['retryable'] is False
    assert len(calls)==1
