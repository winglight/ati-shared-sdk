"""One exact bar-label grid for a session with optional matching pauses.

Matching intervals partition trading availability, never session identity. The
legacy continuous grid is unchanged, including its last partial-duration label.
Only multi-interval sessions require aligned boundaries, so bars cannot bridge
an exchange pause. Callers authenticate calendar provenance before using rows.
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any


def _instant(value: Any) -> datetime:
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError("naive timestamp")
        return result.astimezone(UTC)
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("session grid requires aware timestamps") from exc


def canonical_matching_intervals(row: Mapping[str, Any]) -> tuple[tuple[datetime, datetime], ...]:
    """Validate a complete ordered envelope; absent intervals mean continuous.

    Explicit null/empty/malformed intervals are not an absence fallback. First
    and last matching boundaries must equal the session's outer boundaries.
    Touching intervals merge canonically; they do not introduce a pause.
    """
    if not isinstance(row, Mapping):
        raise ValueError("session grid requires a session object")
    opened, closed = _instant(row.get("sessionOpen")), _instant(row.get("sessionClose"))
    if opened >= closed:
        raise ValueError("session grid requires positive session width")
    if "matchingIntervals" not in row:
        return ((opened, closed),)
    values = row["matchingIntervals"]
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError("session matching intervals must be nonempty")
    result = []
    previous = None
    for item in values:
        if not isinstance(item, Mapping):
            raise ValueError("invalid session matching interval")
        start, end = _instant(item.get("startTime")), _instant(item.get("endTime"))
        if not opened <= start < end <= closed or previous is not None and start < previous:
            raise ValueError("session matching intervals overlap or exceed their envelope")
        if result and start == previous:
            result[-1] = (result[-1][0], end)
        else:
            result.append((start, end))
        previous = end
    if result[0][0] != opened or result[-1][1] != closed:
        raise ValueError("session matching intervals do not cover envelope boundaries")
    return tuple(result)


@dataclass(frozen=True, slots=True)
class SessionBarGrid:
    """O(matching intervals) immutable index, never O(bar count) retained labels."""
    step: timedelta
    segments: tuple[tuple[datetime, int, int], ...]
    count: int

    def index_of(self, timestamp: Any) -> int | None:
        stamp = _instant(timestamp)
        for first, count, offset in self.segments:
            position, remainder = divmod(stamp - first, self.step)
            if not remainder and 0 <= position < count:
                return offset + position
        return None

    def iter_labels(self) -> Iterator[datetime]:
        for first, count, _ in self.segments:
            for index in range(count):
                yield first + index * self.step

    def clipped(self, *, start: Any, end: Any) -> SessionBarGrid:
        """Intersect existing labels with [start,end) in O(segment count)."""
        lower, upper = _instant(start), _instant(end)
        if lower > upper:
            raise ValueError("session grid clipping bounds are reversed")
        segments = []
        size = 0
        for first, count, _ in self.segments:
            left = max(0, -(-(lower - first) // self.step))
            right = min(count, -(-(upper - first) // self.step))
            retained = max(0, right - left)
            if retained:
                segments.append((first + left * self.step, retained, size))
                size += retained
        return SessionBarGrid(self.step, tuple(segments), size)


def session_bar_grid(row: Mapping[str, Any], step: timedelta, *,
                     start: Any = None, end: Any = None) -> SessionBarGrid:
    """Return original bar-start labels clipped to [start,end), without rebasing.

    Continuous sessions preserve the established ceil-duration grid. Paused
    sessions instead require exact interval alignment to that same anchor;
    unsupported partial bars at a pause fail closed rather than be invented.
    """
    if not isinstance(step, timedelta) or step <= timedelta(0):
        raise ValueError("session grid requires a positive timedelta step")
    intervals = canonical_matching_intervals(row)
    anchor, close = intervals[0][0], intervals[-1][1]
    lower = anchor if start is None else _instant(start)
    upper = close if end is None else _instant(end)
    if lower > upper:
        raise ValueError("session grid clipping bounds are reversed")
    if len(intervals) > 1 and any((bound - anchor) % step for pair in intervals for bound in pair):
        raise ValueError("paused session boundaries must align to the bar grid")
    result = []
    count = 0
    for opened, closed in intervals:
        first = max(0, -(-(lower - opened) // step))
        last = min(-(-(closed - opened) // step), -(-(upper - opened) // step))
        size = max(0, last - first)
        if size:
            result.append((opened + first * step, size, count))
            count += size
    return SessionBarGrid(step, tuple(result), count)


def session_bar_starts(row: Mapping[str, Any], step: timedelta, *,
                       start: Any = None, end: Any = None) -> tuple[datetime, ...]:
    """Materialize one grid when needed; streaming consumers keep the compact index."""
    return tuple(session_bar_grid(row, step, start=start, end=end).iter_labels())


def session_interval_manifest_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    """Preserve old continuous manifest bytes; retain certified pause identity."""
    intervals = canonical_matching_intervals(row)
    if len(intervals) == 1:
        return {}
    return {"matchingIntervals": [
        {"startTime": start.isoformat().replace("+00:00", "Z"),
         "endTime": end.isoformat().replace("+00:00", "Z")}
        for start, end in intervals
    ]}
