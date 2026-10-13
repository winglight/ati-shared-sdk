"""Coordinate the existing native qualification cache across read services."""
from contextlib import asynccontextmanager
import os
from ..options.canonical import digest


@asynccontextmanager
async def option_catalog_lock(execution_target, profile_id, generation):
    url = os.getenv('REDIS_URL') or os.getenv('ACCOUNT_REDIS_URL') or os.getenv('MARKET_DATA_REDIS_URL')
    if not url:
        yield
        return
    from redis.asyncio import Redis
    client = Redis.from_url(url)
    key = 'ati:options:native-catalog:' + digest([execution_target, profile_id, generation])
    try:
        # The protected Runner read has a 30-second transport budget. The
        # lease must outlive it, including cancellation and cache cleanup.
        # Contention fails promptly rather than consuming that whole budget.
        async with client.lock(key, timeout=60, blocking_timeout=5, thread_local=False):
            yield
    finally:
        await client.aclose()
