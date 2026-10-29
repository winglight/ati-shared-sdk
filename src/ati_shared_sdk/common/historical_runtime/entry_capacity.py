"""Frozen strategy entry capacity and a single native portfolio's lot ownership.

Slots count one-contract entries, including accepted pending reservations. This
is a strategy holding constraint, independent of account Risk and compute slots.
The historical owner calls these synchronous transitions after authoritative
order/fill results; this module neither sends orders nor interprets callbacks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ENTRY_CAPACITY_VERSION = "historical-entry-capacity.v1"
ENTRY_CAPACITY_GATE = "entry_capacity.v1"


class HistoricalEntryCapacitySpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True, strict=True)

    schema_version: Literal["historical-entry-capacity.v1"] = Field(alias="schemaVersion")
    max_concurrent_entries: Literal[1, 2, 5] = Field(alias="maxConcurrentEntries")
    per_entry_quantity: Literal[1] = Field(alias="perEntryQuantity")
    direction_policy: Literal["single_direction"] = Field(alias="directionPolicy")
    opposite_signal_policy: Literal["close_only_when_enabled"] = Field(alias="oppositeSignalPolicy")

    @field_validator("max_concurrent_entries", "per_entry_quantity", mode="before")
    @classmethod
    def exact_integer(cls, value):
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError("entry capacity requires explicit integer contract counts")
        return value

    def content_hash(self):
        wire = json.dumps(
            self.model_dump(mode="json", by_alias=True),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
        return hashlib.sha256(wire).hexdigest()


@dataclass(frozen=True)
class EntryCapacityScope:
    run_id: str
    workflow_hash: str
    request_hash: str
    symbol: str
    timeframe: str
    contract_hash: str
    runtime_digest: str

    def __post_init__(self):
        for value in (self.run_id, self.symbol, self.timeframe):
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError("entry_capacity_scope_invalid")
        for value in (
            self.workflow_hash,
            self.request_hash,
            self.contract_hash,
            self.runtime_digest,
        ):
            if (
                not isinstance(value, str)
                or len(value) != 64
                or any(c not in "0123456789abcdef" for c in value)
            ):
                raise ValueError("entry_capacity_scope_hash_invalid")
        if self.symbol != self.symbol.upper():
            raise ValueError("entry_capacity_symbol_invalid")


@dataclass
class EntryLot:
    order_id: str
    side: Literal["long", "short"]
    identity_hash: str
    pending_order: Any = None
    position: Any = None
    pending_exit_order: Any = None


@dataclass
class EntryCapacityLedger:
    scope: EntryCapacityScope
    spec: HistoricalEntryCapacitySpec
    lots: dict[str, EntryLot] = field(default_factory=dict)
    # Terminal identities remain part of the same native checkpoint. A late
    # duplicate fill must not reopen a lot after its real exit.
    order_identities: dict[str, tuple[str, str]] = field(default_factory=dict)
    fill_receipts: dict[str, str] = field(default_factory=dict)
    exit_receipts: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        if self.scope.contract_hash != self.spec.content_hash():
            raise ValueError("entry_capacity_contract_hash_mismatch")
        self.assert_invariants()

    def validate_scope(self, scope: EntryCapacityScope, spec: HistoricalEntryCapacitySpec):
        if self.scope != scope or self.spec != spec:
            raise ValueError("entry_capacity_checkpoint_scope_mismatch")
        self.assert_invariants()

    @staticmethod
    def _ref(value):
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError("entry_capacity_identity_invalid")
        return value

    @property
    def occupied_entries(self):
        return len(self.lots)

    @property
    def open_positions(self):
        return tuple(lot.position for lot in self.lots.values() if lot.position is not None)

    @property
    def pending_entries(self):
        return tuple(
            lot.pending_order
            for lot in self.lots.values()
            if lot.position is None and lot.pending_order is not None
        )

    @property
    def direction(self):
        return next(iter(self.lots.values())).side if self.lots else None

    def admission_reason(self, side):
        if side not in {"long", "short"}:
            raise ValueError("entry_capacity_side_invalid")
        if self.direction is not None and side != self.direction:
            return "DIRECTION_CONFLICT"
        if self.occupied_entries >= self.spec.max_concurrent_entries:
            return "CAPACITY_FULL"
        return None

    def reserve(self, order_id, *, side, identity_hash, pending_order):
        order_id = self._ref(order_id)
        identity_hash = self._ref(identity_hash)
        old = self.order_identities.get(order_id)
        if old is not None:
            if old != (side, identity_hash):
                raise ValueError("entry_capacity_order_identity_conflict")
            return self.lots.get(order_id)
        reason = self.admission_reason(side)
        if reason is not None:
            raise ValueError(reason)
        if pending_order is None:
            raise ValueError("entry_capacity_pending_order_required")
        if (
            pending_order.order_id != order_id
            or pending_order.symbol != self.scope.symbol
            or pending_order.quantity != 1
            or pending_order.side != ("BUY" if side == "long" else "SELL")
        ):
            raise ValueError("entry_capacity_pending_order_scope_mismatch")
        lot = EntryLot(order_id, side, identity_hash, pending_order=pending_order)
        self.order_identities[order_id] = (side, identity_hash)
        self.lots[order_id] = lot
        self.assert_invariants()
        return lot

    def apply_fill(self, order_id, *, fill_ref, position):
        fill_ref = self._ref(fill_ref)
        seen = self.fill_receipts.get(fill_ref)
        if seen is not None:
            if seen != order_id:
                raise ValueError("entry_capacity_fill_identity_conflict")
            return self.lots.get(order_id)
        lot = self.lots.get(order_id)
        if lot is None or lot.position is not None:
            raise ValueError("entry_capacity_fill_without_reservation")
        if (
            position is None
            or isinstance(position.quantity, bool)
            or position.quantity != 1
            or position.symbol != self.scope.symbol
            or str(position.side).lower() != lot.side
        ):
            raise ValueError("entry_capacity_requires_one_contract_fill")
        context = getattr(position, "ee_context", None)
        if context is not None and any(
            context is getattr(other.position, "ee_context", None)
            for other in self.lots.values()
            if other.position is not None
        ):
            raise ValueError("entry_capacity_shared_ee_context")
        self.fill_receipts[fill_ref] = order_id
        lot.position, lot.pending_order = position, None
        self.assert_invariants()
        return lot

    def release_pending(self, order_id, *, terminal_state):
        if terminal_state not in {"CANCELED", "CANCELLED", "EXPIRED", "REJECTED"}:
            raise ValueError("entry_capacity_terminal_state_required")
        if order_id not in self.order_identities:
            raise ValueError("entry_capacity_unknown_order")
        lot = self.lots.get(order_id)
        if lot is None or lot.position is not None:
            # A late cancellation cannot release an already-filled position.
            return False
        del self.lots[order_id]
        self.assert_invariants()
        return True

    def apply_closed_lot(self, order_id, *, exit_ref):
        exit_ref = self._ref(exit_ref)
        seen = self.exit_receipts.get(exit_ref)
        if seen is not None:
            if seen != order_id:
                raise ValueError("entry_capacity_exit_identity_conflict")
            return False
        lot = self.lots.get(order_id)
        if lot is None or lot.position is None:
            raise ValueError("entry_capacity_exit_without_position")
        self.exit_receipts[exit_ref] = order_id
        del self.lots[order_id]
        self.assert_invariants()
        return True

    def assert_invariants(self):
        if len(self.lots) > self.spec.max_concurrent_entries:
            raise ValueError("entry_capacity_overflow")
        if len({lot.side for lot in self.lots.values()}) > 1:
            raise ValueError("entry_capacity_mixed_directions")
        for key, lot in self.lots.items():
            if key != lot.order_id or self.order_identities.get(key) != (
                lot.side,
                lot.identity_hash,
            ):
                raise ValueError("entry_capacity_lot_identity_conflict")
            if (lot.position is None) == (lot.pending_order is None):
                raise ValueError("entry_capacity_lot_state_invalid")
            if lot.position is not None and lot.position.quantity != 1:
                raise ValueError("entry_capacity_requires_one_contract_fill")
            if lot.position is not None and lot.position.symbol != self.scope.symbol:
                raise ValueError("entry_capacity_lot_symbol_mismatch")


ENTRY_CAPACITY_INPUT_KEY = "entryCapacitySnapshot"


@dataclass(frozen=True)
class EntryCapacityPosition:
    lot_id: str
    symbol: str
    side: str
    quantity: float
    entry_price: float
    entry_time: str
    owner_route_key: str | None
    route_episode_id: str | None
    producer_node_id: str | None

    def to_context(self):
        return {
            "lotId": self.lot_id,
            "symbol": self.symbol,
            "isFlat": False,
            "side": self.side,
            "quantity": self.quantity,
            "entryPrice": self.entry_price,
            "entryTime": self.entry_time,
            "ownerRouteKey": self.owner_route_key,
            "entryRouteEpisodeId": self.route_episode_id,
            "entryProducerNodeId": self.producer_node_id,
        }


@dataclass(frozen=True)
class EntryCapacitySnapshot:
    scope: EntryCapacityScope
    timestamp: str
    maximum: int
    direction: str | None
    positions: tuple[EntryCapacityPosition, ...]
    pending_entry_ids: tuple[str, ...]
    pending_exit_ids: tuple[str, ...]

    def __post_init__(self):
        from datetime import datetime

        stamp = datetime.fromisoformat(self.timestamp.replace("Z", "+00:00"))
        occupied = len(self.positions) + len(self.pending_entry_ids)
        if (
            stamp.tzinfo is None
            or self.maximum not in {1, 2, 5}
            or occupied > self.maximum
            or (self.direction is None) != (occupied == 0)
            or self.direction not in {None, "long", "short"}
            or any(
                p.quantity != 1 or p.side != self.direction or p.symbol != self.scope.symbol
                for p in self.positions
            )
            or len({p.lot_id for p in self.positions} | set(self.pending_entry_ids)) != occupied
            or len(set(self.pending_exit_ids)) != len(self.pending_exit_ids)
        ):
            raise ValueError("entry_capacity_snapshot_invalid")

    @property
    def symbol(self):
        return self.scope.symbol

    @property
    def timeframe(self):
        return self.scope.timeframe

    @property
    def workflow_hash(self):
        return self.scope.workflow_hash

    @property
    def occupied_entries(self):
        return len(self.positions) + len(self.pending_entry_ids)

    @classmethod
    def from_owner(cls, book, timestamp):
        from datetime import UTC

        book.assert_invariants()
        return cls(
            book.scope,
            timestamp.astimezone(UTC).isoformat(),
            book.spec.max_concurrent_entries,
            book.direction,
            tuple(
                EntryCapacityPosition(
                    lot.order_id,
                    p.symbol,
                    p.side.lower(),
                    p.quantity,
                    p.entry_price,
                    p.entry_time.isoformat(),
                    p.owner_route_key,
                    p.entry_route_episode_id,
                    p.entry_producer_node_id,
                )
                for lot in book.lots.values()
                if (p := lot.position) is not None
            ),
            tuple(p.order_id for p in book.pending_entries),
            tuple(
                lot.pending_exit_order.order_id
                for lot in book.lots.values()
                if lot.pending_exit_order is not None
            ),
        )

    def blocks_entry(self, signal):
        side = str(signal.get("side") or signal.get("action") or "").upper()
        side = "long" if side in {"BUY", "LONG"} else "short" if side in {"SELL", "SHORT"} else None
        # Opposite signals remain available to each lot's EE. Only the native
        # admission owner can create entries, and it rejects direction conflicts.
        return side is not None and side == self.direction and self.occupied_entries >= self.maximum


def apply_entry_capacity_gate(evaluation, *, workflow, inputs, runtime_mode):
    """Read-only DSL admission projection; opposite signals still reach EE."""
    from dataclasses import replace
    from datetime import UTC, datetime
    from ati_shared_sdk.common.execution_feedback import execution_feedback_workflow_hash

    if (
        runtime_mode not in {"backtest", "simulation", "research", "replay"}
        or workflow.workflow_config.evaluation_mode != "stateful_bar"
    ):
        raise ValueError("entry_capacity_runtime_unsupported")
    snapshot = inputs.get(ENTRY_CAPACITY_INPUT_KEY)
    if not isinstance(snapshot, EntryCapacitySnapshot):
        raise ValueError("entry_capacity_native_provider_required")
    if (
        snapshot.scope.workflow_hash != execution_feedback_workflow_hash(workflow)
        or snapshot.scope.symbol != str(workflow.execution_profile.symbol).upper()
        or snapshot.scope.timeframe != workflow.execution_profile.timeframe
    ):
        raise ValueError("entry_capacity_provider_scope_mismatch")
    raw = inputs.get("bar", {}).get("timestamp")
    stamp = (
        raw
        if isinstance(raw, datetime)
        else datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    )
    if stamp.tzinfo is None or stamp.astimezone(UTC).isoformat() != snapshot.timestamp:
        raise ValueError("entry_capacity_provider_clock_mismatch")

    def admitted(rows):
        return [row for row in rows if not snapshot.blocks_entry(row)]

    signals, runtime = admitted(evaluation.signals), admitted(evaluation.runtime_signals)
    return replace(
        evaluation,
        signals=signals,
        runtime_signals=runtime,
        latest_signal=(runtime or signals or [None])[-1],
        rule_traces={
            **evaluation.rule_traces,
            "executionGate": {
                "contract": ENTRY_CAPACITY_GATE,
                "occupiedEntries": snapshot.occupied_entries,
                "maxConcurrentEntries": snapshot.maximum,
                "direction": snapshot.direction,
                "blockedEntries": len(evaluation.signals) - len(signals),
            },
        },
    )


ENTRY_CAPACITY_FEATURES = frozenset(
    {
        "executionEntryCapacityAvailable",
        "executionOccupiedEntries",
        "executionMaxEntries",
        "executionOpenEntryCount",
        "executionPendingEntryCount",
        "executionPendingExitCount",
    }
)


def require_entry_capacity_snapshot(
    value, *, workflow_hash, symbol, timeframe, timestamp, runtime_mode
):
    from datetime import UTC, datetime
    from ati_shared_sdk.common.workflow_timeframes import normalize_workflow_timeframe_token

    if runtime_mode not in {"backtest", "simulation", "research", "replay"}:
        raise ValueError("entry_capacity_runtime_unsupported")
    if not isinstance(value, EntryCapacitySnapshot):
        raise ValueError("entry_capacity_native_provider_required")
    if (
        value.scope.workflow_hash != workflow_hash
        or value.symbol != str(symbol).upper()
        or normalize_workflow_timeframe_token(value.timeframe)
        != normalize_workflow_timeframe_token(timeframe)
    ):
        raise ValueError("entry_capacity_provider_scope_mismatch")
    stamp = (
        timestamp
        if isinstance(timestamp, datetime)
        else datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
    )
    if stamp.tzinfo is None or stamp.astimezone(UTC).isoformat() != value.timestamp:
        raise ValueError("entry_capacity_provider_clock_mismatch")
    return value


def entry_capacity_feature_row(snapshot, *, timezone):
    from ati_shared_sdk.common.execution_position_context import (
        ExecutionPositionContextSnapshot,
        execution_position_feature_row,
    )

    quantity = sum(p.quantity for p in snapshot.positions)
    actual = ExecutionPositionContextSnapshot(
        snapshot.scope.workflow_hash,
        snapshot.symbol,
        snapshot.timeframe,
        snapshot.timestamp,
        quantity,
        snapshot.direction if quantity else None,
        next(iter(snapshot.pending_entry_ids), None),
        next(iter(snapshot.pending_exit_ids), None),
    )
    return {
        **execution_position_feature_row(actual, timezone=timezone),
        "executionEntryCapacityAvailable": snapshot.occupied_entries < snapshot.maximum,
        "executionOccupiedEntries": snapshot.occupied_entries,
        "executionMaxEntries": snapshot.maximum,
        "executionOpenEntryCount": len(snapshot.positions),
        "executionPendingEntryCount": len(snapshot.pending_entry_ids),
        "executionPendingExitCount": len(snapshot.pending_exit_ids),
    }
