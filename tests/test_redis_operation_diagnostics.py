import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from redis.exceptions import TimeoutError, AuthenticationError
from ati_shared_sdk.common.market_data.immutable_redis_read import read_immutable_payloads
from ati_shared_sdk.common.market_data.redis_operation_diagnostics import observe_redis_operation, validated_redis_diagnostic

@pytest.mark.asyncio
@pytest.mark.parametrize('many,op',[(True,'MGET'),(False,'GET')])
async def test_actual_async_boundary_and_exhausted_attempt(many,op,caplog):
    errors=[TimeoutError('secret-key password'),TimeoutError('secret-key password'),TimeoutError('secret-key password')]
    client=SimpleNamespace(get=AsyncMock(side_effect=errors),mget=AsyncMock(side_effect=errors))
    with pytest.raises(TimeoutError) as caught:
        await read_immutable_payloads(client,['secret-key'],many=many)
    assert caught.value is errors[-1]
    d=caught.value.redis_operation_diagnostic
    assert d['operation']==op and d['attempt']==3 and d['elapsedMs']>=0
    assert 'secret-key' not in caplog.text and 'password' not in caplog.text

@pytest.mark.asyncio
@pytest.mark.parametrize('error',[AuthenticationError('private'),asyncio.CancelledError()])
async def test_no_auth_or_cancel_change(error):
    client=SimpleNamespace(get=AsyncMock(side_effect=error))
    with pytest.raises(type(error)) as caught:
        await read_immutable_payloads(client,['secret'],many=False)
    assert caught.value is error and not hasattr(error,'redis_operation_diagnostic')
    assert client.get.await_count==1

@pytest.mark.asyncio
async def test_ttl_total_timeout_at_actual_owner(monkeypatch):
    from ati_shared_sdk.common.market_data import references
    monkeypatch.setattr(references,'_REDIS_READ_TIMEOUT_SECONDS',.001)
    async def slow(): await asyncio.sleep(.05)
    pipe=SimpleNamespace(expire=lambda *args:None,execute=AsyncMock(side_effect=slow))
    with pytest.raises(__import__('builtins').TimeoutError) as caught:
        await references._renew_payload_keys(SimpleNamespace(pipeline=lambda **kw:pipe),['secret'],10)
    assert caught.value.redis_operation_diagnostic['operation']=='PAYLOAD_TTL_PIPELINE'
    assert pipe.execute.await_count==1

@pytest.mark.parametrize('d',[None,{'operation':[]},{'operation':'GET','attempt':True,'elapsedMs':1},{'operation':'GET','attempt':1,'elapsedMs':float('nan')},{'operation':'SECRET','attempt':1,'elapsedMs':2}])
def test_hostile_projection(d): assert validated_redis_diagnostic(d) is None

def test_projection_drops_extra():
    assert validated_redis_diagnostic({'operation':'GET','attempt':1,'elapsedMs':2,'secret':'x'})=={'operation':'GET','attempt':1,'elapsedMs':2}

@pytest.mark.asyncio
async def test_logger_failure_does_not_replace_original(monkeypatch):
    from ati_shared_sdk.common.market_data import redis_operation_diagnostics as module
    error=TimeoutError('private')
    async def failed(): raise error
    monkeypatch.setattr(module._LOGGER,'warning',lambda *a,**kw: (_ for _ in ()).throw(RuntimeError('logger')))
    with pytest.raises(TimeoutError) as caught: await observe_redis_operation(failed(),operation='GET')
    assert caught.value is error

@pytest.mark.asyncio
async def test_total_read_budget_and_cancel():
    async def slow(): await asyncio.sleep(1)
    with pytest.raises(__import__('builtins').TimeoutError) as caught:
        await observe_redis_operation(asyncio.wait_for(slow(),.001),operation='MGET_BUDGET')
    assert caught.value.redis_operation_diagnostic['operation']=='MGET_BUDGET'
    task=asyncio.create_task(observe_redis_operation(slow(),operation='MGET_BUDGET'))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as caught: await task
    assert not hasattr(caught.value,'redis_operation_diagnostic')

@pytest.mark.asyncio
async def test_retry_logger_failure_keeps_recovery(monkeypatch):
    from ati_shared_sdk.common.market_data import immutable_redis_read as module
    monkeypatch.setattr(module._LOGGER,'warning',lambda *a,**kw: (_ for _ in ()).throw(RuntimeError('logger')))
    client=SimpleNamespace(get=AsyncMock(side_effect=[TimeoutError('private'),b'ok']))
    assert await read_immutable_payloads(client,['key'],many=False)==b'ok'
    assert client.get.await_count==2
