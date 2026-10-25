"""Passive observed-input-date accounting, independent of execution calendars.

No synthetic dates, exchange eligibility or liquidation decisions are created.
The ordinary native report's declared market timezone is New York, not the
machine timezone or an account risk-session timezone.
"""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import math

DATA_DAY_EQUITY_VERSION = "native-data-day-equity.v1"
OBSERVATION_BASIS = "OBSERVED_PRIMARY_BAR_LOCAL_DATES"
DEFAULT_TIMEZONE = "America/New_York"


def _instant(value):
    value = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if value.tzinfo is None or value.utcoffset() is None:
        # Historical request/bar adapters define legacy naive clocks as UTC.
        # Accounting must not introduce a new execution-eligibility restriction.
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class ObservedDataDayEquity:
    """Streaming actual replay observations; warmup is explicitly out of scope."""
    def __init__(self, *, start, end, initial_cash, timezone_name=DEFAULT_TIMEZONE):
        self.start, self.end = _instant(start), _instant(end)
        self.zone = ZoneInfo(timezone_name)
        self.initial_cash = float(initial_cash)
        if self.end < self.start or not math.isfinite(self.initial_cash):
            raise ValueError("invalid data-day observation window or initial cash")
        self.observations = {}
        self.last_stamp = None
        self.trade_count = 0

    @classmethod
    def for_request(cls, request):
        from ati_shared_sdk.common.market_data.history_execution import execution_start
        return cls(start=execution_start(request), end=request.end_time,
                   initial_cash=request.execution.initial_cash)

    def observe_bar(self, bar, *, equity, trades=(), **_):
        stamp = _instant(bar.get("timestamp") or bar.get("time"))
        if not self.start <= stamp <= self.end:
            return
        if self.last_stamp is not None and stamp <= self.last_stamp:
            raise ValueError("data-day observations must have unique increasing timestamps")
        equity = float(equity)
        if not math.isfinite(equity):
            raise ValueError("data-day equity must be finite")
        day = stamp.astimezone(self.zone).date().isoformat()
        row = self.observations.setdefault(day, {"date": day, "observedBarCount": 0})
        row.update(equity=equity)
        row["observedBarCount"] += 1
        self.last_stamp = stamp
        self.trade_count += len(trades)

    def settle_terminal(self, bar, *, cash, trades=()):
        stamp = _instant(bar.get("timestamp") or bar.get("time"))
        if stamp != self.last_stamp:
            raise ValueError("terminal settlement requires an observed input bar")
        cash = float(cash)
        if not math.isfinite(cash):
            raise ValueError("data-day terminal cash must be finite")
        self.observations[stamp.astimezone(self.zone).date().isoformat()]["equity"] = cash
        self.trade_count += len(trades)

    def finalize(self, **_):
        previous = self.initial_cash
        rows = []
        for day in sorted(self.observations):
            row = dict(self.observations[day])
            row["pnl"] = row["equity"] - previous
            previous = row["equity"]
            rows.append(row)
        return rows, {"schemaVersion": DATA_DAY_EQUITY_VERSION,
            "status": "OBSERVED" if rows else "EMPTY",
            "observationBasis": OBSERVATION_BASIS, "timezone": self.zone.key,
            "sessionCount": len(rows),
            "observedBarCount": sum(row["observedBarCount"] for row in rows),
            "accountingBasis": "OBSERVED_LAST_BAR_MTM_WITH_TERMINAL_SETTLEMENT"}
