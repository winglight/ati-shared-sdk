"""Bounded, source-specific native MNQ context slots, independent of source rows.

The recurring CME equity rules were audited against the complete official
2019-2022 Globex XLS archives and 2023 holiday PDFs. This is deliberately not
``CMES`` or cash RTH. A known evidence gap raises; it never becomes a normal
session or gets filled from observed bars. Only requested label dates from
2019-05-06 through 2026-12-31 are supported. Queries within the v1 coverage retain their original receipts.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .cme_calendar import CME_EQUITY_EVIDENCE_END, CME_EQUITY_EVIDENCE_HASH, V1_CALENDAR_VERSION
from ati_shared_sdk.common.market_data.cme_calendar import _ARCHIVES, _ARCHIVE_ROOT, _CARTER_NOTICE, _DAY, _EVIDENCE, _GOOD_FRIDAY, _PAUSE_NOTICE, _PRODUCT_SCOPE, _QUARTER_HOUR_CLOSES, _RULE_BASIS, _UNVERIFIED_EXCEPTIONS, _ZONE, _local, _matching_intervals, _nth_weekday, _observed

MNQ_CONTEXT_CALENDAR_VERSION = "cme-mnq-native-context.2019-2025.v1"
_START = datetime(2019, 5, 6, tzinfo=UTC)
# The actual policy ends at New York midnight (04:00 UTC) on this Sunday.
# This does not add a native Sunday daytime matching opportunity.
_END = datetime(2025, 6, 1, 4, tzinfo=UTC)
_HOUR = timedelta(hours=1)
_DAILY_POLICY = (
    "Aggregate each raw contract on CME Chicago trade date (17:00 session start), "
    "select whole bar by expiry UTC-date interval"
)

# Hash the complete interpretation contract, including the gaps; changing an
# override or source changes the frozen identity even if source files do not.
MNQ_CONTEXT_EVIDENCE_HASH = hashlib.sha256(json.dumps({
    "version": MNQ_CONTEXT_CALENDAR_VERSION, "basis": _RULE_BASIS,
    "bounds": [_START.isoformat(), _END.isoformat()], "sources": _EVIDENCE,
    "pauseNotice": _PAUSE_NOTICE, "productScope": _PRODUCT_SCOPE, "carterNotice": _CARTER_NOTICE,
    "regular": "Chicago previous day 17:00 to day16:00, Monday-Friday",
    "noon": "MLK3MonJan;Presidents3MonFeb;MemorialLastMonMay;Labor1MonSep;Thanksgiving4ThuNov;July4nearestweekday;Juneteenthnearestweekdayfrom2022",
    "closed": "NewYearSundayToMondaySaturdayUnobserved;ChristmasNearestWeekday;GoodFriday2019,2020,2022,2025",
    "goodFridayEarly": {str(_GOOD_FRIDAY[year]): "08:15" for year in (2021, 2023)},
    "pause": "15:15-15:30 Chicago until2021-06-25 inclusive",
    "carter": "2025-01-09 08:30 Chicago",
    "dailyPolicy": _DAILY_POLICY,
    "quarterHourCloses": sorted(str(day) for day in _QUARTER_HOUR_CLOSES),
    "unverified": {str(day): frames for day, frames in _UNVERIFIED_EXCEPTIONS.items()},
    "mapping": "positive matching intersection; UTC hour; Chicago17 grouping UTC-date label.v1",
}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


MNQ_CONTEXT_V2 = "cme-mnq-native-context.2019-2026.v2"
MNQ_CONTEXT_V2_HASH = hashlib.sha256(json.dumps({
    "version": MNQ_CONTEXT_V2,
    "calendarEvidenceHash": CME_EQUITY_EVIDENCE_HASH,
    "dailyPolicy": _DAILY_POLICY,
    "mapping": "positive matching intersection; UTC hour; Chicago17 grouping UTC-date label.v1",
}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def recognized_mnq_context_source(
    instrument_id: str, timeframe: str, attributes: Mapping[str, Any],
) -> bool:
    """Recognize recorded import semantics; not publisher authentication.

    The caller must bind the physical-file metadata to immutable source and
    payload checksums. One recognized file cannot attest any other file.
    """
    if instrument_id != "future.MNQ" or timeframe not in {"1h", "1d"}:
        return False
    if not isinstance(attributes, Mapping):
        return False
    expected = {
        "provider": "databento", "dataset": "GLBX.MDP3",
        "sourceSchema": "ohlcv-1h" if timeframe == "1h" else "ohlcv-1m",
        "priceAdjustment": "none", "rolloverPolicy": "expiration_utc_date",
    }
    if timeframe == "1d":
        expected["dailyPolicy"] = _DAILY_POLICY
    return all(attributes.get(key) == value for key, value in expected.items())


def expected_mnq_context_slots(
    timeframe: str, start: datetime, end: datetime,
) -> dict[str, Any]:
    """Return exact scheduled native labels and conservative source boundaries.

    [start, end) selects *labels*, not interval intersections with the query.
    Slot generation uses only independently established matching intervals.
    ``availableAt`` is the nominal aggregation boundary, not the exchange
    early-close time. The reader must preserve later explicit source clocks.
    """
    if timeframe == "15m":
        return _minute_context_slots(start, end)
    if timeframe not in {"1h", "1d"}:
        raise ValueError("native MNQ context calendar supports only 1h and 1d")
    if any(not isinstance(value, datetime) or value.tzinfo is None for value in (start, end)):
        raise ValueError("native MNQ context calendar requires aware datetime bounds")
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if start >= end:
        raise ValueError("native MNQ context calendar end must follow start")
    if start < _START or end > CME_EQUITY_EVIDENCE_END:
        raise ValueError("native MNQ context calendar evidence bounds are 2019-05-06 to 2027-01-01")
    legacy = end <= _END
    for day, frames in _UNVERIFIED_EXCEPTIONS.items():
        if timeframe not in frames:
            continue
        label = datetime.combine(day, time(), tzinfo=UTC)
        affected = (start <= label < end if timeframe == "1d" else
                    start < _local(day, 16) and end > _local(day - _DAY, 17))
        if affected:
            legacy = False
    slots: dict[datetime, dict[str, datetime]] = {}
    day = start.date()
    # The following grouping date can contribute UTC-hour labels on end's
    # preceding evening. Labels, not local dates, do the final clipping.
    last_day = min((end - timedelta(microseconds=1)).date() + _DAY, CME_EQUITY_EVIDENCE_END.date() - _DAY)
    while day <= last_day:
        intervals = _matching_intervals(day)
        if timeframe == "1d" and intervals:
            stamp = datetime.combine(day, time(), tzinfo=UTC)
            if start <= stamp < end:
                boundary = _local(day, 17)
                slots[stamp] = {"timestamp": stamp, "aggregationBoundary": boundary, "availableAt": boundary}
        elif timeframe == "1h":
            for opened, closed in intervals:
                stamp = opened.replace(minute=0, second=0, microsecond=0)
                while stamp < closed:
                    if start <= stamp < end and max(stamp, opened) < min(stamp + _HOUR, closed):
                        boundary = stamp + _HOUR
                        slots[stamp] = {"timestamp": stamp, "aggregationBoundary": boundary, "availableAt": boundary}
                    stamp += _HOUR
        day += _DAY
    return {
        "calendarVersion": MNQ_CONTEXT_CALENDAR_VERSION if legacy else MNQ_CONTEXT_V2,
        "evidenceHash": MNQ_CONTEXT_EVIDENCE_HASH if legacy else MNQ_CONTEXT_V2_HASH,
        "slots": [slots[stamp] for stamp in sorted(slots)],
    }


def _minute_context_slots(start: datetime, end: datetime) -> dict[str, Any]:
    """Full UTC-quarter-hour slots within independently audited ETH intervals.

    Uses the public exact-minute calendar's narrower evidence bounds, not the
    hourly context interpretation. Query bounds select labels without rebasing
    the aggregation clock. Every source interval must be a complete 15 minutes.
    """
    from .cme_calendar import cme_equity_matching_sessions
    from .read_semantics import MNQ_MINUTE_CONTEXT_SOURCE_SEMANTICS
    raw = cme_equity_matching_sessions("future.MNQ", start, end)
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    step = timedelta(minutes=15)
    slots = []
    for session in raw["sessions"]:
        for interval in session["matchingIntervals"]:
            opened, closed = interval["startTime"], interval["endTime"]
            stamp = opened.replace(minute=(opened.minute // 15) * 15, second=0, microsecond=0)
            if stamp < opened:
                stamp += step
            while stamp + step <= closed:
                if start <= stamp < end:
                    boundary = stamp + step
                    slots.append({"timestamp": stamp, "aggregationBoundary": boundary, "availableAt": boundary})
                stamp += step
    slots.sort(key=lambda row: row["timestamp"])
    version = ("cme-mnq-15m-eth-context.2019-2023.v1" if raw["calendarVersion"] == V1_CALENDAR_VERSION
               else "cme-mnq-15m-eth-context.2019-2026.v2")
    identity = {"version": version, "sourceSemantics": MNQ_MINUTE_CONTEXT_SOURCE_SEMANTICS,
                "calendarVersion": raw["calendarVersion"], "calendarEvidenceHash": raw["evidenceHash"],
                "mapping": "complete UTC quarter-hour within one matching interval; label selected half-open.v1"}
    return {"calendarVersion": version,
            "evidenceHash": hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "slots": slots}
