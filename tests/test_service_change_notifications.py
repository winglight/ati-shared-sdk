import asyncio
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.service_clients import DiscoveredServiceClientBootstrap, DiscoveredServiceClientSpec
from ati_shared_sdk.redis_client.service_registry import ServiceRegistrar, ServiceRegistrationConfig


class Signals:
    def __init__(self):
        self.queue = asyncio.Queue()
        self.opens = 0

    async def open(self):
        self.opens += 1
        return self

    async def wait(self):
        return await self.queue.get()


async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_idle_discovery_does_not_rebind_and_registry_changes_do():
    signals, updates = Signals(), []
    discovery = SimpleNamespace()
    bootstrap = DiscoveredServiceClientBootstrap(redis_manager=None, app_state=SimpleNamespace(),
        discovery=discovery, change_signals=signals,
        specs=(DiscoveredServiceClientSpec(service_name='orders', state_attr='orders', factory=lambda resolver: object()),),
        on_update=lambda *args: updates.append(args))
    worker = asyncio.create_task(bootstrap.run_forever())
    try:
        await until(lambda: len(updates) == 1)
        for _ in range(30):
            await asyncio.sleep(0)
        assert len(updates) == 1 and signals.opens == 1
        signals.queue.put_nowait([('options.account', '*')])
        for _ in range(10):
            await asyncio.sleep(0)
        assert len(updates) == 1
        signals.queue.put_nowait([('service.registry', 'orders')])
        await until(lambda: len(updates) == 2)
        assert signals.opens == 1
        signals.queue.put_nowait([('runtime.resync', '*')])
        await until(lambda: len(updates) == 3)
    finally:
        bootstrap.stop()
        await asyncio.wait_for(worker, 1)


@pytest.mark.asyncio
async def test_failed_binding_waits_for_source_event_and_does_not_retry_periodically():
    signals, updates = Signals(), []
    def broken(*args):
        updates.append(args)
        raise ValueError('invalid downstream configuration')
    bootstrap = DiscoveredServiceClientBootstrap(redis_manager=None, app_state=SimpleNamespace(),
        discovery=SimpleNamespace(), change_signals=signals, on_update=broken)
    worker = asyncio.create_task(bootstrap.run_forever())
    try:
        await until(lambda: len(updates) == 1)
        for _ in range(30):
            await asyncio.sleep(0)
        assert len(updates) == 1 and signals.opens == 1
        signals.queue.put_nowait([('service.registry', 'orders')])
        await until(lambda: len(updates) == 2)
    finally:
        bootstrap.stop()
        await asyncio.wait_for(worker, 1)


class Registry:
    def __init__(self):
        self.transactions = []

    async def get_client(self):
        return self

    def pipeline(self, *, transaction):
        assert transaction is True
        registry = self
        class Transaction:
            def __init__(self):
                self.operations = []
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                pass
            def hset(self, *args):
                self.operations.append(('hset', args))
            def hdel(self, *args):
                self.operations.append(('hdel', args))
            def xadd(self, *args, **kwargs):
                self.operations.append(('xadd', args))
            async def execute(self):
                registry.transactions.append(self.operations)
        return Transaction()


@pytest.mark.asyncio
async def test_registry_notifies_atomically_on_topology_change_but_never_on_lease_heartbeat():
    registry = Registry()
    config = ServiceRegistrationConfig(name='orders', url='http://orders:8110')
    registrar = ServiceRegistrar(registry, config)
    await registrar._write_registration()
    await registrar._write_registration()
    config.url = 'http://orders:8111'
    await registrar._write_registration()
    await registrar._remove_registration()
    assert [[operation for operation, _ in transaction] for transaction in registry.transactions] == [
        ['hset', 'xadd'], ['hset'], ['hset', 'xadd'], ['hdel', 'xadd']]
    for transaction in (registry.transactions[0], registry.transactions[2], registry.transactions[3]):
        assert transaction[1][1] == ('services:registry:changes', {'topic': 'service.registry', 'subject': 'orders'})
