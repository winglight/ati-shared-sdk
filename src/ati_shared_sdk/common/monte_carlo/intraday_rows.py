"""Attempt-owned complete derived rows; public Monte Carlo inputs stay intact."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pydantic_core import TzInfo

from ..historical_runtime.event_rows import ReplayEventRows


def fixed_clock(value):
    # Unknown datetime/tz subclasses may have custom comparison or pickle
    # behavior. Preserve the original in-memory path for those inputs.
    return value is None or (type(value) is datetime and
        (value.tzinfo is None or type(value.tzinfo) in (timezone, TzInfo)))


def storage_clock(value):
    # Pydantic's fixed offset compares like datetime.timezone. Convert only
    # this known fixed type so the shared external sorter can use its clock.
    if type(value.tzinfo) is TzInfo:
        return value.replace(tzinfo=timezone(value.utcoffset()))
    return value


@contextmanager
def intraday_trade_rows(count):
    # Keep small reports on the existing path. Large reports retain every row
    # on disk; the existing store checks integrity and cleans up on any exit.
    if count <= 256:
        yield []
    else:
        with closing(ReplayEventRows()) as rows:
            yield rows
