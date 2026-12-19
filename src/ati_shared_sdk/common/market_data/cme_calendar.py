"""Audited CME US equity-index matching intervals, independent of source bars.

This calendar is deliberately bounded. It does not substitute generic CMES
hours or observed rows for missing holiday evidence. The native MNQ importer
uses the same rules with its separate, preserved source-label contract.
"""
from __future__ import annotations

import calendar
import hashlib
import json
from copy import deepcopy
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .cme_equity_schedule import CHICAGO_CLOSES, SCHEDULE_SOURCES

_ZONE = ZoneInfo("America/Chicago")
_DAY = timedelta(days=1)

# A pinned mature rule base is evidence of recurring rules, not a claim its
# exceptions are exact. The original library is not a runtime dependency.
_RULE_BASIS = (
    "https://raw.githubusercontent.com/rsheftel/pandas_market_calendars/"
    "v5.4.0/pandas_market_calendars/calendars/cme.py"
)
_ARCHIVES = {
    2019: "1e861e355238903b013c1288f4eb9e8026e6ddd5fc1001dfd2acdbfcc1832e05",
    2020: "5263a4a5e9076bc0e69c7cd0e3fd9f82dc4d80b66f1b56f14070f08c1d762b59",
    2021: "0ee0860a3a0e035eb9d079419aca3cafcc4256d296fa916647987c396dda8c59",
    2022: "5247df01234d2f8191f0b98891e836a4e56e91bd20ba7ba1eb824a77011529a7",
}
# Complete Equity Products rows of each archive independently establish the
# ordinary 17:00 open, 16:00 close and recurring holiday halt/closure rules.
# They also prove 2021-12-31 is a regular session, not a New-Year observed
# Friday, and Juneteenth starts in 2022.
_ARCHIVE_ROOT = "https://www.cmegroup.com/tools-information/holiday-calendar/files/"
_EVIDENCE = [
    {"url": f"{_ARCHIVE_ROOT}{year}-holiday-calendars.zip", "sha256": digest}
    for year, digest in _ARCHIVES.items()
] + [
    # Clearly attributed CME GCC notice, dated 2025-04-10, reproduced by
    # Dorman. The digest covers retained tool-extracted text, NOT raw HTML.
    # Original-byte equality is unverified; direct download returned HTTP403.
    {"url": "https://www.dormantrading.com/cme-globex-good-friday-holiday-trading-schedules-and-settlement-times/",
     "sourceFormat": "tool-extracted CME-authored notice",
     "noticeDate": "2025-04-10", "retrievedAt": "2026-10-07T15:44:27Z",
     "extractedTextSha256": "bad1f763a8466c4539df869379a87476efce3cc9ba5d3716657a8024ab0d717b",
     "originalByteEquality": "unverified"},
    {"url": "https://www.cmegroup.com/files/presidents-day.pdf",
     "sha256": "63c9f17b5dd285a522cccb6d75ac014f299d6a25defab6fd182e6ec7300d4a80"},
    {"url": "https://www.cmegroup.com/trading-hours/files/memorial-day-2023.pdf",
     "sha256": "7657bc8089ca669cfd244c2e3e697b47a7e650f5d957efe5b32da001622acb35"},
    {"url": "https://www.cmegroup.com/trading-hours/files/juneteenth-2023.pdf",
     "sha256": "831f7f63e197ce58436780830aa515cb08dcf92bdf82a540265c2d21a4bffa43"},
    {"url": "https://www.cmegroup.com/trading-hours/files/labor-day-2023.pdf",
     "sha256": "acf1d8fe5dc1109e09af59ce24d694a9c96b960d089e9424a5785f56a7d7d5fc"},
    {"url": "https://www.cmegroup.com/files/good-friday.pdf",
     "sha256": "7c598e4e4853335eec65283677349985aaac9fff8d95cb248510bc6fac981189"},
    {"url": "https://www.cmegroup.com/trading-hours/files/4th-of-july-2023.pdf",
     "sha256": "ccbc1f1fc39ba2219fd748372faa985798fee7eaffabf69f08956f5465a769e3"},
    {"url": "https://www.cmegroup.com/trading-hours/files/thanksgiving-day-2023.pdf",
     "sha256": "99e187b3f3899e1062d662e148d5978e0cd075b961e6fc79550d4393812307e8"},
    {"url": "https://www.cmegroup.com/trading-hours/files/christmas-day-2023.pdf",
     "sha256": "edcde0fcf61d3414cee2a332453db861e0e2d7edf81d89a5f379c44b2e72d5cf"},
    {"url": "https://www.cmegroup.com/trading-hours/files/new-years-day-2024.pdf",
     "sha256": "34e60f8c97623df30e00f0ad8e4eeda20b99001b6c35d64f735828fecec5b9b8"},
]
_PAUSE_NOTICE = "https://www.cmegroup.com/notices/electronic-trading/2021/06/20210621.html"
_PRODUCT_SCOPE = (
    "https://www.cmegroup.com/content/dam/cmegroup/notices/electronic-trading/"
    "2021/06/cme-equity-index-futures-options.pdf"
)  # Page 2 explicitly lists MICRO E-MINI NASDAQ 100 FUTURE, asset MNQ.
_CARTER_NOTICE = (
    "https://www.cmegroup.com/media-room/press-releases/2025/12/30/"
    "cme_group_announcestradinghoursforusnationaldayofmourningtohonor.html"
)

