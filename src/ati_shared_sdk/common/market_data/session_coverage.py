"""Exact session coverage accumulated from bounded batches of timestamps."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.market_data.research_coverage import evaluate_bar_coverage, missing_bar_ranges, sum_bar_coverage, timeframe_step
from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile, exact_session_schedule

RESEARCH_SESSION_COVERAGE_VERSION = "research-session-coverage.redis.v1"


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError("session coverage requires typed timestamps")
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def _text(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


@dataclass(slots=True)
class _Session:
    label: str
    opened: datetime
    closed: datetime
    query_start: datetime
    first: datetime
    # One byte per expected slot, instead of retaining an unbounded stream
    # of datetimes or full OHLC records. Duplicates are counted, never erased.
    observed: bytearray
    matching_intervals: tuple[tuple[datetime, datetime], ...] | None = None
    duplicate: int = 0
    off_grid: int = 0


class SessionCoverageAccumulator:
    """Accumulate one dataset's exact exchange grid, preserving bad labels.

    Batch order and chunk boundaries do not matter. Session membership follows
    ``calendar_worker``: exact cash RTH or bounded continuous CME equity ETH;
    US equity daily bars use exchange-local midnight. End is always exclusive.
    No Redis, HTTP, filesystem, OHLC values or cached row counts are involved.
    """

    def __init__(
        self, *, symbol: str, timeframe: str, instrument_id: str,
        calendar_code: str, session: str, timezone_name: str,
        start: datetime, end: datetime, source_version: str, source_manifest: str,
    ) -> None:
        self.symbol = symbol.strip().upper()
        self.timeframe = timeframe.strip().lower().removeprefix("bar_")
        if (not self.timeframe or self.timeframe[-1] not in {"m", "h", "d"}
                or not self.timeframe[:-1].isdigit() or int(self.timeframe[:-1]) <= 0
                or (self.timeframe.endswith("d") and self.timeframe != "1d")):
            raise ValueError("unsupported timeframe for exact session coverage")
        if not self.symbol or not instrument_id.endswith("." + self.symbol):
            raise ValueError("session coverage dataset identity is inconsistent")
        if (not isinstance(source_version, str) or not source_version
                or not isinstance(source_manifest, str) or not source_manifest):
            raise ValueError("session coverage source identity is missing")
        if start.tzinfo is None or end.tzinfo is None:
            raise ValueError("session coverage window must be timezone-aware")
        self.start, self.end = _utc(start), _utc(end)
        if self.start >= self.end:
            raise ValueError("session coverage end must follow start")
        self.step = timeframe_step(self.timeframe)
        profile = exact_session_profile(calendar_code, session, instrument_id, self.timeframe)
        self.daily = self.timeframe == "1d"
        self.zone = ZoneInfo(profile.timezone)
        ZoneInfo(timezone_name)  # Validate the catalog's displayed timezone.
        if timezone_name != profile.timezone:
            raise ValueError("session coverage timezone does not match the exact session profile")
        self.identity = {
            "datasetKey": f"{self.symbol}|{self.timeframe}",
            "instrumentId": instrument_id, "symbol": self.symbol, "timeframe": self.timeframe,
            "datasetVersion": source_version, "manifestHash": source_manifest,
            "calendar": calendar_code, "sessionProfile": profile.name,
            "session": session, "timezone": timezone_name,
        }
        schedule = exact_session_schedule(profile, instrument_id, self.start, self.end)
        self.identity.update(schedule["identity"])
        self.sessions: list[_Session] = []
        for row in schedule["sessions"]:
            opened, closed = _utc(row["sessionOpen"]), _utc(row["sessionClose"])
            day = row["date"]
            query_start = (
                datetime.fromisoformat(day).replace(tzinfo=self.zone).astimezone(UTC)
                if self.daily else opened
            )
            if self.daily:
                first, count = query_start, int(self.start <= query_start < self.end)
            else:
                # Both bounds are positions on the original session grid;
                # clipping never rebases the grid to a partial-window start.
                first_index = max(0, -(-(self.start - opened) // self.step))
                last_index = min(-(-(closed - opened) // self.step),
                                 -(-(self.end - opened) // self.step))
                first = opened + first_index * self.step
                count = max(0, last_index - first_index)
            if count:
                intervals = (tuple((_utc(item["startTime"]), _utc(item["endTime"]))
                                   for item in row["matchingIntervals"])
                             if "matchingIntervals" in row else None)
                self.sessions.append(_Session(day, opened, closed, query_start, first, bytearray(count), intervals))
        self.opens = [row.opened for row in self.sessions]
        self.by_date = {row.label: row for row in self.sessions}

    def calendar_sessions(self) -> list[dict[str, str]]:
        """Expected complete exchange sessions; this makes no data-quality claim."""
        return [{"date": row.label, "startTime": _text(row.query_start), "endTime": _text(row.closed),
                 "sessionOpen": _text(row.opened), "sessionClose": _text(row.closed),
                 **_matching_interval_fields(row)}
                for row in self.sessions if self.start <= row.query_start and row.closed <= self.end]

    def add_timestamps(self, batch: Iterable[datetime]) -> None:
        for value in batch:
            stamp = _utc(value)
            if not self.start <= stamp < self.end:
                continue
            if self.daily:
                row = self.by_date.get(stamp.astimezone(self.zone).date().isoformat())
                if row is None:
                    continue
            else:
                index = bisect_right(self.opens, stamp) - 1
                if index < 0:
                    continue
                row = self.sessions[index]
                if stamp >= row.closed:
                    continue
            delta = stamp - row.first
            position, remainder = divmod(delta, self.step)
            if remainder or not 0 <= position < len(row.observed):
                row.off_grid += 1
            elif row.observed[position]:
                row.duplicate += 1
            else:
                row.observed[position] = 1

    def finalize(self) -> dict[str, Any]:
        rows = []
        for row in self.sessions:
            # Only one session's datetime sets exist at a time. The retained
            # state scales with the calendar grid, never with incoming rows.
            expected = {row.first + index * self.step for index in range(len(row.observed))}
            observed = {row.first + index * self.step for index, seen in enumerate(row.observed) if seen}
            rows.append({
                "date": row.label, "startTime": _text(row.query_start), "endTime": _text(row.closed),
                "sessionOpen": _text(row.opened), "sessionClose": _text(row.closed),
                **_matching_interval_fields(row),
                **evaluate_bar_coverage(expected_bars=len(expected), observed_bars=len(observed),
                                        duplicate_bars=row.duplicate, off_grid_bars=row.off_grid),
                "missingBarRanges": missing_bar_ranges(expected, observed, step=self.step, session_close=row.closed),
            })
        return {
            **self.identity, **sum_bar_coverage(rows),
            "window": {"startTime": _text(self.start), "endTime": _text(self.end)}, "sessions": rows,
        }


def _matching_interval_fields(row: _Session) -> dict[str, Any]:
    return ({"matchingIntervals": [{"startTime": _text(opened), "endTime": _text(closed)}
                                   for opened, closed in row.matching_intervals]}
            if row.matching_intervals is not None else {})
