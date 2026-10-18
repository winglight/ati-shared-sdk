"""Blocking event consumption: only a broken transport permits timed reconnect."""
from __future__ import annotations

import asyncio
from contextlib import suppress


def transport_failure(error: BaseException) -> bool:
    from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError
    import httpx
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (OSError, TimeoutError, RedisConnectionError, RedisTimeoutError, httpx.TransportError)):
            return True
        if getattr(error, 'code', None) == 'broker_connection_error':
            return True
        error = error.__cause__
    return False


async def consume_events(channel, topic, handler, *, logger, reconnect_delay=0.5):
    failures = 0
    while True:
        listener = None
        try:
            listener = await channel.listen(topic)
            failures = 0
            async for message in listener:
                try:
                    await handler(message)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # The next independently delivered event may be valid.
                    # Never reconnect/replay because this business handler failed.
                    logger.exception('Event rejected; awaiting the next source event')
            raise ConnectionError('Event stream ended')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not transport_failure(exc):
                logger.exception('Event subscription rejected; awaiting explicit restart')
                return
            logger.warning('Event transport disconnected; reconnecting', exc_info=True)
        finally:
            if listener is not None:
                with suppress(Exception):
                    await listener.aclose()
        await asyncio.sleep(min(30, reconnect_delay * 2 ** min(failures, 6)))
        failures += 1
