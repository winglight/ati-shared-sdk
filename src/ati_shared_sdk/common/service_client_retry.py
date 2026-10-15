from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable, TypeVar

import httpx

__all__ = [
    "await_service_readiness",
    "request_with_retry",
]

T = TypeVar("T")


async def await_service_readiness(
    *,
    ready_until: float,
    refresh_base_url: Callable[[], Awaitable[None]],
    probe_ready: Callable[[], Awaitable[bool]],
    readiness_max_wait: float,
    readiness_retry_backoff: float,
    readiness_cache_ttl: float,
    unavailable_error_factory: Callable[[], Exception],
) -> float:
    now = time.monotonic()
    if now < ready_until:
        return ready_until
    # A caller/source gets one observation. A degraded response is business
    # state, not evidence that a transport should be retried on a timer.
    await refresh_base_url()
    if not await probe_ready():
        raise unavailable_error_factory()
    return time.monotonic() + readiness_cache_ttl


async def request_with_retry(
    *,
    send_request: Callable[[], Awaitable[T]],
    refresh_base_url: Callable[[], Awaitable[None]],
    retry_attempts: int,
    retry_backoff: float,
    retry_max_backoff: float,
    retryable: tuple[type[BaseException], ...] = (httpx.RequestError,),
) -> T:
    last_exc: BaseException | None = None
    for attempt in range(max(0, retry_attempts) + 1):
        if attempt > 0:
            await refresh_base_url()
        try:
            return await send_request()
        except retryable as exc:
            last_exc = exc
            if attempt >= retry_attempts:
                break
            delay = min(retry_max_backoff, retry_backoff * (2**attempt))
            if delay > 0:
                await asyncio.sleep(delay)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("request_with_retry exhausted without response")
