"""Payload-free observations of historical preparation, never execution progress.

Context is inherited by the single-flight task, not keyed by a native run. Each
waiter projects the same preparation snapshot into its own existing status/logs.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any, Awaitable, Callable
from uuid import uuid4

logger = logging.getLogger(__name__)
_OBSERVER_TIMEOUT_SECONDS = 1.0
Observer = Callable[[dict[str, Any]], Awaitable[None]]
preparation_observer: ContextVar[Observer | None] = ContextVar("preparation_observer", default=None)
_current: ContextVar[PreparationProgress | None] = ContextVar("historical_preparation", default=None)


def prepared_manifest_total_rows(manifest: Mapping[str, Any]) -> int | None:
    """Count the complete reference dataset, never cumulative I/O or attempts."""
    if manifest.get("referencePreparationComplete") is not True:
        return None
    from .references import _declared_dataset_keys
    keys = _declared_dataset_keys(manifest)
    counts = manifest.get("datasetRowCounts")
    if not keys or not isinstance(counts, Mapping) or set(counts) != keys:
        return None
    if any(type(counts[key]) is not int or counts[key] < 0 for key in keys):
        return None
    return sum(counts[key] for key in keys)


class PreparationProgress:
    def __init__(self) -> None:
        now = datetime.now(UTC).isoformat()
        self.snapshot: dict[str, Any] = {
            "preparationId": f"prep_{uuid4().hex}", "phase": "starting",
            "startedAt": now, "lastProgressAt": now,
            "referenceBatchesRead": 0, "referenceRowsRead": 0,
            "historyBatchesRead": 0, "historyRowsRead": 0,
            "totalRows": None,
        }

    async def run(self, operation):
        token = _current.set(self)
        started = time.perf_counter()
        outcome = "FAILED"
        try:
            result = await operation
            outcome = "SUCCEEDED"
            return result
        except asyncio.CancelledError:
            outcome = "CANCELLED"
            raise
        finally:
            self.snapshot.update(preparationElapsedSeconds=max(0.0, time.perf_counter()-started),
                preparationOutcome=outcome)
            _current.reset(token)


def preparation_source_page(observation):
    progress = _current.get()
    if progress is None:
        return
    from .query_observations import accumulate_page_observation
    progress.snapshot['sourcePageObservations'] = accumulate_page_observation(
        progress.snapshot.get('sourcePageObservations'), observation)


def preparation_step(phase: str, *, reference_rows: int | None = None,
                     history_rows: int | None = None, **facts: Any) -> None:
    progress = _current.get()
    if progress is None:
        return
    snapshot = progress.snapshot
    if "querySessionId" in facts:
        value = str(facts["querySessionId"])
        facts["querySessionId"] = value if re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) else "unknown"
    snapshot.update(phase=phase, **facts)
    # A phase transition is observed activity, not proof that a blocked read
    # advanced. Polling this snapshot never changes lastProgressAt.
    snapshot["lastProgressAt"] = datetime.now(UTC).isoformat()
    for prefix, count in (("reference", reference_rows), ("history", history_rows)):
        if count is not None:
            snapshot[f"{prefix}BatchesRead"] += 1
            snapshot[f"{prefix}RowsRead"] += count


async def notify_preparation(snapshot: dict[str, Any]) -> None:
    logger.info("historical_preparation %s", snapshot)
    observer = preparation_observer.get()
    if observer is not None:
        try:
            # Bound only the optional status/log sink, never the shared
            # preparation task. Slow storage must not block dispatch/cancel.
            observed = dict(snapshot)
            if isinstance(snapshot.get('sourcePageObservations'), dict):
                observed['sourcePageObservations'] = dict(snapshot['sourcePageObservations'])
            await asyncio.wait_for(observer(observed), timeout=_OBSERVER_TIMEOUT_SECONDS)
        except Exception as exc:
            # Never log exception bodies: storage errors may include payloads.
            logger.warning("historical_preparation observer failed preparationId=%s errorClass=%s",
                           snapshot["preparationId"], type(exc).__name__)


async def observe_preparation(task, progress: PreparationProgress, *, owner_id: str | None,
                              shared: bool, interval: float = 5.0):
    previous = None

    async def publish(*, phase: str | None = None, error: str | None = None):
        nonlocal previous
        snapshot = dict(progress.snapshot)
        snapshot.update(nativeRunId=owner_id, sharedPreparation=shared,
                        waitReason="shared_preparation" if shared else "preparation_execution")
        if phase:
            snapshot["phase"] = phase
        if error:
            snapshot["errorClass"] = error
        if snapshot != previous:
            previous = snapshot
            await notify_preparation(snapshot)

    try:
        await publish()
        while not task.done():
            # No timeout/cancel on the shared computation. This wait only limits
            # status writes; a slow request retains its last real progress time.
            await asyncio.wait({task}, timeout=interval)
            await publish()
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await publish(phase="waiter_cancelled")
        raise
    except Exception as exc:
        await publish(phase="failed", error=type(exc).__name__)
        raise
