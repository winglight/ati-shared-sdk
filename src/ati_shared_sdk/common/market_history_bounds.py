"""Shared complete-bar boundaries for intraday broker history requests."""

from datetime import UTC, datetime, timedelta


def intraday_history_request_bounds(
    start: datetime,
    end: datetime,
    interval: timedelta,
    *,
    overall_end: datetime | None = None,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Overlap the first bar and cap the request at its actual as-of time.

    A supplied overall_end denotes inclusive bar-open chunks: their internal
    tail needs one extra interval to close. Without it, end is exclusive.
    Calendar bars require their exchange-session rules and are not handled here.
    """
    if not timedelta(0) < interval < timedelta(days=1):
        raise ValueError("An intraday interval must be positive and shorter than a day")
    stop = min(end + interval, overall_end) if overall_end is not None else end
    return start - interval, min(stop, now or datetime.now(UTC))


def historical_bar_is_complete(
    timestamp: datetime,
    interval: timedelta,
    *,
    request_start: datetime,
    request_end: datetime,
) -> bool:
    """Reject bars truncated at either side of the actual provider request."""
    return request_start <= timestamp and timestamp + interval <= request_end
