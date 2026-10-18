"""Reusable WebSocket fan-out and Redis Pub/Sub forwarding primitives."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections import defaultdict
from contextlib import suppress
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Awaitable, Callable, Iterable, Mapping, MutableMapping, Sequence, TYPE_CHECKING

from fastapi import status
from fastapi.websockets import WebSocket
from starlette.websockets import WebSocketState

if TYPE_CHECKING:
    from ati_shared_sdk.redis_client.manager import RedisClientManager


LOGGER = logging.getLogger(__name__)


def _topics(value: Any) -> list[str]:
    candidates = [value] if isinstance(value, str) else value
    if not isinstance(candidates, Iterable):
        return []
    result: list[str] = []
    for item in candidates:
        text = str(item).strip() if isinstance(item, str) else ""
        if text and text not in result:
            result.append(text)
    return result


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_json_safe(item) for item in value]
    return str(value)


class WebSocketHub:
    """Manage connected clients and exact-topic subscriptions."""

    def __init__(self, *, allowed_topics: Iterable[str] | None = None) -> None:
        self._clients: MutableMapping[str, WebSocket] = {}
        self._metadata: MutableMapping[str, dict[str, Any]] = {}
        self._subscriptions: MutableMapping[str, set[str]] = defaultdict(set)
        self._allowed_topics = frozenset(_topics(allowed_topics)) if allowed_topics is not None else None
        self._lock = asyncio.Lock()

    def set_allowed_topics(self, topics: Iterable[str] | None) -> None:
        self._allowed_topics = frozenset(_topics(topics)) if topics is not None else None

    async def register_client(
        self,
        client_id: str,
        websocket: WebSocket,
        *,
        user: Mapping[str, Any] | None = None,
    ) -> None:
        async with self._lock:
            previous = self._clients.get(client_id)
            if previous is not None and previous is not websocket:
                with suppress(Exception):
                    await previous.close(code=status.WS_1000_NORMAL_CLOSURE)
            self._clients[client_id] = websocket
            self._metadata[client_id] = dict(user or {})

    async def unregister_client(self, client_id: str) -> None:
        async with self._lock:
            websocket = self._clients.pop(client_id, None)
            self._metadata.pop(client_id, None)
            for topic, subscribers in list(self._subscriptions.items()):
                subscribers.discard(client_id)
                if not subscribers:
                    self._subscriptions.pop(topic, None)
        if websocket is not None and websocket.application_state != WebSocketState.DISCONNECTED:
            with suppress(Exception):
                await websocket.close(code=status.WS_1000_NORMAL_CLOSURE)

    async def subscribe(self, client_id: str, topics: Iterable[str]) -> list[str]:
        requested = _topics(topics)
        if self._allowed_topics is not None:
            requested = [item for item in requested if item in self._allowed_topics]
        async with self._lock:
            if client_id not in self._clients:
                return []
            for topic in requested:
                self._subscriptions[topic].add(client_id)
        return requested

    async def unsubscribe(
        self,
        client_id: str,
        topics: Iterable[str] | None = None,
    ) -> list[str]:
        requested = _topics(topics) if topics is not None else list(self._subscriptions)
        removed: list[str] = []
        async with self._lock:
            for topic in requested:
                subscribers = self._subscriptions.get(topic)
                if subscribers is None or client_id not in subscribers:
                    continue
                subscribers.discard(client_id)
                removed.append(topic)
                if not subscribers:
                    self._subscriptions.pop(topic, None)
        return removed

    async def list_subscriptions(self, client_id: str) -> list[str]:
        async with self._lock:
            return sorted(
                topic for topic, subscribers in self._subscriptions.items() if client_id in subscribers
            )

    def has_subscribers(self, topic: str) -> bool:
        return bool(self._subscriptions.get(topic))

    async def send_direct(self, client_id: str, payload: Any) -> None:
        websocket = self._clients.get(client_id)
        if websocket is None:
            return
        await websocket.send_json(_json_safe(payload))

    async def broadcast(self, event_type: str, payload: Any, *, include_metadata: bool = False) -> None:
        client_ids = tuple(self._subscriptions.get(event_type, ()))
        message: dict[str, Any] = {
            "type": "event",
            "event": event_type,
            "payload": _json_safe(payload),
            "timestamp": datetime.now().astimezone().isoformat(),
        }
        stale: list[str] = []
        for client_id in client_ids:
            websocket = self._clients.get(client_id)
            if websocket is None:
                stale.append(client_id)
                continue
            outgoing = dict(message)
            if include_metadata:
                outgoing["metadata"] = dict(self._metadata.get(client_id, {}))
            try:
                await websocket.send_json(outgoing)
            except Exception:
                stale.append(client_id)
        for client_id in stale:
            await self.unregister_client(client_id)


class RedisForwarderStatus:
    """Track Redis Pub/Sub forwarding health for readiness reporting."""

    def __init__(self, *, max_failures: int = 5) -> None:
        self.max_failures = max(max_failures, 1)
        self.failures = 0
        self.connected = False
        self.last_error: str | None = None

    def mark_connected(self) -> None:
        self.connected = True
        self.failures = 0
        self.last_error = None

    def mark_failure(self, exc: Exception) -> None:
        self.connected = False
        self.failures += 1
        self.last_error = str(exc)

    def mark_stopped(self) -> None:
        self.connected = False

    def should_halt(self) -> bool:
        return self.failures >= self.max_failures

    def snapshot(self) -> dict[str, object]:
        return {
            "connected": self.connected,
            "failures": self.failures,
            "last_error": self.last_error,
            "max_failures": self.max_failures,
        }


def _decode(value: Any) -> str:
    return value.decode("utf-8", errors="ignore") if isinstance(value, bytes) else str(value)


def _payload(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        text = value.decode("utf-8", errors="ignore")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    return value


def _targets(
    event_type: str,
    raw_event_type: str,
    mappings: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    if mappings:
        for key in (event_type, raw_event_type):
            mapped = mappings.get(key)
            if isinstance(mapped, str) and mapped.strip():
                return (mapped.strip(),)
            if isinstance(mapped, Iterable):
                values = tuple(_topics(mapped))
                if values:
                    return values
    return (event_type,) if event_type == raw_event_type else (event_type, raw_event_type)


async def forward_redis_events(
    redis_manager: "RedisClientManager",
    hub: WebSocketHub,
    channels: Iterable[str],
    *,
    stop_event: asyncio.Event | None = None,
    channel_prefix: str = "",
    listen_timeout: float = 1.0,
    channel_mappings: Mapping[str, Any] | None = None,
    event_hook: Callable[[str, Any], Awaitable[None] | None] | None = None,
    max_reconnect_backoff: float = 30.0,
    status: RedisForwarderStatus | None = None,
    **_: Any,
) -> None:
    """Forward blocking Redis events; listen_timeout is legacy compatibility."""

    async def next_message(pubsub):
        read = asyncio.create_task(pubsub.get_message(ignore_subscribe_messages=True, timeout=None))
        stopped = asyncio.create_task(stop_event.wait()) if stop_event is not None else None
        try:
            await asyncio.wait({read} | ({stopped} if stopped is not None else set()),
                               return_when=asyncio.FIRST_COMPLETED)
            return read.result() if read.done() else None
        finally:
            tasks = [task for task in (read, stopped) if task is not None]
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    patterns = tuple(item for item in channels if item)
    if not patterns:
        return
    delay = 0.5
    while stop_event is None or not stop_event.is_set():
        pubsub = None
        try:
            factory = getattr(redis_manager, "get_pubsub_client", None)
            redis = await factory() if callable(factory) else await redis_manager.get_client()
            pubsub = redis.pubsub()
            await pubsub.psubscribe(*patterns)
            status and status.mark_connected()
            delay = 0.5
            while stop_event is None or not stop_event.is_set():
                message = await next_message(pubsub)
                if not message:
                    continue
                raw_event_type = _decode(message.get("channel"))
                event_type = raw_event_type
                if channel_prefix and event_type.startswith(channel_prefix):
                    event_type = event_type[len(channel_prefix) :]
                data = _payload(message.get("data"))
                try:
                    for target in _targets(event_type, raw_event_type, channel_mappings):
                        if event_hook is not None:
                            result = event_hook(target, data)
                            if inspect.isawaitable(result):
                                await result
                        await hub.broadcast(target, data)
                except Exception:
                    LOGGER.exception('Redis forwarding handler rejected event; awaiting next source event')
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning("Redis WebSocket forwarding failed: %s", exc)
            from ati_shared_sdk.common.event_consumers import transport_failure
            if not transport_failure(exc):
                if status is not None:
                    status.mark_failure(exc)
                break
            if status is not None:
                status.mark_failure(exc)
                if status.should_halt():
                    break
            if stop_event is not None:
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=delay)
            else:
                await asyncio.sleep(delay)
            delay = min(delay * 2, max_reconnect_backoff)
        finally:
            if pubsub is not None:
                with suppress(Exception):
                    await pubsub.punsubscribe(*patterns)
                close = getattr(pubsub, "close", None)
                if callable(close):
                    with suppress(Exception):
                        result = close()
                        if inspect.isawaitable(result):
                            await result
    status and status.mark_stopped()
