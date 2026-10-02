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
    deadline = now + readiness_max_wait
    attempt = 0
    while True:
        await refresh_base_url()
        if await probe_ready():
            return time.monotonic() + readiness_cache_ttl
        attempt += 1
        now = time.monotonic()
        if now >= deadline:
            raise unavailable_error_factory()
        delay = min(2.0, readiness_retry_backoff * (2 ** max(0, attempt - 1)))
        await asyncio.sleep(min(delay, max(0.0, deadline - now)))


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
