from __future__ import annotations

import asyncio

from ati_shared_sdk.common.market_data.history_cache import (
    RedisHistoryBarCache,
    history_cache_bar_key,
)
from ati_shared_sdk.redis_client.serialization import serialize_message


class _Redis:
    def __init__(self) -> None:
        self.expirations: list[tuple[str, int]] = []
        self.values = {
            history_cache_bar_key("MNQ", "bar_5m"): [
                serialize_message(
                    {
                        "symbol": "MNQ",
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "open": 1,
                        "high": 2,
                        "low": 1,
                        "close": 2,
                        "volume": 1,
                    }
                )
            ]
        }

    async def lrange(self, key, _start, _end):
        return self.values.get(key, [])

    async def expire(self, key, ttl):
        self.expirations.append((key, ttl))


class _Manager:
    def __init__(self, client) -> None:
        self.client = client

    async def get_client(self):
        return self.client


def test_reader_extends_history_bar_ttl_after_successful_read() -> None:
    redis = _Redis()
    reader = RedisHistoryBarCache(_Manager(redis), ttl_seconds=2_592_000)  # type: ignore[arg-type]

    bars = asyncio.run(reader.read_bars(symbol="MNQ", timeframe="5m"))

    key = history_cache_bar_key("MNQ", "bar_5m")
    assert len(bars) == 1
    assert redis.expirations == [(key, 2_592_000)]