# Different holiday effects must not be generalized between years. These
# explicit exceptions are read from the corresponding primary sources above.
_GOOD_FRIDAY = {
    2019: date(2019, 4, 19), 2020: date(2020, 4, 10),
    2021: date(2021, 4, 2), 2022: date(2022, 4, 15),
    2023: date(2023, 4, 7), 2024: date(2024, 3, 29),
    2025: date(2025, 4, 18),
}
_QUARTER_HOUR_CLOSES = frozenset({
    date(2019, 7, 3), date(2019, 11, 29), date(2019, 12, 24),
    date(2020, 11, 27), date(2020, 12, 24), date(2021, 11, 26),
    date(2022, 11, 25), date(2023, 7, 3), date(2023, 11, 24),
})
_UNVERIFIED_EXCEPTIONS = {
    date(2024, 3, 29): ("1h", "1d"),
    date(2024, 7, 3): ("1h",),
    date(2024, 11, 29): ("1h",),
    date(2024, 12, 24): ("1h",),
}
def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (nth - 1))


def _observed(day: date, *, saturday_friday: bool = True) -> date:
    if day.weekday() == 6:
        return day + _DAY
    if day.weekday() == 5 and saturday_friday:
        return day - _DAY
    return day


def _local(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=_ZONE).astimezone(UTC)


def _matching_intervals(day: date) -> list[tuple[datetime, datetime]]:
    """Scheduled matching intervals for an importer grouping date.

    CME may call Sunday-through-Tuesday one holiday *trade date*. The native
    daily importer instead groups at each Chicago 17:00 boundary; the holiday
    Monday consequently still has its own label if matching occurs.
    """
    if day.weekday() >= 5:
        return []
    year = day.year
    if year >= 2024:
        if year > 2026:
            raise ValueError("CME session outside verified schedule")
        close = CHICAGO_CLOSES.get(day, time(16))
        return [] if close is None else [(_local(day - _DAY, 17), _local(day, close.hour, close.minute))]
    if day in {
        _observed(date(year, 1, 1), saturday_friday=False),
        _observed(date(year, 12, 25)),
    }:
        return []
    close = time(16)
    if day == _GOOD_FRIDAY[year]:
        if year not in {2021, 2023}:
            return []
        close = time(8, 15)
    last_may = date(year, 5, calendar.monthrange(year, 5)[1])
    noon = {
        _nth_weekday(year, 1, 0, 3), _nth_weekday(year, 2, 0, 3),
        last_may - timedelta(days=last_may.weekday()),
        _nth_weekday(year, 9, 0, 1), _nth_weekday(year, 11, 3, 4),
        _observed(date(year, 7, 4)),
    }
    if year >= 2022:
        noon.add(_observed(date(year, 6, 19)))
    if day in noon:
        close = time(12)
    if day in _QUARTER_HOUR_CLOSES:
        close = time(12, 15)
    opened = _local(day - _DAY, 17)
    closed = _local(day, close.hour, close.minute)
    # Elimination effective trade date 2021-06-28. Keeping both intervals
    # demonstrates that the historical pause removes no UTC hour/day slot.
    if day < date(2021, 6, 28) and close > time(15, 30):
        return [(opened, _local(day, 15, 15)), (_local(day, 15, 30), closed)]
    return [(opened, closed)]


