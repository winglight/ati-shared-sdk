"""Utilities for consuming tasks from :mod:`queue_manager` queues."""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any, Awaitable, Callable, Dict

from .queue import QueueEmpty, QueueMessage, TaskQueue

__all__ = ["QueueWorker"]

LOGGER = logging.getLogger(__name__)


class QueueWorker:
    """Process messages from a :class:`TaskQueue` using a handler coroutine."""

    def __init__(
        self,
        queue: TaskQueue,
        handler: Callable[[QueueMessage], Awaitable[None]],
        *,
        concurrency: int = 1,
        poll_interval: float = 0.2,
        acknowledge_on_success: bool = True,
    ) -> None:
        self._queue = queue
        self._handler = handler
        self._concurrency = max(1, concurrency)
        self._poll_interval = max(poll_interval, 0.01)
        self._ack_on_success = acknowledge_on_success
        self._tasks: set[asyncio.Task[None]] = set()
        self._running = asyncio.Event()
        self._stopping = asyncio.Event()

    async def start(self) -> None:
        """Start the worker if it is not already running."""

        if self._running.is_set():
            return
        self._running.set()
        self._stopping.clear()
        for _ in range(self._concurrency):
            task = asyncio.create_task(self._run_loop())
            self._tasks.add(task)
            task.add_done_callback(self._on_task_done)

    async def stop(self) -> None:
        """Stop the worker and wait for active tasks to finish."""

        if not self._running.is_set():
            return
        self._running.clear()
        self._stopping.set()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        await self._queue.requeue_inflight()

    async def _run_loop(self) -> None:
        worker_id = id(self)
        queue_name = self._queue.name
        current_message_metadata: Dict[str, Any] | None = None
        try:
            while self._running.is_set():
                try:
                    dequeue = asyncio.create_task(self._queue.dequeue())
                    stopping = asyncio.create_task(self._stopping.wait())
                    try:
                        await asyncio.wait({dequeue, stopping}, return_when=asyncio.FIRST_COMPLETED)
                        if dequeue.done():
                            message = dequeue.result()
                        else:
                            return
                    finally:
                        for pending in (dequeue, stopping):
                            if not pending.done():
                                pending.cancel()
                        await asyncio.gather(dequeue, stopping, return_exceptions=True)
                except QueueEmpty:
                    await self._handle_empty_queue(worker_id, queue_name)
                    continue
                except Exception as exc:  # pragma: no cover - defensive logging
                    if isinstance(exc, asyncio.CancelledError):
                        raise
                    if isinstance(exc, (QueueEmpty, asyncio.TimeoutError)):
                        await self._handle_empty_queue(worker_id, queue_name)
                        continue
                    cause = getattr(exc, "__cause__", None)
                    if isinstance(cause, (QueueEmpty, asyncio.TimeoutError)):
                        await self._handle_empty_queue(worker_id, queue_name)
                        continue
                    LOGGER.exception(
                        "Queue %s worker %s failed to dequeue message (current_message=%s)",
                        queue_name,
                        worker_id,
                        current_message_metadata,
                    )
                    from ati_shared_sdk.common.event_consumers import transport_failure
                    if transport_failure(exc):
                        await asyncio.sleep(min(self._poll_interval, 1.0))
                        continue
                    return

                current_message_metadata = message.to_dict()
                try:
                    try:
                        await self._handler(message)
                    except Exception:  # pragma: no cover - propagated via logging
                        LOGGER.exception(
                            "Worker handler raised an exception for %s", message.id
                        )
                        await self._queue.nack(message.id, requeue=True)
                    else:
                        if self._ack_on_success:
                            await self._queue.ack(message.id)
                finally:
                    if sys.exc_info()[0] is None:
                        current_message_metadata = None
        except Exception:
            LOGGER.exception(
                "Queue %s worker %s loop crashed (current_message=%s)",
                queue_name,
                worker_id,
                current_message_metadata,
            )
            raise
        return

    def _on_task_done(self, task: asyncio.Task[None]) -> None:
        """Handle completion of worker tasks."""

        self._tasks.discard(task)

        try:
            exception = task.exception()
        except asyncio.CancelledError:
            exception = None

        if exception is not None:
            task_name = task.get_name() if hasattr(task, "get_name") else None
            worker_label = task_name or f"Task-{id(task)}"
            LOGGER.exception(
                "Worker task %s for queue %s raised an exception",
                worker_label,
                getattr(self._queue, "name", "<unknown>"),
                exc_info=exception,
            )

        from ati_shared_sdk.common.event_consumers import transport_failure
        if self._running.is_set() and exception is not None and transport_failure(exception):
            replacement = asyncio.create_task(self._run_loop())
            self._tasks.add(replacement)
            replacement.add_done_callback(self._on_task_done)

    async def _handle_empty_queue(self, worker_id: int, queue_name: str) -> None:
        """Handle empty queue results without spamming error logs."""

        # LOGGER.debug(
        #     "Queue %s worker %s found no messages", queue_name, worker_id
        # )
        if not self._running.is_set():
            LOGGER.debug(
                "Queue %s worker %s stopping after empty dequeue",
                queue_name,
                worker_id,
            )
            return
        # Native TaskQueue.dequeue blocks until a change or a visibility
        # deadline. An empty custom implementation must not create a retry clock.
        await self._stopping.wait()
