"""Causal execution boundary for a dedicated previous cash-session POC source."""

from datetime import timedelta

from ati_shared_sdk.common.history_requirements import HistoryCoveragePlanner
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.cash_session import (
    MINUTE,
    cash_session_windows,
)

from .bar_completion import closed_bar_status
from .history_execution import first_ready_history_index
from .read_semantics import BAR_READ_SEMANTICS_VERSION
from .research_coverage import timeframe_step


async def prior_session_poc_boundary(
    reader, locator, *, primary, minute, starts, ends, start, end, primary_requirement,
):
    """Find a real decision bar after the immediately preceding session is observable."""
    tiny = timedelta(microseconds=1)
    source_start = starts[minute]
    minute_end = min(end, ends[minute])
    primary_end = min(end, ends[primary])
    if source_start > minute_end:
        return None

    async def closed_minutes(lower, upper, *, first=None):
        rows = await reader.read_bars(
            locator, symbol=minute[0], timeframe=minute[1], start=lower, end=upper,
            first_at_or_after=first, required_read_semantics_version=BAR_READ_SEMANTICS_VERSION,
            confirm_historical_closure=True,
        )
        stamps = []
        for row in rows:
            if closed_bar_status(row) is not True or row.get("confirmed", True) is not True:
                continue
            stamp = HistoryCoveragePlanner._timestamp(row)
            closed = stamp + MINUTE
            if any(HistoryCoveragePlanner._timestamp({"timestamp": row[field]}) != closed
                   for field in ("end", "availableAt", "available_at") if row.get(field) is not None):
                continue
            stamps.append(stamp)
        return stamps

    async def complete_session(window):
        opened, closed = window
        if opened < source_start or closed > minute_end:
            return False
        expected = (closed - opened) // MINUTE
        stamps = await closed_minutes(opened, closed - tiny)
        return len(stamps) == expected and all(
            stamp == opened + index * MINUTE for index, stamp in enumerate(stamps)
        )

    async def ready_primary(lower, upper, *, first_only=False):
        if lower > upper:
            return None
        rows = await reader.read_bars(
            locator, symbol=primary[0], timeframe=primary[1], start=starts[primary],
            end=upper, first_at_or_after=lower if first_only else None,
        )
        index = first_ready_history_index(rows, primary_requirement, lower)
        return HistoryCoveragePlanner._timestamp(rows[index]) if index is not None else None

    previous = None
    for opened, closed in cash_session_windows(source_start, minute_end):
        if closed <= start:
            previous = (opened, closed)
            continue
        if previous is not None and await complete_session(previous):
            if previous[1] <= start:
                candidate = await ready_primary(start, min(primary_end, closed - tiny), first_only=True)
            else:
                source_end = min(minute_end, closed) - MINUTE
                stamps = await closed_minutes(opened, source_end, first=opened) if opened <= source_end else []
                candidate = None
                if stamps:
                    decision_step = timeframe_step(primary[1])
                    lower = max(start, opened, stamps[0] + MINUTE - decision_step)
                    upper = min(primary_end, closed - decision_step)
                    candidate = await ready_primary(lower, upper)
            if candidate is not None:
                return candidate, previous[1]
        previous = (opened, closed)
    return None
