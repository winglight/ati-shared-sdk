"""Explicit research windows, separate from instrument venue classification."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from ati_shared_sdk.common.workflow_timeframes import workflow_timeframe_seconds

from .equity_calendar import (
    EQUITY_ETH_CALENDAR_VERSION, EQUITY_ETH_PROFILES, NEW_YORK, cash_sessions,
    equity_matching_intervals,
)

class SessionCalendarUnavailable(ValueError):
    """An exact exchange schedule cannot be resolved for this scope."""


@dataclass(frozen=True)
class ExactSessionProfile:
    name: str
    schedule: str
    timezone: str
    daily_labels: bool

    @property
    def bounded_schedule(self) -> bool:
        return self.schedule in {"CME_EQUITY_GLOBEX", "CRYPTO_24X7"} or self.name in EQUITY_ETH_PROFILES.values()


# RTH in Studio research is the US cash-equity window, not CME Globex or
# product-specific pit hours. Keep this whitelist narrow: metals/energy have
# different sessions and must not inherit an equity-index research profile.
_CME_CASH_RTH_INSTRUMENTS = frozenset({"future.MNQ", "future.NQ", "future.MES", "future.ES"})


def exact_session_profile(
    calendar_code: str, session: str, instrument_id: str, timeframe: str,
) -> ExactSessionProfile:
    if (session == calendar_code == "CRYPTO_24X7"
            and instrument_id.split(".", 1)[0] in {"crypto_spot", "crypto_future"}
            and timeframe.endswith(("m", "h", "d"))):
        seconds = workflow_timeframe_seconds(timeframe)
        if seconds and 86_400 % seconds == 0:
            return ExactSessionProfile("CRYPTO_24X7", "CRYPTO_24X7", "UTC", True)
    if session == "RTH" and calendar_code in EQUITY_ETH_PROFILES:
        return ExactSessionProfile("US_EQUITIES_RTH", "XNYS", "America/New_York", True)
    if (session == "ETH" and calendar_code in EQUITY_ETH_PROFILES
            and instrument_id.split(".", 1)[0] in {"stock", "equity", "etf"}
            and timeframe in {"1m", "5m", "15m", "30m", "1h"}
            and (calendar_code != "US_EQUITIES_NASDAQ" or timeframe in {"1m", "5m"})):
        return ExactSessionProfile(EQUITY_ETH_PROFILES[calendar_code], "XNYS", NEW_YORK.key, False)
    if (
        session == "ETH"
        and calendar_code == "CME_FUTURES"
        and instrument_id in _CME_CASH_RTH_INSTRUMENTS
        and timeframe.endswith("m")
        and timeframe[:-1].isdigit()
        and int(timeframe[:-1]) > 0
        and 15 % int(timeframe[:-1]) == 0
    ):
        # Exact minute bars must align with both historical quarter-hour
        # boundaries and short holiday sessions. Daily/hourly source-label
        # semantics remain a separate, explicitly bounded native contract.
        return ExactSessionProfile("CME_EQUITY_GLOBEX_ETH", "CME_EQUITY_GLOBEX",
                                   "America/New_York", False)
    if (
        session == "RTH"
        and calendar_code == "CME_FUTURES"
        and instrument_id in _CME_CASH_RTH_INSTRUMENTS
        and timeframe.endswith("m")
        and timeframe[:-1].isdigit()
        and int(timeframe[:-1]) > 0
        and 30 % int(timeframe[:-1]) == 0
    ):
        # Require bars that divide both normal and half-day cash windows.
        # A partial-hour futures OHLC bar may contain post-cash Globex prices;
        # timestamps alone cannot prove it is clipped to cash RTH. Futures
        # daily bars likewise represent Globex trade dates, not cash sessions.
        return ExactSessionProfile("CME_US_CASH_RTH", "XNYS", "America/New_York", False)
    raise SessionCalendarUnavailable(
        f"no exact session profile for calendar={calendar_code}, session={session}, "
        f"instrument={instrument_id}, timeframe={timeframe}"
    )


def session_profile_metadata_matches(
    declared_name: str, profile: ExactSessionProfile, *,
    calendar_code: str, asset_class: str, instrument_id: str, symbol: str,
) -> bool:
    """Recognize the historical metadata spelling, never a new session adapter.

    Frozen SPY definitions used US_EQUITY_RTH before the source registry used
    US_EQUITIES_RTH. Only the identical registered cash-equity profile permits
    that spelling. Keep the frozen definition and its hash unchanged.
    """
    if declared_name == profile.name:
        return True
    return (
        declared_name == "US_EQUITY_RTH"
        and profile == ExactSessionProfile(
            "US_EQUITIES_RTH", "XNYS", "America/New_York", True
        )
        and calendar_code == "US_EQUITIES"
        and asset_class in {"equity", "stock", "etf"}
        and bool(symbol)
        and instrument_id == f"{asset_class}.{symbol}"
    )


def exact_session_schedule(
    profile: ExactSessionProfile, instrument_id: str, start: datetime, end: datetime,
) -> dict[str, Any]:
    """Resolve one authoritative schedule for the actual requested window.

    Typed UTC boundaries are shared by Redis coverage and Parquet scanning.
    ETH uses the audited product calendar; its displayed timezone stays New
    York while the source rules retain their Chicago timezone and DST rules.
    """
    if any(not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None
           for value in (start, end)) or start >= end:
        raise ValueError("exact session schedule requires a valid aware datetime window")
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if profile.schedule == "CRYPTO_24X7":
        midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)
        sessions = []
        while midnight < end:
            closing = midnight + timedelta(days=1)
            sessions.append({"date": midnight.date().isoformat(), "startTime": midnight,
                             "endTime": closing, "sessionOpen": midnight, "sessionClose": closing})
            midnight = closing
        return {"sessions": sessions, "identity": {"calendarVersion": "crypto-24x7-utc.v1"}}
    if profile.name == "CME_EQUITY_GLOBEX_ETH":
        from ati_shared_sdk.common.market_data.cme_calendar import cme_equity_matching_sessions

        try:
            result = cme_equity_matching_sessions(
                instrument_id, start, end, include_envelope_overlap=True,
            )
        except ValueError as exc:
            raise SessionCalendarUnavailable(str(exc)) from exc
        return {"sessions": result["sessions"], "identity": {
            "calendarVersion": result["calendarVersion"],
            "calendarEvidenceHash": result["evidenceHash"],
            "calendarEvidenceBounds": {
                key: value.isoformat().replace("+00:00", "Z")
                for key, value in result["evidenceBounds"].items()
            },
            "calendarEvidenceSources": result["evidenceSources"],
        }}
    if profile.name in EQUITY_ETH_PROFILES.values():
        first = start.astimezone(NEW_YORK).date()
        last = end.astimezone(NEW_YORK).date() + timedelta(days=1)
        sessions = []
        for offset in range((last - first).days + 1):
            day = first + timedelta(days=offset)
            intervals = equity_matching_intervals(day, profile.name)
            if intervals and intervals[0][0] < end and start < intervals[-1][1]:
                opened, closed = intervals[0][0], intervals[-1][1]
                sessions.append({"date": day.isoformat(), "startTime": opened, "endTime": closed,
                                 "sessionOpen": opened, "sessionClose": closed,
                                 "matchingIntervals": [{"startTime": left, "endTime": right}
                                                       for left, right in intervals]})
        return {"sessions": sessions, "identity": {"calendarVersion": EQUITY_ETH_CALENDAR_VERSION}}
    sessions = []
    for year in range(start.year, end.year + 1):
        for day, (opened, closed) in cash_sessions(year).items():
            sessions.append({"date": day.isoformat(), "startTime": opened, "endTime": closed,
                             "sessionOpen": opened, "sessionClose": closed})
    return {"sessions": sessions, "identity": {}}
