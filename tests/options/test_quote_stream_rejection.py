import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.broker.option_stream_client import OptionRemoteQuotes
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.plan_streams import subscription_transport_failed


@pytest.mark.asyncio
@pytest.mark.parametrize('code,recovery,expected,reconnect', [
    ('connection_limit_exceeded', None, 'connection_limit_exceeded', False),
    ('not_entitled', None, 'not_entitled', False),
    ('broker_connection_error', None, 'OPTION_STREAM_DISCONNECTED', True),
    ('native_reset', 'RECONNECT_STREAM', 'OPTION_STREAM_DISCONNECTED', True),
])
async def test_native_rejection_keeps_its_reason_and_reconnect_classification(code,recovery,expected,reconnect):
    async def messages():
        yield dict(stream_id='lease',stream_type='option_quotes',sequence=1,event_kind='status',
            payload=dict(status='ERROR',error=dict(code=code,message='native reason',details=dict(recovery=recovery))))
    source=OptionRemoteQuotes(N(),N(lease_seconds=600),N(subscription_id='lease'),messages())
    source._control=AsyncMock()
    with pytest.raises(OptionDomainError) as error:
        await anext(source)
    assert error.value.code == expected and 'native reason' in str(error.value)
    assert subscription_transport_failed(error.value) is reconnect
    assert source.closed and source._heartbeat.done()
    source._control.assert_awaited_once_with('stop')


@pytest.mark.asyncio
async def test_real_sequence_gap_remains_a_gap():
    async def messages():
        yield dict(stream_id='lease',stream_type='option_quotes',sequence=2,event_kind='data',payload={})
    source=OptionRemoteQuotes(N(),N(lease_seconds=600),N(subscription_id='lease'),messages())
    source._control=AsyncMock()
    with pytest.raises(OptionDomainError) as error:
        await anext(source)
    assert error.value.code == 'OPTION_STREAM_GAP'
