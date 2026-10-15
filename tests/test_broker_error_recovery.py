import httpx
import pytest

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
