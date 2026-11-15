import hashlib
import asyncio
from unittest.mock import AsyncMock
from types import SimpleNamespace
import pytest
from redis.exceptions import TimeoutError,AuthenticationError
from ati_shared_sdk.common.market_data.references import _renew_payload_keys

class Client:
    def __init__(self,fail=None): self.batches=[];self.fail=fail
    def pipeline(self,*,transaction):
        assert transaction is False
        batch=[];self.batches.append(batch)
        async def execute():
            if self.fail: raise self.fail
            return [True]*len(batch)
        return SimpleNamespace(expire=lambda k,t:batch.append((k,t)),execute=execute)

@pytest.mark.asyncio
async def test_every_key_once_order_and_ttl_no_large_pipeline():
    c=Client();keys=[f'key-{i}' for i in range(10003)]
    await _renew_payload_keys(c,keys,2592000)
    assert all(len(batch)<=256 for batch in c.batches)
    assert [x for batch in c.batches for x in batch]==[(k,2592000) for k in keys]

@pytest.mark.asyncio
@pytest.mark.parametrize('error',[TimeoutError,AuthenticationError,asyncio.CancelledError])
async def test_failure_never_retries_or_runs_later_batches(error):
    e=error('stop');c=Client(e)
    with pytest.raises(error) as caught: await _renew_payload_keys(c,[str(i) for i in range(600)],300)
    assert caught.value is e and len(c.batches)==1

@pytest.mark.asyncio
async def test_total_budget_not_per_batch(monkeypatch):
    import ati_shared_sdk.common.market_data.references as m
    monkeypatch.setattr(m,'_REDIS_READ_TIMEOUT_SECONDS',.01)
    calls=[]
    class Slow:
        def pipeline(self,*,transaction):
            async def execute(): calls.append(1);await asyncio.sleep(.02)
            return SimpleNamespace(expire=lambda *a:None,execute=execute)
    with pytest.raises(asyncio.TimeoutError): await m._renew_payload_keys(Slow(),['key']*600,300)
    assert calls==[1]

@pytest.mark.asyncio
async def test_real_reader_many_chunks_bounds_renewal():
    from datetime import UTC, datetime
    import pyarrow as pa
    from ati_shared_sdk.common.market_data.references import StudioMarketDataReferenceReader, encode_reference_locator
    stamp=datetime(2026,1,1,tzinfo=UTC)
    table=pa.Table.from_pylist([{'timestamp':stamp,'open':1.,'high':2.,'low':1.,'close':2.,'volume':3.}])
    sink=pa.BufferOutputStream()
    with pa.ipc.new_stream(sink,table.schema) as writer: writer.write_table(table)
    payload=sink.getvalue().to_pybytes()
    refs=[{'datasetKey':'MNQ|1m','redisKey':f'fixed-{i}','checksum':hashlib.sha256(payload).hexdigest()} for i in range(600)]
    client=Client()
    async def mget(keys): return [payload for _ in keys]
    client.mget=mget
    redis=client
    reader=StudioMarketDataReferenceReader(SimpleNamespace(get_client=AsyncMock(return_value=redis)))
    rows=await reader.read_bars(encode_reference_locator({'references':refs}),symbol='MNQ',timeframe='1m',start=stamp,end=stamp)
    assert len(rows)==600 and all(r['close']==2. and r['timestamp']==stamp for r in rows)
    assert [len(b) for b in client.batches]==[256,256,88]
    assert [k for b in client.batches for k,t in b]==[f'fixed-{i}' for i in range(600)]



@pytest.mark.asyncio
async def test_small_ttl_commands_do_not_pay_payload_sized_roundtrip_count(monkeypatch):
    import ati_shared_sdk.common.market_data.references as m
    monkeypatch.setattr(m,'_REDIS_READ_TIMEOUT_SECONDS',.5)
    calls=[]
    class Latency:
        def pipeline(self,*,transaction):
            batch=[]
            async def execute():
                calls.append(len(batch))
                await asyncio.sleep(.001)
                return [True]*len(batch)
            return SimpleNamespace(expire=lambda *x:batch.append(x),execute=execute)
    await m._renew_payload_keys(Latency(),[str(i) for i in range(10003)],300)
    assert len(calls)==40 and max(calls)==256
