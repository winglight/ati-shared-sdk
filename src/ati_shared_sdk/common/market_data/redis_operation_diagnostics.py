"""Safe operation evidence captured at the actual async command boundary.

No arguments, Redis keys, connection strings, raw errors or frame locals.
Diagnostics do not add retries or alter cancellation/exception identities.
"""
from __future__ import annotations

import logging
import math
import time
from redis.exceptions import ConnectionError, TimeoutError as RedisTimeoutError

_LOGGER = logging.getLogger(__name__)
OPERATIONS = frozenset({'GET', 'MGET', 'MGET_BUDGET', 'PAYLOAD_TTL_PIPELINE'})


def validated_redis_diagnostic(value):
    if not isinstance(value, dict):
        return None
    op, attempt, elapsed = value.get('operation'), value.get('attempt'), value.get('elapsedMs')
    if not isinstance(op, str) or op not in OPERATIONS:
        return None
    if type(attempt) is not int or not 1 <= attempt <= 3:
        return None
    if type(elapsed) is not int or not 0 <= elapsed <= 86_400_000:
        return None
    return {'operation': op, 'attempt': attempt, 'elapsedMs': elapsed}


async def observe_redis_operation(awaitable, *, operation: str, attempt: int = 1):
    started = time.monotonic()
    try:
        return await awaitable
    except Exception as exc:
        # Authentication/authorization subclasses are not transport failures.
        if type(exc) in {ConnectionError, RedisTimeoutError, TimeoutError}:
            try:
                if operation != "MGET_BUDGET" or validated_redis_diagnostic(getattr(exc, "redis_operation_diagnostic", None)) is None:
                    elapsed = time.monotonic() - started
                    data = validated_redis_diagnostic({
                        'operation': operation, 'attempt': attempt,
                        'elapsedMs': min(86_400_000, max(0, int(elapsed * 1000))) if math.isfinite(elapsed) else -1,
                    })
                    if data is not None:
                        exc.redis_operation_diagnostic = data
                        _LOGGER.warning('market_payload_transport_failure operation=%s attempt=%d elapsed_ms=%d',
                                        data['operation'], data['attempt'], data['elapsedMs'])
            except Exception:
                pass  # Diagnostic infrastructure must never replace the original failure.
        raise
