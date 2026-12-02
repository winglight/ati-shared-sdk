"""Async Redis client lifecycle management."""

from __future__ import annotations

import asyncio
import logging
import threading
import weakref
from dataclasses import dataclass
from typing import Any, Callable

from .settings import RedisSettings

try:  # pragma: no cover - import guard
    from redis import asyncio as redis_asyncio
except Exception as exc:  # pragma: no cover - handled during runtime
    redis_asyncio = None  # type: ignore[assignment]
    _import_error = exc
else:  # pragma: no cover - executed when redis is installed
    _import_error = None

LOGGER = logging.getLogger(__name__)


class RedisDependencyError(RuntimeError):
    """Raised when ``redis`` dependency is not available."""


@dataclass
class _LoopClientState:
    """Track client instances created for an event loop."""

    lock: asyncio.Lock
    client: Any | None = None
    ref_count: int = 0


class RedisClientManager:
    """Manage shared ``redis.asyncio.Redis`` client instances."""

    def __init__(self, settings: RedisSettings, *,
                 client_factory: Callable[[dict[str, Any]], Any] | None = None) -> None:
        self._settings = settings
        self._client_factory = client_factory
        self._client_states: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopClientState]" = weakref.WeakKeyDictionary()
        self._client_states_lock = threading.Lock()
        self._pubsub_states: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopClientState]" = weakref.WeakKeyDictionary()
        self._pubsub_state_lock = threading.Lock()
        self._blocking_states = weakref.WeakKeyDictionary()
        self._blocking_states_lock = threading.Lock()

    async def init_pool(self) -> Any:
        """Initialise the Redis client if it has not been created yet."""

        return await self.get_client()

    async def get_client(self) -> Any:
        """Return the cached Redis client, initialising it when required."""

        loop = asyncio.get_running_loop()
        with self._client_states_lock:
            state = self._client_states.get(loop)
            if state is None:
                state = _LoopClientState(lock=asyncio.Lock())
                self._client_states[loop] = state
            lock = state.lock

        async with lock:
            if state.client is None:
                client = self._create_client()
                LOGGER.debug(
                    "Initialising Redis client for loop %s with settings: %s",
                    id(loop),
                    self._settings,
                )
                attempts = max(1, int(getattr(self._settings, "retry_retries", 3)))
                delay = 0.5
                max_delay = float(getattr(self._settings, "retry_backoff_cap", 5.0))
                last_error: Exception | None = None
                try:
                    for _ in range(attempts):
                        try:
                            await client.ping()
                            state.client = client
                            break
                        except Exception as exc:
                            last_error = exc
                            await asyncio.sleep(delay)
                            delay = min(delay * 2, max_delay)
                finally:
                    if state.client is None:
                        await client.close()
                if state.client is None:
                    LOGGER.warning(
                        "Redis client ping failed after %d attempts; last_error=%s",
                        attempts,
                        last_error,
                    )
                    raise last_error or RuntimeError("Failed to initialise Redis client")
            client = state.client

        if client is None:  # pragma: no cover - defensive guard
            raise RuntimeError("Failed to initialise Redis client")

        return client

    async def get_blocking_client(self) -> Any:
        """Pool for indefinite stream reads; ordinary command timeouts stay intact."""
        loop = asyncio.get_running_loop()
        with self._blocking_states_lock:
            state = self._blocking_states.get(loop)
            if state is None:
                state = _LoopClientState(lock=asyncio.Lock())
                self._blocking_states[loop] = state
        async with state.lock:
            if state.client is None:
                client = self._create_client(blocking=True)
                try:
                    async with asyncio.timeout(self._settings.socket_timeout or 10):
                        await client.ping()
                except BaseException:
                    await client.aclose()
                    raise
                state.client = client
            return state.client

    async def close(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Close the Redis client and reset the cache."""

        current_loop = loop or asyncio.get_running_loop()

        with self._blocking_states_lock:
            blocking_state = self._blocking_states.pop(current_loop, None)
        if blocking_state is not None:
            async with blocking_state.lock:
                blocking_client, blocking_state.client = blocking_state.client, None
            if blocking_client is not None:
                await blocking_client.aclose()

        await self._close_command_client(current_loop)

        # Close and remove the pubsub client
        pubsub_state = None
        with self._pubsub_state_lock:
            pubsub_state = self._pubsub_states.get(current_loop)

        if pubsub_state is not None:
            async with pubsub_state.lock:
                client = pubsub_state.client
                pubsub_state.client = None
                pubsub_state.ref_count = 0

            if client is not None:
                try:
                    LOGGER.debug("Closing Redis pubsub client for loop %s", id(current_loop))
                    await client.close()
                except Exception:  # pragma: no cover - defensive cleanup
                    LOGGER.exception("Failed to close Redis pubsub client")

    async def _close_command_client(self, loop: asyncio.AbstractEventLoop, *, expected=None) -> None:
        with self._client_states_lock:
            state = self._client_states.get(loop)
        if state is None:
            return
        async with state.lock:
            client = state.client
            if client is None or (expected is not None and client is not expected):
                return
            state.client = None
            try:
                await client.close()
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Failed to close Redis client")

    async def get_pubsub_client(self) -> Any:
        """Return a Redis client instance scoped to the current event loop."""

        loop = asyncio.get_running_loop()
        with self._pubsub_state_lock:
            state = self._pubsub_states.get(loop)
            if state is None:
                state = _LoopClientState(lock=asyncio.Lock())
                self._pubsub_states[loop] = state
            lock = state.lock

        async with lock:
            if state.client is None:
                client = self._create_client()
                LOGGER.debug(
                    "Initialising Redis pubsub client for loop %s with settings: %s",
                    id(loop),
                    self._settings,
                )
                try:
                    await client.ping()
                except BaseException:
                    await client.close()
                    raise
                state.client = client
            # Redis owns connection-level reconnects. Probing an existing pool
            # here and closing it on one failed DNS/connect attempt disconnects
            # every active listener sharing the pool. Listener heartbeats and
            # subscription retries recover only their affected connection.

            state.ref_count += 1
            client = state.client

        if client is None:  # pragma: no cover - defensive guard
            raise RuntimeError("Failed to initialise Redis pubsub client")

        return client

    async def close_pubsub_client(
        self, loop: asyncio.AbstractEventLoop | None = None
    ) -> None:
        """Release the pub/sub client associated with *loop*."""

        current_loop = loop or asyncio.get_running_loop()
        with self._pubsub_state_lock:
            state = self._pubsub_states.get(current_loop)
        if state is None:
            return

        # Keep the loop state registered while closing the pool. An acquire
        # already queued on this lock must attach to the same tracked state.
        async with state.lock:
            if state.ref_count > 0:
                state.ref_count -= 1
            if state.ref_count > 0:
                return
            client = state.client
            state.client = None
            if client is None:
                return
            try:
                LOGGER.debug(
                    "Closing Redis pubsub client for loop %s", id(current_loop)
                )
                await client.close()
            except Exception:  # pragma: no cover - defensive cleanup
                LOGGER.exception("Failed to close Redis pubsub client")

    def _create_client(self, *, blocking: bool = False) -> Any:
        """Instantiate a ``redis.asyncio.Redis`` client."""
        factory = self._client_factory or self._default_factory
        kwargs = dict(self._settings.client_kwargs())
        if blocking:
            kwargs["socket_timeout"] = None

        # Add automatic retry/backoff when supported and enabled
        try:
            if self._settings.retry_enabled and "retry" not in kwargs:
                from redis.retry import Retry  # type: ignore
                from redis.backoff import ExponentialBackoff  # type: ignore

                kwargs["retry"] = Retry(
                    ExponentialBackoff(cap=self._settings.retry_backoff_cap),
                    retries=self._settings.retry_retries,
                )
        except Exception:
            # Retry helpers unavailable; proceed without explicit retry
            LOGGER.debug("Redis retry helpers unavailable; skipping retry configuration")

        return factory(kwargs)

    @staticmethod
    def _default_factory(kwargs: dict[str, Any]) -> Any:
        if redis_asyncio is None:  # pragma: no cover - runtime error branch
            raise RedisDependencyError(
                "redis-py with asyncio support is required to use RedisClientManager"
            ) from _import_error

        return redis_asyncio.Redis(**kwargs)

    async def ensure_connected(
        self,
        *,
        attempts: int = 6,
        initial_delay: float = 0.5,
        max_delay: float = 5.0,
    ) -> bool:
        """Ensure Redis is reachable by pinging with exponential backoff.

        Returns ``True`` when connectivity is confirmed, ``False`` otherwise.
        """

        delay = initial_delay
        for _ in range(attempts):
            client = None
            try:
                client = await self.get_client()
                await client.ping()
                return True
            except Exception:
                await asyncio.sleep(delay)
                delay = min(delay * 2, max_delay)
                # A failed command does not own Pub/Sub or blocking readers.
                # Do not close a replacement another caller has already made.
                if client is not None:
                    await self._close_command_client(asyncio.get_running_loop(), expected=client)
        return False
