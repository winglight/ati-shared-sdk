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


class _SummaryRedis(_Redis):
    def __init__(self) -> None:
        super().__init__()
        key = history_cache_bar_key("MNQ", "bar_5m")
        self.values[key] = [
            serialize_message(
                {
                    "timestamp": f"2026-01-01T00:0{minute}:00+00:00",
                    "end": f"2026-01-01T00:0{minute + 1}:00+00:00",
                    "open": 1, "high": 2, "low": 1, "close": 2, "volume": 1,
                }
            )
            for minute in range(3)
        ]
        self.ranges: list[tuple[int, int]] = []

    async def llen(self, key):
        return len(self.values.get(key, []))

    async def lrange(self, key, start, end):
        self.ranges.append((start, end))
        values = self.values.get(key, [])
        return values[start:] if end == -1 else values[start:end + 1]


def test_reader_does_not_expire_runtime_history_after_successful_read() -> None:
    redis = _Redis()
    reader = RedisHistoryBarCache(_Manager(redis), ttl_seconds=2_592_000)  # type: ignore[arg-type]

    bars = asyncio.run(reader.read_bars(symbol="MNQ", timeframe="5m"))

    assert len(bars) == 1
    assert redis.expirations == []


def test_summary_reads_only_history_endpoints() -> None:
    redis = _SummaryRedis()
    reader = RedisHistoryBarCache(_Manager(redis))  # type: ignore[arg-type]

    summary = asyncio.run(reader.read_summary(symbol="mnq", timeframe="5m"))

    assert {key: summary[key] for key in ('count', 'firstBarAt', 'lastBarAt')} == {
        "count": 3,
        "firstBarAt": "2026-01-01T00:01:00+00:00",
        "lastBarAt": "2026-01-01T00:03:00+00:00",
    }
    assert summary['lastBar']['timestamp'] == '2026-01-01T00:02:00+00:00'
    assert summary['lastBar']['end'] == '2026-01-01T00:03:00+00:00'
    assert redis.ranges == [(0, 0), (-1, -1)]


def test_summary_preserves_raw_open_timestamp_without_inventing_an_end() -> None:
    redis = _SummaryRedis()
    key = history_cache_bar_key('MNQ', '5m')
    redis.values[key] = [serialize_message({'timestamp': '2026-11-02T13:00:00Z',
        'open': 1, 'high': 2, 'low': 1, 'close': 2})]
    summary = asyncio.run(RedisHistoryBarCache(_Manager(redis)).read_summary(symbol='MNQ', timeframe='5m'))
    assert summary['lastBar']['timestamp'] == '2026-11-02T13:00:00+00:00'
    assert 'end' not in summary['lastBar']
    assert redis.ranges == [(0, 0), (-1, -1)]
