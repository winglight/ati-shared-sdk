"""In-memory task queue supporting acknowledgement and retry."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Mapping
from uuid import uuid4

from .settings import QueueSettings

__all__ = [
    "QueueError",
    "QueueEmpty",
    "QueueMessage",
    "TaskQueue",
]


class QueueError(RuntimeError):
    """Base exception raised for queue related failures."""


class QueueEmpty(QueueError):
    """Raised when attempting to consume from an empty queue."""


@dataclass(slots=True)
class QueueMessage:
    """Represents a queued payload."""

    id: str
    payload: Mapping[str, Any]
    enqueued_at: datetime
    attempts: int = 0

    def to_dict(self) -> Dict[str, Any]:
        """Return a serialisable representation of the message."""

        return {
            "id": self.id,
            "payload": dict(self.payload),
            "enqueued_at": self.enqueued_at.isoformat(),
            "attempts": self.attempts,
        }


@dataclass(slots=True)
class _InFlight:
    message: QueueMessage
    deadline: datetime
    completed: bool = False


class TaskQueue:
    """Simple in-memory queue with visibility timeout semantics."""

    def __init__(self, settings: QueueSettings) -> None:
        self._settings = settings
        self._queue: asyncio.Queue[QueueMessage] = asyncio.Queue(maxsize=settings.max_size)
        self._inflight: dict[str, _InFlight] = {}
        self._dead_letters: list[QueueMessage] = []
        self._lock = asyncio.Lock()
        self._changes = asyncio.Event()
        self._observers = set()

    def observe(self, callback):
        """Observe actual depth/inflight changes; returns an unsubscribe function."""
        self._observers.add(callback)
        callback(self)
        return lambda: self._observers.discard(callback)

    def _changed(self):
        self._changes.set()
        self._changes = asyncio.Event()
        for callback in tuple(self._observers):
            try:
                callback(self)
            except Exception:
                logging.getLogger(__name__).exception('Queue change observer failed')

    @property
    def name(self) -> str:
        return self._settings.name

    @property
    def settings(self) -> QueueSettings:
        return self._settings

    @property
    def dead_letters(self) -> list[QueueMessage]:
        return list(self._dead_letters)

    def size(self) -> int:
        return self._queue.qsize()

    def inflight(self) -> int:
        return len(self._inflight)

    async def enqueue(
        self,
        payload: Mapping[str, Any] | Dict[str, Any],
        *,
        message_id: str | None = None,
    ) -> QueueMessage:
        """Add a payload to the queue and return the resulting message."""

        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a mapping")
        message = QueueMessage(
            id=message_id or str(uuid4()),
            payload=dict(payload),
            enqueued_at=datetime.now(timezone.utc),
            attempts=0,
        )
        await self._queue.put(message)
        self._changed()
        return message

    async def dequeue(self, *, timeout: float | None = None) -> QueueMessage:
        """Retrieve the next message, respecting the visibility timeout."""

        loop = asyncio.get_running_loop()
        until = None if timeout is None else loop.time() + timeout
        while True:
            changed = self._changes
            await self.requeue_expired()
            deadline = min((item.deadline for item in self._inflight.values()), default=None)
            delay = None if deadline is None else max(0, (deadline-datetime.now(timezone.utc)).total_seconds())
            if until is not None:
                remaining = max(0, until-loop.time())
                delay = remaining if delay is None else min(delay, remaining)
            try:
                message = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                if until is not None and loop.time() >= until:
                    raise QueueEmpty('queue is empty') from None
                try:
                    async with asyncio.timeout(delay):
                        await changed.wait()
                except TimeoutError:
                    pass
                continue

            message.attempts += 1
            retry_policy = self._settings.retry_policy
            if 0 < retry_policy.max_attempts < message.attempts:
                self._queue.task_done()
                self._dead_letters.append(message)
                self._changed()
                continue

            deadline = datetime.now(timezone.utc) + self._settings.visibility_timeout
            async with self._lock:
                self._inflight[message.id] = _InFlight(message=message, deadline=deadline)
            self._changed()
            return message

    async def ack(self, message_id: str) -> None:
        """Acknowledge completion of a message."""

        inflight = await self._pop_inflight(message_id)
        if inflight is None:
            return
        if not inflight.completed:
            self._queue.task_done()
            inflight.completed = True

    async def nack(self, message_id: str, *, requeue: bool = True) -> None:
        """Reject a message and optionally place it back onto the queue."""

        inflight = await self._pop_inflight(message_id)
        if inflight is None:
            return
        message = inflight.message
        if not inflight.completed:
            self._queue.task_done()
            inflight.completed = True
        if requeue:
            delay = self._settings.retry_policy.delay_for(message.attempts)
            if delay > 0:
                await asyncio.sleep(delay)
            await self._queue.put(message)
            self._changed()

    async def requeue_expired(self) -> list[QueueMessage]:
        """Return messages whose visibility window elapsed and requeue them."""

        now = datetime.now(timezone.utc)
        expired: list[_InFlight] = []
        async with self._lock:
            for key, inflight in list(self._inflight.items()):
                if inflight.deadline <= now:
                    expired.append(inflight)
                    self._inflight.pop(key, None)
        for inflight in expired:
            if not inflight.completed:
                self._queue.task_done()
                inflight.completed = True
            await self._queue.put(inflight.message)
        if expired:
            self._changed()
        return [item.message for item in expired]

    async def requeue_inflight(self) -> None:
        """Requeue all in-flight messages regardless of deadline."""

        async with self._lock:
            messages = list(self._inflight.values())
            self._inflight.clear()
        for inflight in messages:
            if not inflight.completed:
                self._queue.task_done()
                inflight.completed = True
            await self._queue.put(inflight.message)
        if messages:
            self._changed()

    async def _pop_inflight(self, message_id: str) -> _InFlight | None:
        async with self._lock:
            result = self._inflight.pop(message_id, None)
        if result is not None:
            self._changed()
        return result
