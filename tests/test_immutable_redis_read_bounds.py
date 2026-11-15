import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from redis.exceptions import TimeoutError, BusyLoadingError
from ati_shared_sdk.common.market_data.immutable_redis_read import read_immutable_payloads

@pytest.mark.asyncio
async def test_mutated_callers_keys_never_change_retry():
    keys=['first','second']; calls=[]
    async def mget(values):
        calls.append(list(values))
        if len(calls)==1:
            keys[:]=['different']
            raise TimeoutError('lost reply')
        return [b'a',b'b']
    result=await read_immutable_payloads(SimpleNamespace(mget=mget),keys,many=True)
    assert result==[b'a',b'b'] and calls==[['first','second'],['first','second']]

@pytest.mark.asyncio
async def test_outer_deadline_still_bounds_retry_loop():
    client=SimpleNamespace(mget=AsyncMock(side_effect=TimeoutError('lost reply')))
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(read_immutable_payloads(client,['same'],many=True),timeout=.01)
    assert client.mget.await_count==1

@pytest.mark.asyncio
async def test_server_busy_not_transport_retry():
    client=SimpleNamespace(get=AsyncMock(side_effect=BusyLoadingError('not ready')))
    with pytest.raises(BusyLoadingError): await read_immutable_payloads(client,['same'],many=False)
    assert client.get.await_count==1
