"""Forward planning only. Never return replay sessions or attest source coverage."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

SOURCE = "https://www.cmegroup.com/trading-hours"
HOURS = "https://support.ninjatrader.com/s/article/2026-Holiday-Trading-Hours?language=en_US"
_ZONE = ZoneInfo("America/Chicago")
_DAY = timedelta(days=1)
# Published CME Globex windows, inclusive civil dates. An affected date
# is not by itself a closure or a shortened trading day.
WINDOWS = {
    2027: (
        ("2026-12-31", "2027-01-03", "New Year"),
        ("2027-01-17", "2027-01-19", "Martin Luther King Jr. Day"),
        ("2027-02-14", "2027-02-16", "Presidents Day"),
        ("2027-03-26", "2027-03-28", "Good Friday"),
        ("2027-05-30", "2027-06-01", "Memorial Day"),
        ("2027-06-17", "2027-06-18", "Juneteenth"),
        ("2027-07-04", "2027-07-06", "Independence Day"),
        ("2027-09-05", "2027-09-07", "Labor Day"),
        ("2027-11-24", "2027-11-26", "Thanksgiving"),
        ("2027-12-24", "2027-12-26", "Christmas"),
        ("2027-12-31", "2027-12-31", "New Year's Eve"),
    ),
}


def equity_index_outlook(year: int) -> list[dict]:
    """One planning row per Chicago grouping date. Blanks are intentional."""
    if year not in WINDOWS:
        raise ValueError("CME annual outlook not yet published in this SDK")
    return project_windows(year, WINDOWS[year])


def project_windows(year: int, windows: tuple[tuple[str, str, str], ...]) -> list[dict]:
    """Project a reviewed annual window list, without granting replay eligibility."""
    affected = {}
    for first, last, name in windows:
        day = date.fromisoformat(first)
        end = date.fromisoformat(last)
        if not name or end < day or not day.year <= year <= end.year or (end - day).days > 10:
            raise ValueError("invalid CME annual holiday window")
        while day <= end:
            if day in affected:
                raise ValueError("overlapping CME holiday windows")
            affected[day] = (name, date.fromisoformat(first) - 14 * _DAY)
            day += _DAY
    day, rows = date(year, 1, 1), []
    while day.year == year:
        name, check = affected.get(day, ("", None))
        opened = closed = ""
        # CME grouping dates label the session END day. Sunday opens belong
        # to Monday. Flag a Monday whose prior evening is in a holiday window.
        if not name and day.weekday() == 0 and day - _DAY in affected:
            name, check = affected[day - _DAY]
        state = "WEEKEND" if day.weekday() >= 5 else "REGULAR_PROJECTED"
        if day == date(2027, 1, 1):
            state = "CLOSED_PUBLISHED"
        elif day == date(2027, 12, 31):
            state = "OPEN_HOURS_PENDING"
        elif name and day.weekday() < 5:
            state = "HOURS_PENDING"
        if state == "REGULAR_PROJECTED":
            opened = datetime.combine(day - _DAY, time(17), _ZONE).isoformat()
            closed = datetime.combine(day, time(16), _ZONE).isoformat()
        elif day == date(2027, 1, 4):
            opened = datetime.combine(day - _DAY, time(17), _ZONE).isoformat()
            state = "OPEN_PUBLISHED_CLOSE_PENDING"
        rows.append(dict(groupingDate=day.isoformat(), scheduleState=state, holiday=name,
                         planningOpenChicago=opened, planningCloseChicago=closed,
                         reviewFrom=check.isoformat() if check else "", replayEligible=False,
                         source=SOURCE, hoursSource=HOURS if date(2027, 1, 1) <= day <= date(2027, 1, 4) else ""))
        day += _DAY
    return rows
