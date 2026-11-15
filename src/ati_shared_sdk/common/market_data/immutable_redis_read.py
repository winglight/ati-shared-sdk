"""Bounded transport recovery for immutable, checksum-verified payload reads.

Never use for mutable state, leases, cursor advancement or writes. A missing value
and a Redis command/authentication rejection are authoritative, not retryable.
"""
from __future__ import annotations

import asyncio
import logging
from redis.exceptions import ConnectionError, TimeoutError
from .redis_operation_diagnostics import observe_redis_operation

_LOGGER = logging.getLogger(__name__)
_RETRY_DELAYS = (0.1, 0.3)


async def read_immutable_payloads(client, keys, *, many: bool):
    # Snapshot once: retry cannot advance a caller-owned list/cursor.
    pinned = tuple(keys)
    if not pinned or (not many and len(pinned) != 1):
        raise ValueError("immutable payload read requires fixed keys")
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            return await observe_redis_operation(
                client.mget(list(pinned)) if many else client.get(pinned[0]),
                operation='MGET' if many else 'GET', attempt=attempt + 1)
        except (ConnectionError, TimeoutError) as exc:
            if type(exc) not in {ConnectionError, TimeoutError} or attempt == len(_RETRY_DELAYS):
                raise
            # No keys, credentials, raw errors or source values in logs.
            try:
                _LOGGER.warning("immutable_market_payload_transport_retry attempt=%d", attempt + 1)
            except Exception:
                pass  # Logging failure must not alter transport recovery.
            await asyncio.sleep(_RETRY_DELAYS[attempt])

