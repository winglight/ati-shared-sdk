"""Scoped applied-entry feedback for the native, next-decision-bar runtime.

The ledger is an execution-owner API, not an order-event interpreter. Call
``record_applied_entry`` only after a positive entry has actually changed the
execution ledger. Open orders, lifecycle FILLED notifications and position
snapshots are not evidence of an applied entry.

Only the incremental batch is projected into each feature row. Consumers keep
whatever durable feature state they need in the existing feature state machine.
This in-memory ledger is deliberately not a standalone economic checkpoint.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import math
from typing import Any

EXECUTION_FEEDBACK_VERSION = "execution_feedback.v1"
EXECUTION_FEEDBACK_CAPABILITY = "source.execution_feedback@execution_feedback.v1"
EXECUTION_FEEDBACK_INPUT_KEY = "executionFeedbackSnapshot"
EXECUTION_FEEDBACK_FIELDS = frozenset({"entryFillRefs", "entryFillSequence"})
_MAX_ID_LENGTH = 512


def _identity(value: Any, label: str) -> str:
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value) > _MAX_ID_LENGTH or any(ord(c) < 32 for c in value)):
        raise ValueError(f"execution_feedback_{label}_invalid")
    return value


class ExecutionFeedbackReferenceError(ValueError):
    """Retain the validation cause without recording the rejected value."""

    def __init__(self, reason: str, *, producer_node_id: str | None = None):
        super().__init__("execution_feedback_ref_invalid")
        self.reason = reason
        self.producer_node_id = producer_node_id


def validate_execution_feedback_ref(value: Any) -> str:
    """Validate an immutable feature identity without interpreting its contents."""
    if value is None:
        raise ExecutionFeedbackReferenceError("MISSING_REFERENCE")
    if not isinstance(value, str):
        raise ExecutionFeedbackReferenceError("REFERENCE_NOT_STRING")
    if not value:
        raise ExecutionFeedbackReferenceError("EMPTY_REFERENCE")
    if len(value) > _MAX_ID_LENGTH:
        raise ExecutionFeedbackReferenceError("REFERENCE_TOO_LONG")
    if any(ord(char) < 32 for char in value):
        raise ExecutionFeedbackReferenceError("REFERENCE_HAS_CONTROL_CHARACTERS")
    if value != value.strip():
        raise ExecutionFeedbackReferenceError("REFERENCE_HAS_SURROUNDING_WHITESPACE")
    return value


def execution_feedback_ref_from_signal(
    signal: Mapping[str, Any], *, required: bool = True,
) -> str | None:
    if not isinstance(signal, Mapping):
        raise ValueError("execution_feedback_signal_invalid")
    metadata = signal.get("metadata")
    value = metadata.get("executionFeedbackRef") if isinstance(metadata, Mapping) else None
    if value is None and not required:
        return None
    producer = signal.get("producerNodeId")
    producer = producer if isinstance(producer, str) and 0 < len(producer) <= 96 else None
    if not isinstance(metadata, Mapping):
        raise ExecutionFeedbackReferenceError("MISSING_SIGNAL_METADATA", producer_node_id=producer)
    try:
        return validate_execution_feedback_ref(value)
    except ExecutionFeedbackReferenceError as error:
        error.producer_node_id = producer
        raise


def _timestamp(value: datetime | str) -> str:
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("timezone required")
        return stamp.astimezone(UTC).isoformat()
    except (TypeError, AttributeError, ValueError) as exc:
        raise ValueError("execution_feedback_timestamp_invalid") from exc


def execution_feedback_workflow_hash(workflow: Any) -> str:
    """Bind feedback to the exact normalized workflow, including configuration."""
    payload = workflow.model_dump(by_alias=True, mode="json") if hasattr(workflow, "model_dump") else workflow
    if not isinstance(payload, Mapping):
        raise ValueError("execution_feedback_workflow_invalid")
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True)
class ExecutionFeedbackScope:
    runtime_mode: str
    run_id: str
    workflow_hash: str
    symbol: str
    timeframe: str
    source_identity: str
    contract_version: str = EXECUTION_FEEDBACK_VERSION

    def __post_init__(self) -> None:
        if self.runtime_mode not in {"research", "backtest", "simulation", "replay"}:
            raise ValueError("execution_feedback_runtime_unsupported")
        if self.contract_version != EXECUTION_FEEDBACK_VERSION:
            raise ValueError("execution_feedback_version_invalid")
        for key in ("run_id", "workflow_hash", "symbol", "timeframe", "source_identity"):
            _identity(getattr(self, key), key)
        if self.symbol != self.symbol.upper():
            raise ValueError("execution_feedback_symbol_invalid")


@dataclass(frozen=True)
class AppliedEntryReceipt:
    scope: ExecutionFeedbackScope
    sequence: int
    order_id: str
    execution_feedback_ref: str
    symbol: str
    side: str
    quantity: float
    timestamp: str
    observed_at: str
    observed_bar_index: int
    visible_from_bar_index: int
    event_id: str | None = None
    entry_intent_id: str | None = None


@dataclass(frozen=True)
class ExecutionFeedbackSnapshot:
    """Immutable evaluation snapshot. Serialized dictionaries are not providers."""
    scope: ExecutionFeedbackScope
    bar_index: int
    timestamp: str
    receipts: tuple[AppliedEntryReceipt, ...]
    entry_fill_sequence: int

    def __post_init__(self) -> None:
        if not isinstance(self.scope, ExecutionFeedbackScope):
            raise ValueError("execution_feedback_scope_invalid")
        if type(self.bar_index) is not int or self.bar_index < 0:
            raise ValueError("execution_feedback_bar_index_invalid")
        if _timestamp(self.timestamp) != self.timestamp:
            raise ValueError("execution_feedback_timestamp_invalid")
        if type(self.entry_fill_sequence) is not int or self.entry_fill_sequence < 0:
            raise ValueError("execution_feedback_sequence_invalid")
        if not isinstance(self.receipts, tuple):
            raise ValueError("execution_feedback_receipts_invalid")
        previous = 0
        for item in self.receipts:
            if (not isinstance(item, AppliedEntryReceipt) or item.scope != self.scope
                    or item.symbol != self.scope.symbol or item.side not in {"long", "short"}
                    or isinstance(item.quantity, bool) or not isinstance(item.quantity, (float, int))
                    or not math.isfinite(item.quantity) or item.quantity <= 0
                    or type(item.sequence) is not int or not previous < item.sequence <= self.entry_fill_sequence
                    or type(item.observed_bar_index) is not int or item.observed_bar_index < 0
                    or type(item.visible_from_bar_index) is not int
                    or item.visible_from_bar_index != item.observed_bar_index + 1
                    or item.visible_from_bar_index > self.bar_index):
                raise ValueError("execution_feedback_receipt_invalid")
            if previous and item.sequence != previous + 1:
                raise ValueError("execution_feedback_sequence_invalid")
            _identity(item.order_id, "order_id")
            if item.event_id is not None:
                _identity(item.event_id, "event_id")
            if item.entry_intent_id is not None:
                _identity(item.entry_intent_id, "entry_intent_id")
            validate_execution_feedback_ref(item.execution_feedback_ref)
            filled_at = datetime.fromisoformat(_timestamp(item.timestamp))
            observed_at = datetime.fromisoformat(_timestamp(item.observed_at))
            if not filled_at <= observed_at <= datetime.fromisoformat(self.timestamp):
                raise ValueError("execution_feedback_receipt_clock_invalid")
            previous = item.sequence
        if self.receipts and previous != self.entry_fill_sequence:
            raise ValueError("execution_feedback_sequence_invalid")

    @property
    def entry_fill_refs(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(item.execution_feedback_ref for item in self.receipts))

    def to_feature_set(self) -> dict[str, Any]:
        row = {
            "symbol": self.scope.symbol,
            "timestamp": self.timestamp,
            "timeframe": self.scope.timeframe,
            "entryFillRefs": list(self.entry_fill_refs),
            "entryFillSequence": self.entry_fill_sequence,
        }
        return {
            "type": "feature_set",
            "data": {"symbol": self.scope.symbol, "timeframe": self.scope.timeframe, "latest": row, "featureRows": [row]},
            "meta": {"schemaVersion": EXECUTION_FEEDBACK_VERSION, "visibility": "next_bar_only", "incremental": True},
            "trace": {},
            "artifacts": {"featureRows": [dict(row)]},
            "stats": {"rows": 1, "entryFills": len(self.receipts)},
        }


class ExecutionFeedbackLedger:
    """One execution scope, one immutable read and one commit per decision bar.

    ``begin_bar`` must precede every fill on that bar. On evaluation failure do
    not commit: retrying the same boundary returns the identical snapshot and
    pending receipts remain intact. Commit does not publish current-bar fills.
    Order and event facts survive closes/cancellations; neither has a delete API.
    """
    def __init__(self, scope: ExecutionFeedbackScope, *, max_pending_receipts: int = 4096) -> None:
        if not isinstance(scope, ExecutionFeedbackScope):
            raise ValueError("execution_feedback_scope_invalid")
        if isinstance(max_pending_receipts, bool) or not isinstance(max_pending_receipts, int) or max_pending_receipts < 1:
            raise ValueError("execution_feedback_capacity_invalid")
        self.scope = scope
        self.max_pending_receipts = max_pending_receipts
        self._orders: dict[str, tuple[str, str, str, str | None]] = {}
        self._events: dict[str, tuple[Any, ...]] = {}
        self._pending: deque[AppliedEntryReceipt] = deque()
        self._sequence = 0
        self._visible_sequence = 0
        self._snapshot: ExecutionFeedbackSnapshot | None = None
        self._last_committed_bar_index: int | None = None
        self._last_committed_timestamp: str | None = None

    def begin_bar(self, bar_index: int, timestamp: datetime | str) -> ExecutionFeedbackSnapshot:
        if isinstance(bar_index, bool) or not isinstance(bar_index, int) or bar_index < 0:
            raise ValueError("execution_feedback_bar_index_invalid")
        stamp = _timestamp(timestamp)
        if self._snapshot is not None:
            if (bar_index, stamp) == (self._snapshot.bar_index, self._snapshot.timestamp):
                return self._snapshot
            raise ValueError("execution_feedback_uncommitted_bar")
        if self._last_committed_bar_index is not None:
            if bar_index != self._last_committed_bar_index + 1:
                raise ValueError("execution_feedback_nonconsecutive_bar")
            if datetime.fromisoformat(stamp) <= datetime.fromisoformat(self._last_committed_timestamp):
                raise ValueError("execution_feedback_clock_not_increasing")
        visible: list[AppliedEntryReceipt] = []
        for receipt in self._pending:
            if receipt.visible_from_bar_index > bar_index:
                break
            visible.append(receipt)
        watermark = visible[-1].sequence if visible else self._visible_sequence
        self._snapshot = ExecutionFeedbackSnapshot(self.scope, bar_index, stamp, tuple(visible), watermark)
        return self._snapshot

    def record_applied_entry(
        self, order_id: str, execution_feedback_ref: str, quantity: float,
        timestamp: datetime | str, *, entry: bool = True, symbol: str | None = None,
        side: str = "long", event_id: str | None = None,
        entry_intent_id: str | None = None, scope: ExecutionFeedbackScope | None = None,
        observed_at: datetime | str | None = None,
    ) -> bool:
        if scope is not None and scope != self.scope:
            raise ValueError("execution_feedback_scope_mismatch")
        if not isinstance(entry, bool):
            raise ValueError("execution_feedback_entry_invalid")
        if not entry:
            return False
        if isinstance(quantity, bool) or not isinstance(quantity, (int, float)) or not math.isfinite(quantity):
            raise ValueError("execution_feedback_quantity_invalid")
        if quantity <= 0:
            return False
        if self._snapshot is None:
            raise ValueError("execution_feedback_bar_not_started")
        order_id = _identity(order_id, "order_id")
        ref = validate_execution_feedback_ref(execution_feedback_ref)
        instrument = self.scope.symbol if symbol is None else _identity(symbol, "symbol")
        if instrument != self.scope.symbol:
            raise ValueError("execution_feedback_scope_mismatch")
        if side not in {"long", "short"}:
            raise ValueError("execution_feedback_side_invalid")
        stamp = _timestamp(timestamp)
        observed = (_timestamp(observed_at) if observed_at is not None else
                    max(datetime.fromisoformat(stamp), datetime.fromisoformat(self._snapshot.timestamp)).isoformat())
        if datetime.fromisoformat(observed) < datetime.fromisoformat(stamp):
            raise ValueError("execution_feedback_observed_clock_invalid")
        if event_id is not None:
            _identity(event_id, "event_id")
        if entry_intent_id is not None:
            _identity(entry_intent_id, "entry_intent_id")
        binding = (ref, instrument, side, entry_intent_id)
        if order_id in self._orders and self._orders[order_id] != binding:
            raise ValueError("execution_feedback_order_binding_conflict")
        event = (order_id, binding, float(quantity), stamp)
        if event_id is not None and event_id in self._events:
            if self._events[event_id] != event:
                raise ValueError("execution_feedback_event_conflict")
            return False
        if order_id in self._orders:
            if event_id is not None:
                self._events[event_id] = event
            return False
        if len(self._pending) >= self.max_pending_receipts:
            raise ValueError("execution_feedback_pending_capacity_exceeded")
        sequence = self._sequence + 1
        receipt = AppliedEntryReceipt(
            scope=self.scope, sequence=sequence, order_id=order_id,
            execution_feedback_ref=ref, symbol=instrument, side=side,
            quantity=float(quantity), timestamp=stamp, observed_at=observed,
            observed_bar_index=self._snapshot.bar_index,
            visible_from_bar_index=self._snapshot.bar_index + 1,
            event_id=event_id, entry_intent_id=entry_intent_id,
        )
        self._orders[order_id] = binding
        if event_id is not None:
            self._events[event_id] = event
        self._sequence = sequence
        self._pending.append(receipt)
        return True

    def commit_bar(self, bar_index: int) -> None:
        snapshot = self._snapshot
        if snapshot is None or type(bar_index) is not int or bar_index != snapshot.bar_index:
            raise ValueError("execution_feedback_commit_boundary_invalid")
        for receipt in snapshot.receipts:
            if not self._pending or self._pending[0] != receipt:
                raise ValueError("execution_feedback_pending_inconsistent")
            self._pending.popleft()
        self._visible_sequence = snapshot.entry_fill_sequence
        self._last_committed_bar_index = snapshot.bar_index
        self._last_committed_timestamp = snapshot.timestamp
        self._snapshot = None


def execution_feedback_dependent_node_ids(workflow: Any) -> frozenset[str]:
    nodes = {node.node_id for node in workflow.nodes if node.type == "source.execution_feedback"}
    pending = list(nodes)
    outgoing: dict[str, list[str]] = {}
    for edge in workflow.edges:
        outgoing.setdefault(edge.from_node_id, []).append(edge.to_node_id)
    while pending:
        for target in outgoing.get(pending.pop(), ()):
            if target not in nodes:
                nodes.add(target)
                pending.append(target)
    return frozenset(nodes)


def has_execution_feedback(value: Any) -> bool:
    """Inspect known workflow/package envelopes without compiling or executing.

    Disabled nodes still declare an unsupported capability for deployment and
    export admission. Unrelated arbitrary metadata is never treated as a graph.
    """
    if hasattr(value, "model_dump"):
        value = value.model_dump(by_alias=True, mode="json")
    if not isinstance(value, Mapping):
        return False
    nodes = value.get("nodes")
    if isinstance(nodes, (list, tuple)) and any(
        isinstance(node, Mapping) and node.get("type") == "source.execution_feedback"
        for node in nodes
    ):
        return True
    return any(has_execution_feedback(value[key]) for key in (
        "normalizedSpec", "stageGraphSpec", "workflow", "spec", "strategyPackage",
        "workflowDefinition", "manifest", "signalGraph", "strategySpec", "packageBundle",
    ) if key in value)


def project_execution_feedback_merge_frames(
    frames: Mapping[str, list[dict[str, Any]]],
    envelopes: Mapping[str, Any],
    *,
    feedback_aliases: frozenset[str],
    snapshot: ExecutionFeedbackSnapshot,
) -> dict[str, list[dict[str, Any]]]:
    """Remove only declared older context before a current-decision merge.

    The engine must establish aliases from real source.execution_feedback graph
    edges. This is not a general row merge policy: unannotated histories remain
    untouched and the strict row merge still checks every retained join key.
    """
    if not isinstance(snapshot, ExecutionFeedbackSnapshot) or not feedback_aliases:
        raise ValueError("execution_feedback_merge_provider_unavailable")
    boundary = datetime.fromisoformat(snapshot.timestamp)
    for alias in feedback_aliases:
        rows = frames.get(alias)
        if not rows or len(rows) != 1:
            raise ValueError("execution_feedback_merge_source_rows_invalid")
        row = rows[0]
        if (row.get("symbol") != snapshot.scope.symbol
                or _timestamp(row.get("timestamp")) != snapshot.timestamp
                or row.get("entryFillRefs") != list(snapshot.entry_fill_refs)
                or type(row.get("entryFillSequence")) is not int
                or row.get("entryFillSequence") != snapshot.entry_fill_sequence):
            raise ValueError("execution_feedback_merge_source_snapshot_mismatch")
    projected = dict(frames)
    for alias, rows in frames.items():
        envelope = envelopes.get(alias)
        meta = envelope.get("meta") if isinstance(envelope, Mapping) else None
        count = meta.get("incrementalReplayContextRows") if isinstance(meta, Mapping) else None
        if count is None:
            continue
        if type(count) is not int or not 0 <= count < len(rows):
            raise ValueError("execution_feedback_merge_context_invalid")
        if alias in feedback_aliases and count:
            raise ValueError("execution_feedback_merge_source_context_invalid")
        previous: datetime | None = None
        for row in rows[:count]:
            timestamp = datetime.fromisoformat(_timestamp(row.get("timestamp")))
            if (row.get("symbol") != snapshot.scope.symbol or timestamp >= boundary
                    or (previous is not None and timestamp <= previous)):
                raise ValueError("execution_feedback_merge_context_clock_invalid")
            previous = timestamp
        # Do not mutate upstream state-machine rows or envelope metadata.
        projected[alias] = rows[count:]
    for rows in projected.values():
        if len(rows) == 1:
            row = rows[0]
            if (str(row.get("symbol") or "").strip().upper() != snapshot.scope.symbol
                    or _timestamp(row.get("timestamp")) != snapshot.timestamp):
                raise ValueError("execution_feedback_merge_current_clock_mismatch")
    return projected
