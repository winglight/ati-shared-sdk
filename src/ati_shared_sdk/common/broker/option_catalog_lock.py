"""Coordinate the existing native qualification cache across read services."""
from contextlib import asynccontextmanager
import os
from ..options.canonical import digest
from ..options.errors import OptionDomainError


@asynccontextmanager
async def option_catalog_lock(execution_target, profile_id, generation, *, wait_seconds=5):
    if type(wait_seconds) not in (int, float) or not 0 < wait_seconds <= 30:
        raise ValueError('Catalog coordination wait must be positive and at most 30 seconds')
    url = os.getenv('REDIS_URL') or os.getenv('ACCOUNT_REDIS_URL') or os.getenv('MARKET_DATA_REDIS_URL')
    if not url:
        yield
        return
    from redis.asyncio import Redis
    from redis.exceptions import RedisError
    client = Redis.from_url(url)
    key = 'ati:options:native-catalog:' + digest([execution_target, profile_id, generation])
    try:
        # The protected Runner read has a 30-second transport budget. The
        # lease must outlive it, including cancellation and cache cleanup.
        # Contention fails promptly rather than consuming that whole budget.
        lock = client.lock(key, timeout=60, blocking_timeout=wait_seconds, thread_local=False)
        try:
            acquired = await lock.acquire()
        except RedisError as exc:
            raise OptionDomainError('OPTION_CATALOG_UNAVAILABLE',
                'Native contract catalog coordination is unavailable.', status=503) from exc
        if not acquired:
            raise OptionDomainError('OPTION_CATALOG_BUSY',
                'Another native account or quote read is still in progress. Retry after it completes.', status=503,
                next_action='Wait for the current native read to finish, then explicitly retry the rejected read. No protected operation started.')
        completed = False
        try:
            yield
            completed = True
        finally:
            try:
                await lock.release()
            except RedisError as exc:
                # Never return evidence after losing the binding protection,
                # or replace an original broker/domain error with a lock error.
                if completed:
                    raise OptionDomainError('OPTION_CATALOG_UNAVAILABLE',
                        'Native contract catalog protection was lost during the read.', status=503) from exc
    finally:
        await client.aclose()

