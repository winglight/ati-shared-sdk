"""UTC instant ingress and explicit calendar-day projection.

Legacy database/bar timestamps without offsets are UTC by contract. This helper
must not be used to interpret user-entered wall-clock times in a named timezone.
"""

from datetime import date, datetime, timezone
import re
from typing import Any
from zoneinfo import ZoneInfo


def normalize_utc_datetime(value: datetime) -> datetime:
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


def calendar_date_key(value: Any, timezone_name: str) -> str | None:
    """Project an instant to a named day; preserve existing date-only labels."""
    zone = ZoneInfo(timezone_name)
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        value = value.strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            try:
                return date.fromisoformat(value).isoformat()
            except ValueError:
                return None
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return normalize_utc_datetime(value).astimezone(zone).date().isoformat()
