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
