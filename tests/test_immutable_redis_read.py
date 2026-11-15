import asyncio
import hashlib
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from redis.exceptions import TimeoutError, ConnectionError, AuthenticationError, AuthorizationError, ResponseError
from ati_shared_sdk.common.market_data.immutable_redis_read import read_immutable_payloads
from ati_shared_sdk.common.market_data.query_client import StudioMarketDataQueryClient, StudioMarketDataQueryError

@pytest.mark.asyncio
@pytest.mark.parametrize('many',[False,True])
@pytest.mark.parametrize('error',[TimeoutError,ConnectionError])
async def test_same_immutable_keys_retry_once_then_success(many,error):
    client=SimpleNamespace(get=AsyncMock(side_effect=[error('transport'),b'ok']),mget=AsyncMock(side_effect=[error('transport'),[b'ok']]))
    result=await read_immutable_payloads(client,['pinned'],many=many)
    call=client.mget if many else client.get
    assert result==([b'ok'] if many else b'ok')
    assert call.call_args_list[0]==call.call_args_list[1]

@pytest.mark.asyncio
@pytest.mark.parametrize('error',[AuthenticationError,AuthorizationError,ResponseError,ValueError,asyncio.CancelledError])
async def test_no_auth_semantic_or_cancel_retry(error):
    client=SimpleNamespace(get=AsyncMock(side_effect=error('denied')))
    with pytest.raises(error): await read_immutable_payloads(client,['key'],many=False)
    assert client.get.await_count==1

@pytest.mark.asyncio
async def test_exhausted_transport_preserves_error_and_bound():
    failure=TimeoutError('unavailable');client=SimpleNamespace(get=AsyncMock(side_effect=failure))
    with pytest.raises(TimeoutError) as raised: await read_immutable_payloads(client,['key'],many=False)
    assert raised.value is failure and client.get.await_count==3

@pytest.mark.asyncio
async def test_missing_is_not_retry():
    client=SimpleNamespace(get=AsyncMock(return_value=None))
    assert await read_immutable_payloads(client,['key'],many=False) is None
    assert client.get.await_count==1

@pytest.mark.asyncio
@pytest.mark.parametrize('payload,expected_error',[(b'correct',None),(b'corrupt','checksum'),(None,'missing')])
async def test_real_query_chunk_preserves_checksum_and_expiry(payload,expected_error):
    redis=SimpleNamespace(get=AsyncMock(side_effect=[TimeoutError('transport'),payload]))
    client=object.__new__(StudioMarketDataQueryClient)
    client._redis_manager=SimpleNamespace(get_client=AsyncMock(return_value=redis))
    chunk={'redisKey':'pinned','checksum':hashlib.sha256(b'correct').hexdigest()}
    if expected_error:
        with pytest.raises(StudioMarketDataQueryError,match=expected_error): await client._chunk_payload(chunk)
    else: assert await client._chunk_payload(chunk)==b'correct'
    assert redis.get.await_count==2

@pytest.mark.asyncio
async def test_real_arrow_reader_retries_same_batch_without_duplicates():
    from datetime import UTC, datetime
    import pyarrow as pa
    from ati_shared_sdk.common.market_data.references import StudioMarketDataReferenceReader, encode_reference_locator
    stamp=datetime(2026,1,1,tzinfo=UTC)
    table=pa.Table.from_pylist([{'timestamp':stamp,'open':1.,'high':2.,'low':1.,'close':2.,'volume':3.}])
    sink=pa.BufferOutputStream()
    with pa.ipc.new_stream(sink,table.schema) as writer: writer.write_table(table)
    payload=sink.getvalue().to_pybytes()
    refs=[{'datasetKey':'MNQ|1m','redisKey':'fixed-key','checksum':hashlib.sha256(payload).hexdigest()}]
    pipe=SimpleNamespace(expire=lambda *args: None,execute=AsyncMock(return_value=[True]))
    redis=SimpleNamespace(mget=AsyncMock(side_effect=[TimeoutError('transient'),[payload]]),pipeline=lambda **kw:pipe)
    reader=StudioMarketDataReferenceReader(SimpleNamespace(get_client=AsyncMock(return_value=redis)))
    rows=await reader.read_bars(encode_reference_locator({'references':refs}),symbol='MNQ',timeframe='1m',start=stamp,end=stamp)
    assert len(rows)==1 and rows[0]['close']==2. and rows[0]['timestamp']==stamp
    assert redis.mget.call_args_list[0]==redis.mget.call_args_list[1]
    assert pipe.execute.await_count==1

@pytest.mark.asyncio
async def test_deadline_and_cancel_during_backoff_not_swallowed(monkeypatch):
    import ati_shared_sdk.common.market_data.immutable_redis_read as module
    async def cancel(delay): raise asyncio.CancelledError()
    monkeypatch.setattr(module.asyncio,'sleep',cancel)
    client=SimpleNamespace(get=AsyncMock(side_effect=TimeoutError('timeout')))
    with pytest.raises(asyncio.CancelledError): await module.read_immutable_payloads(client,['pinned'],many=False)
    assert client.get.await_count==1
