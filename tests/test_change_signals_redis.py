"""Explicitly isolated Redis verification; never fall back to service settings."""
import asyncio
import os
from uuid import uuid4
from urllib.parse import urlparse

import pytest

from ati_shared_sdk.common.change_signals import ChangeSignals
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.settings import RedisSettings
from ati_shared_sdk.redis_client.service_registry import ServiceRegistrar, ServiceRegistrationConfig


def isolated_manager():
    url = os.getenv('ATI_EVENTS_TEST_REDIS_URL')
    if not url:
        pytest.skip('ATI_EVENTS_TEST_REDIS_URL required; no runtime Redis fallback')
    parsed = urlparse(url)
    assert parsed.hostname in {'localhost', '127.0.0.1'}
    return RedisClientManager(RedisSettings(host=parsed.hostname, port=parsed.port or 6379,
        db=int(parsed.path.lstrip('/') or 0), password=parsed.password))


@pytest.mark.asyncio
async def test_real_redis_registry_transactions_wake_blocked_consumers_without_heartbeat_polling():
    manager = isolated_manager()
    key = 'test:events:' + uuid4().hex
    config = ServiceRegistrationConfig(name='orders', registry_key=key, url='http://orders:8110')
    registrar = ServiceRegistrar(manager, config)
    signals = ChangeSignals(manager, key=key + ':changes')
    waiting = None
    try:
        cursor = await signals.open()
        waiting = asyncio.create_task(cursor.wait())
        await registrar._write_registration()
        assert await asyncio.wait_for(waiting, 2) == [('runtime.resync', '*'), ('service.registry', 'orders')]
        waiting = asyncio.create_task(cursor.wait())
        await registrar._write_registration()
        await asyncio.sleep(0)
        assert not waiting.done()
        config.url = 'http://orders:8111'
        await registrar._write_registration()
        assert await asyncio.wait_for(waiting, 2) == [('service.registry', 'orders')]
        waiting = asyncio.create_task(cursor.wait())
        await registrar._remove_registration()
        assert await asyncio.wait_for(waiting, 2) == [('service.registry', 'orders')]
        client = await manager.get_client()
        assert not await client.hget(key, 'orders')
        assert await client.xlen(key + ':changes') == 3
    finally:
        if waiting is not None:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        await signals.close()
        client = await manager.get_client()
        await client.delete(key, key + ':changes')
        await manager.close()


@pytest.mark.asyncio
async def test_real_redis_trimmed_only_relevant_hint_demands_durable_scope_resync():
    manager = isolated_manager()
    key = 'test:events:' + uuid4().hex
    signals = ChangeSignals(manager, key=key)
    try:
        signals.notify('old.topic', 'old-subject')
        await signals._sender
        cursor = await signals.open()
        signals.notify('options.account', 'account-with-financial-work')
        await signals._sender
        signals.notify('unrelated.topic', 'another-subject')
        await signals._sender
        client = await manager.get_client()
        await client.xtrim(key, maxlen=1, approximate=False)
        hints = await asyncio.wait_for(cursor.wait(), 2)
        assert hints == [('runtime.resync', '*'), ('unrelated.topic', 'another-subject')]
        assert not any(topic == 'options.account' for topic, _ in hints)
        assert await client.xlen(key) == 1
    finally:
        await signals.close()
        client = await manager.get_client()
        await client.delete(key)
        await manager.close()


@pytest.mark.asyncio
async def test_indefinite_xread_does_not_inherit_ordinary_command_socket_timeout():
    manager=isolated_manager()
    manager._settings.socket_timeout=0.025
    key='test:events:'+uuid4().hex
    signals=ChangeSignals(manager,key=key)
    pending=None
    try:
        ordinary=await manager.get_client()
        assert ordinary.connection_pool.connection_kwargs['socket_timeout']==0.025
        cursor=await signals.open()
        pending=asyncio.create_task(cursor.wait())
        await asyncio.sleep(0.15)
        assert not pending.done(), 'An idle change stream must survive multiple ordinary socket deadlines.'
        blocking=await manager.get_blocking_client()
        assert blocking.connection_pool.connection_kwargs['socket_timeout'] is None
        assert blocking is await manager.get_blocking_client()
        signals.notify('options.workspace','basket')
        await signals._sender
        assert ('options.workspace','basket') in await asyncio.wait_for(pending,2)
    finally:
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending,return_exceptions=True)
        await signals.close()
        await (await manager.get_client()).delete(key)
        await manager.close()
