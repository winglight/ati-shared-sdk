"""Typed read-only projection of the actual historical execution owner's ledger.

This is a snapshot, not a second position/order ledger. Only adapters holding
actual applied position and pending-order objects construct it at decision time.
Serialized strategy inputs cannot stand in for this provider.
"""
from dataclasses import dataclass
from datetime import UTC, datetime
import math
from typing import Any

EXECUTION_POSITION_INPUT_KEY = 'executionPositionContextSnapshot'


@dataclass(frozen=True)
class ExecutionPositionContextSnapshot:
    workflow_hash: str
    symbol: str
    timeframe: str
    timestamp: str
    quantity: float
    side: str | None
    pending_entry_order_id: str | None
    pending_exit_order_id: str | None

    def __post_init__(self):
        stamp = datetime.fromisoformat(self.timestamp.replace('Z', '+00:00'))
        if (stamp.tzinfo is None or not self.workflow_hash or not self.symbol or not self.timeframe
                or type(self.quantity) not in (int, float) or not math.isfinite(self.quantity) or self.quantity < 0
                or self.side not in {None, 'long', 'short'} or bool(self.quantity) != (self.side is not None)):
            raise ValueError('execution_position_snapshot_invalid')

    @classmethod
    def from_owner(cls, *, workflow_hash: str, symbol: str, timeframe: str, bar: Any,
                   position: Any, pending_entry: Any, pending_exit: Any):
        raw = bar['timestamp']
        stamp = raw if isinstance(raw, datetime) else datetime.fromisoformat(raw.replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            raise ValueError('execution_position_clock_invalid')
        return cls(workflow_hash, symbol, timeframe, stamp.astimezone(UTC).isoformat(),
            float(position.quantity) if position is not None else 0.,
            position.side.lower() if position is not None else None,
            str(pending_entry.order_id) if pending_entry is not None else None,
            str(pending_exit.order_id) if pending_exit is not None else None)

    def to_feature_set(self):
        row = {'symbol': self.symbol, 'timeframe': self.timeframe, 'timestamp': self.timestamp,
               'executionIsFlat': self.quantity == 0, 'executionQuantity': self.quantity,
               'executionPendingEntry': self.pending_entry_order_id is not None,
               'executionPendingExit': self.pending_exit_order_id is not None}
        return {'type': 'feature_set', 'data': {'symbol': self.symbol, 'timeframe': self.timeframe,
                'latest': row, 'featureRows': [row]}, 'meta': {'executionOwner': 'APPLIED_NATIVE_LEDGER'},
                'artifacts': {'featureRows': [dict(row)]}, 'trace': {}, 'stats': {'rows': 1}}


EXECUTION_POSITION_FEATURES = frozenset({
    'executionIsFlat', 'executionQuantity', 'executionPendingEntry', 'executionPendingExit',
    'executionLocalDate', 'executionBarStartTime', 'executionBarCloseTime',
    'executionTimestampEpoch', 'executionBarEndEpoch',
})


def require_execution_position_snapshot(value, *, workflow_hash, symbol, timeframe, timestamp, runtime_mode):
    """Verify the existing native provider before exposing its current row."""
    from .workflow_timeframes import normalize_workflow_timeframe_token
    if runtime_mode not in {'backtest', 'simulation', 'research', 'replay'}:
        raise ValueError('execution_position_runtime_unsupported')
    if not isinstance(value, ExecutionPositionContextSnapshot):
        raise ValueError('execution_position_provider_unavailable')
    if (value.workflow_hash != workflow_hash or value.symbol != str(symbol).upper()
            or normalize_workflow_timeframe_token(value.timeframe) != normalize_workflow_timeframe_token(timeframe)):
        raise ValueError('execution_position_scope_mismatch')
    stamp = timestamp if isinstance(timestamp, datetime) else datetime.fromisoformat(str(timestamp).replace('Z','+00:00'))
    if stamp.tzinfo is None or stamp.utcoffset() is None or stamp.astimezone(UTC).isoformat() != value.timestamp:
        raise ValueError('execution_position_clock_mismatch')
    return value


def execution_position_feature_row(snapshot, *, timezone):
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    from .workflow_timeframes import require_fixed_bar_timeframe_seconds
    stamp = datetime.fromisoformat(snapshot.timestamp.replace('Z', '+00:00'))
    end = stamp + timedelta(seconds=require_fixed_bar_timeframe_seconds(snapshot.timeframe))
    zone = ZoneInfo(timezone)
    return {**snapshot.to_feature_set()['data']['latest'],
        'executionLocalDate': stamp.astimezone(zone).date().isoformat(),
        'executionBarStartTime': stamp.astimezone(zone).strftime('%H:%M:%S'),
        'executionBarCloseTime': end.astimezone(zone).strftime('%H:%M:%S'),
        'executionTimestampEpoch': stamp.timestamp(), 'executionBarEndEpoch': end.timestamp()}
