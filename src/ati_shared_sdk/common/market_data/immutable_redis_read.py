"""Bounded transport recovery for immutable, checksum-verified payload reads.

Never use for mutable state, leases, cursor advancement or writes. A missing value
and a Redis command/authentication rejection are authoritative, not retryable.
"""
from __future__ import annotations

import asyncio
import logging
from redis.exceptions import ConnectionError, TimeoutError

_LOGGER = logging.getLogger(__name__)
_RETRY_DELAYS = (0.1, 0.3)


async def read_immutable_payloads(client, keys, *, many: bool):
    # Snapshot once: retry cannot advance a caller-owned list/cursor.
    pinned = tuple(keys)
    if not pinned or (not many and len(pinned) != 1):
        raise ValueError("immutable payload read requires fixed keys")
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            return await (client.mget(list(pinned)) if many else client.get(pinned[0]))
        except (ConnectionError, TimeoutError) as exc:
            if type(exc) not in {ConnectionError, TimeoutError} or attempt == len(_RETRY_DELAYS):
                raise
            # No keys, credentials, raw errors or source values in logs.
            _LOGGER.warning("immutable_market_payload_transport_retry attempt=%d", attempt + 1)
            await asyncio.sleep(_RETRY_DELAYS[attempt])
