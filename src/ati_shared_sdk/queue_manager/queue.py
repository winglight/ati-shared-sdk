"""In-memory task queue supporting acknowledgement and retry."""

from __future__ import annotations

import asyncio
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
        return message

    async def dequeue(self, *, timeout: float | None = None) -> QueueMessage:
        """Retrieve the next message, respecting the visibility timeout."""

        while True:
            await self.requeue_expired()
            try:
                if timeout is None:
                    message = await self._queue.get()
                else:
                    message = await asyncio.wait_for(self._queue.get(), timeout=timeout)
            except asyncio.TimeoutError as exc:  # pragma: no cover - defensive
                raise QueueEmpty("queue is empty") from exc

            message.attempts += 1
            retry_policy = self._settings.retry_policy
            if 0 < retry_policy.max_attempts < message.attempts:
                self._queue.task_done()
                self._dead_letters.append(message)
                continue

            deadline = datetime.now(timezone.utc) + self._settings.visibility_timeout
            async with self._lock:
                self._inflight[message.id] = _InFlight(message=message, deadline=deadline)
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

    async def _pop_inflight(self, message_id: str) -> _InFlight | None:
        async with self._lock:
            return self._inflight.pop(message_id, None)
