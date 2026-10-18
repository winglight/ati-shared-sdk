import pytest

from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.settings import RedisSettings


class Client:
    def __init__(self):
        self.pings = 0
        self.closed = False

    async def ping(self):
        self.pings += 1
        if self.pings > 1:
            raise OSError('Temporary failure in name resolution')

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_new_listener_does_not_probe_and_close_pool_used_by_other_listeners():
    client = Client()
    manager = RedisClientManager(RedisSettings(), client_factory=lambda _: client)
    assert await manager.get_pubsub_client() is client
    assert await manager.get_pubsub_client() is client
    assert client.pings == 1
    await manager.close_pubsub_client()
    assert not client.closed
    await manager.close_pubsub_client()
    assert client.closed


@pytest.mark.asyncio
async def test_blocking_pool_reuses_connections_without_changing_ordinary_socket_timeout():
    created=[]
    class BlockingClient(Client):
        async def aclose(self):
            await self.close()
    def factory(kwargs):
        client=BlockingClient();created.append((kwargs,client));return client
    manager=RedisClientManager(RedisSettings(socket_timeout=3),client_factory=factory)
    ordinary=await manager.get_client()
    blocking=await manager.get_blocking_client()
    assert await manager.get_blocking_client() is blocking
    assert ordinary is not blocking and [v[0]['socket_timeout'] for v in created]==[3,None]
    assert ordinary.pings==blocking.pings==1
    await manager.close()
    assert ordinary.closed and blocking.closed


@pytest.mark.asyncio
async def test_failed_blocking_pool_initialization_closes_only_its_candidate():
    created=[]
    class Candidate(Client):
        async def ping(self):
            if len(created)==1:raise OSError('offline')
            await super().ping()
        async def aclose(self):
            await self.close()
    def factory(_):
        value=Candidate();created.append(value);return value
    manager=RedisClientManager(RedisSettings(socket_timeout=1),client_factory=factory)
    with pytest.raises(OSError):await manager.get_blocking_client()
    assert created[0].closed
    current=await manager.get_blocking_client()
    assert current is created[1] and not current.closed
    await manager.close()
    assert current.closed