V1_CALENDAR_VERSION = "cme-equity-matching.2019-2023.v1"
CME_EQUITY_EVIDENCE_START = datetime(2019, 5, 6, tzinfo=UTC)
V1_EVIDENCE_END = datetime(2024, 1, 1, tzinfo=UTC)
CME_EQUITY_INSTRUMENTS = frozenset({"future.MES", "future.MNQ", "future.ES", "future.NQ"})
# The original v1 receipt uses only the audited official 2019-2023 evidence.
# The retained 2025 notice above belongs to the old native MNQ contract only.
V1_EVIDENCE_SOURCES = tuple(
    dict(source) for source in _EVIDENCE
    if source["url"].startswith("https://www.cmegroup.com/")
) + (
    {"url": _PAUSE_NOTICE, "effectiveTradeDate": "2021-06-28"},
    {"url": _PRODUCT_SCOPE, "products": ["ES", "MES", "MNQ", "NQ"]},
)
V1_EVIDENCE_HASH = hashlib.sha256(json.dumps({
    "version": V1_CALENDAR_VERSION,
    "bounds": [CME_EQUITY_EVIDENCE_START.isoformat(), V1_EVIDENCE_END.isoformat()],
    "sources": V1_EVIDENCE_SOURCES,
    "instruments": sorted(CME_EQUITY_INSTRUMENTS),
    "timezone": "America/Chicago",
    "grouping": "Chicago 17:00 boundary; next civil-date label; not exchange holiday trade date",
    "regular": "Chicago previous day 17:00 to day16:00, Monday-Friday",
    "noon": "MLK3MonJan;Presidents3MonFeb;MemorialLastMonMay;Labor1MonSep;Thanksgiving4ThuNov;July4nearestweekday;Juneteenthnearestweekdayfrom2022",
    "closed": "NewYearSundayToMondaySaturdayUnobserved;ChristmasNearestWeekday;GoodFriday2019,2020,2022",
    "goodFridayEarly": {str(_GOOD_FRIDAY[year]): "08:15" for year in (2021, 2023)},
    "pause": "15:15-15:30 Chicago until2021-06-25 inclusive",
    "quarterHourCloses": sorted(str(day) for day in _QUARTER_HOUR_CLOSES),
    "selection": "positive matching intersection with requested half-open UTC window; full boundaries",
}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# Keep v1 query receipts byte-identical for historical reproducibility.
CME_EQUITY_CALENDAR_VERSION = "cme-equity-matching.2019-2026.v2"
CME_EQUITY_EVIDENCE_END = datetime(2027, 1, 1, tzinfo=UTC)
CME_EQUITY_EVIDENCE_SOURCES = V1_EVIDENCE_SOURCES + SCHEDULE_SOURCES
CME_EQUITY_EVIDENCE_HASH = hashlib.sha256(json.dumps({
    "version": CME_EQUITY_CALENDAR_VERSION, "inherits": V1_EVIDENCE_HASH,
    "endExclusive": CME_EQUITY_EVIDENCE_END.isoformat(),
    "calendar": "Scheduled matching, previous Chicago 17:00 to weekday 16:00 except dated closes",
    "sources": SCHEDULE_SOURCES,
}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def cme_equity_calendar_query_end(start: datetime, end: datetime) -> datetime:
    """Trim only the evidenced non-matching tail of a calendar-only query.

    The already-pinned New Year's Day 2024 CME PDF, EQUITIES row, has the
    first matching open at January 1 17:00 Chicago (23:00 UTC). Its 16:00
    preopen permits no matching. A half-open query ending at that open asks
    for no 2024 session, including a December month ending at midnight NY.

    Preserve that v1 receipt for old calendar-only requests. At the v2 end,
    the published holiday schedule confirms the next open on January 3,
    2027. Never trim a source data request or a positive matching interval.
    """
    if any(not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None
           for value in (start, end)):
        raise ValueError("exact CME equity calendar requires aware datetime bounds")
    if start >= end:
        raise ValueError("exact CME equity calendar end must follow start")
    if (CME_EQUITY_EVIDENCE_START <= start < V1_EVIDENCE_END < end
            <= _local(date(2024, 1, 1), 17)):
        return V1_EVIDENCE_END
    # The 2027 New Year holiday has no matching through the Sunday open.
    if (CME_EQUITY_EVIDENCE_START <= start < CME_EQUITY_EVIDENCE_END < end
            <= _local(date(2027, 1, 3), 17)):
        return CME_EQUITY_EVIDENCE_END
    return end


def cme_equity_matching_sessions(
    instrument_id: str, start: datetime, end: datetime, *,
    include_envelope_overlap: bool = False,
) -> dict[str, Any]:
    """Return exact bounded matching intervals intersecting ``[start, end)``.

    Coverage readers may retain a paused envelope to diagnose invalid labels;
    this does not add matching time or alter the default matching-only query.

    All timestamps are aware UTC datetimes. The per-day label follows each
    Chicago 17:00 grouping boundary: on holidays CME can use one trade date
    for two such labels. Full session boundaries remain intact; consumers
    clip expected bar labels to their requested window without rebasing grids.
    The schedule knows historical pauses. A consumer unable to represent
    multiple intervals must reject such sessions, never count pause minutes
    as missing bars or silently widen them into a continuous session.
    """
    if instrument_id not in CME_EQUITY_INSTRUMENTS:
        raise ValueError("exact CME equity calendar is unsupported for this instrument")
    if any(not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None
           for value in (start, end)):
        raise ValueError("exact CME equity calendar requires aware datetime bounds")
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if start >= end:
        raise ValueError("exact CME equity calendar end must follow start")
    if start < CME_EQUITY_EVIDENCE_START or end > CME_EQUITY_EVIDENCE_END:
        raise ValueError("exact CME equity calendar evidence bounds are 2019-05-06T00:00:00Z to 2027-01-01T00:00:00Z")
    sessions = []
    day = max(start.date() - _DAY, CME_EQUITY_EVIDENCE_START.date())
    last_day = min((end - timedelta(microseconds=1)).date() + _DAY,
                   CME_EQUITY_EVIDENCE_END.date() - _DAY)
    while day <= last_day:
        intervals = _matching_intervals(day)
        if intervals and (
            (include_envelope_overlap and intervals[0][0] < end and intervals[-1][1] > start)
            or any(opened < end and closed > start for opened, closed in intervals)
        ):
            opened, closed = intervals[0][0], intervals[-1][1]
            sessions.append({
                "date": day.isoformat(), "startTime": opened, "endTime": closed,
                "sessionOpen": opened, "sessionClose": closed,
                "matchingIntervals": [{"startTime": left, "endTime": right}
                                      for left, right in intervals],
            })
        day += _DAY
    legacy = end <= V1_EVIDENCE_END
    return {
        "calendarVersion": V1_CALENDAR_VERSION if legacy else CME_EQUITY_CALENDAR_VERSION,
        "evidenceHash": V1_EVIDENCE_HASH if legacy else CME_EQUITY_EVIDENCE_HASH,
        "evidenceBounds": {"startTime": CME_EQUITY_EVIDENCE_START, "endTime": V1_EVIDENCE_END if legacy else CME_EQUITY_EVIDENCE_END},
        "evidenceSources": deepcopy(list(V1_EVIDENCE_SOURCES if legacy else CME_EQUITY_EVIDENCE_SOURCES)),
        "sessions": sessions,
    }

