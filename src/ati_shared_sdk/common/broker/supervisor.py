"""Lifecycle supervisor for broker-compatible clients."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import datetime
from typing import Any, Awaitable, Callable, Mapping

LOGGER = logging.getLogger(__name__)


class BrokerClientSupervisor:
    def __init__(self, client_factory: Callable[[], Any], *, name: str | None = None) -> None:
        self._client_factory = client_factory
        self._client: Any | None = None
        self._start_lock = asyncio.Lock()
        self._start_task: asyncio.Task[None] | None = None
        self._started = asyncio.Event()
        self._name = (name or "broker-client").strip() or "broker-client"
        self._connected_since: datetime | None = None
        self._reconnect_reason: str | None = None

    def _get_or_create_client(self) -> Any:
        client = self._client
        if client is None:
            client = self._client_factory()
            listener = getattr(client, "add_connection_listener", None)
            if callable(listener):
                listener(self._handle_connection_event)
            self._client = client
        return client

    def get_client(self) -> Any:
        return self._get_or_create_client()

    def _handle_connection_event(self, state: str, payload: Mapping[str, object]) -> None:
        connected_since = payload.get("connected_since")
        self._connected_since = connected_since if isinstance(connected_since, datetime) else None
        reconnect_reason = payload.get("reconnect_reason")
        self._reconnect_reason = reconnect_reason if isinstance(reconnect_reason, str) else None
        LOGGER.info(
            "broker.supervisor.connection.%s.%s",
            self._name,
            state,
            extra={
                "event": "broker.supervisor.connection",
                "service": self._name,
                "state": state,
            },
        )

    async def start(self) -> None:
        client = self._get_or_create_client()
        start_method = getattr(client, "start", None)
        if not callable(start_method):
            self._started.set()
            return
        async with self._start_lock:
            task = self._start_task
            if task is None or task.done():
                task = asyncio.create_task(start_method(), name=f"{self._name}.start")
                self._start_task = task
        try:
            await task
        except Exception:
            async with self._start_lock:
                if self._start_task is task:
                    self._start_task = None
            raise
        else:
            self._started.set()
            async with self._start_lock:
                if self._start_task is task:
                    self._start_task = None

    async def ensure_client(self) -> Any:
        await self.start()
        return self._get_or_create_client()

    def add_resub_task(self, coro_factory: Callable[[], Awaitable[None]]) -> None:
        client = self._get_or_create_client()
        registrar = getattr(client, "add_resub_task", None)
        if callable(registrar):
            registrar(coro_factory)

    async def stop(self) -> None:
        async with self._start_lock:
            task = self._start_task
            self._start_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._started.clear()
        client = self._client
        self._client = None
        if client is None:
            return
        close = getattr(client, "close", None)
        if callable(close):
            await close()
            return
        disconnect = getattr(client, "disconnect", None)
        if callable(disconnect):
            await disconnect()

    def connection_state(self) -> Mapping[str, object | None]:
        return {
            "service": self._name,
            "connected_since": self._connected_since,
            "reconnect_reason": self._reconnect_reason,
            "started": self._started.is_set(),
        }

