"""Expiry boundary for the supported SPY/QQQ option research combinations."""
from datetime import datetime, time
from typing import Mapping, Any
from zoneinfo import ZoneInfo


def selection_expiry_at(selection: Mapping[str, Any]) -> datetime:
    day = min(leg["contract"]["expiry"] for leg in selection["legs"])
    return datetime.combine(
        datetime.fromisoformat(day).date(), time(16, 15), ZoneInfo("America/New_York")
    )
