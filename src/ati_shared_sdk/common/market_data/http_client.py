"""Process-local HTTP clients shared by internal service calls."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from collections.abc import Callable
from typing import Any

import httpx


_ASYNC_CLIENTS: dict[tuple[int, int, str], Any] = {}


def shared_async_client(
    factory: Callable[..., Any] = httpx.AsyncClient,
    *,
    pool_key: str = "internal",
    **kwargs: Any,
) -> Any:
    """Return one keep-alive client per event loop, factory, and logical pool."""

    loop = asyncio.get_running_loop()
    key = (id(loop), id(factory), pool_key)
    client = _ASYNC_CLIENTS.get(key)
    if client is not None and not bool(getattr(client, "is_closed", False)):
        return client

    options = {
        "timeout": None,
        "limits": httpx.Limits(
            max_connections=100,
            max_keepalive_connections=50,
            keepalive_expiry=30.0,
        ),
    }
    options.update(kwargs)
    client = factory(**options)
    _ASYNC_CLIENTS[key] = client
    return client


@asynccontextmanager
async def shared_async_client_context(
    factory: Callable[..., Any] = httpx.AsyncClient,
    *,
    pool_key: str = "internal",
    **kwargs: Any,
):
    """Compatibility context that keeps the shared client open on exit."""

    yield shared_async_client(factory, pool_key=pool_key, **kwargs)


async def close_shared_async_clients() -> None:
    """Close clients owned by the current event loop during app shutdown."""

    loop_id = id(asyncio.get_running_loop())
    clients = [
        _ASYNC_CLIENTS.pop(key)
        for key in list(_ASYNC_CLIENTS)
        if key[0] == loop_id
    ]
    for client in clients:
        close = getattr(client, "aclose", None)
        if close is not None:
            await close()
