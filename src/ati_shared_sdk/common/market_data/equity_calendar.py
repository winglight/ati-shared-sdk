"""US equity market-data hours and New York trading-date labels."""

from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
EQUITY_23X5_FIRST_TRADE_DATE = date(2026, 12, 7)
EQUITY_ETH_CALENDAR_VERSION = "us-equities-eth.2026-12-07.v1"

# These are the planned market-data windows. Broker Runner owns native
# trading calendars and order capabilities, including IBKR's EARLY route.
EQUITY_ETH = "US_EQUITIES_ETH"
EQUITY_NASDAQ_ETH = "US_EQUITIES_NASDAQ_ETH"
EQUITY_LEGACY_ETH = "US_EQUITIES_LEGACY_ETH"
EQUITY_ETH_PROFILES = {
    "US_EQUITIES": EQUITY_ETH,
    "US_EQUITIES_NASDAQ": EQUITY_NASDAQ_ETH,
    "US_EQUITIES_LEGACY": EQUITY_LEGACY_ETH,
}
EQUITY_23X5_START = datetime.combine(EQUITY_23X5_FIRST_TRADE_DATE - timedelta(days=1), time(21), NEW_YORK)


@lru_cache(maxsize=24)
def cash_sessions(year: int) -> dict[date, tuple[datetime, datetime]]:
    import exchange_calendars as calendars

    schedule = calendars.get_calendar("XNYS", start=f"{year}-01-01", end=f"{year}-12-31").schedule
    return {label.date(): (row.open.to_pydatetime(), row.close.to_pydatetime())
            for label, row in schedule.iterrows()}


def equity_eth_profile(exchange: str | None) -> str:
    """Select the observation window for an explicit US equity data route."""
    route = (exchange or "").upper()
    if route in {"NASDAQ", "ISLAND"}:
        return EQUITY_NASDAQ_ETH
    if route in {"SMART", "ARCA", "EDGX", "MEMX", "24X"}:
        return EQUITY_ETH
    return EQUITY_LEGACY_ETH


@lru_cache(maxsize=4096)
def equity_matching_intervals(day: date, profile: str) -> tuple[tuple[datetime, datetime], ...]:
    """Find matching intervals for one trade date, with half-open UTC bounds."""
    rth = cash_sessions(day.year).get(day)
    if rth is None:
        return ()
    if profile == "US_EQUITIES_RTH":
        return (rth,)
    if profile not in {EQUITY_ETH, EQUITY_NASDAQ_ETH, EQUITY_LEGACY_ETH}:
        raise ValueError(f"unknown equity session profile: {profile}")
    short_day = rth[1].astimezone(NEW_YORK).time() < time(16)
    closing = datetime.combine(day, time(17 if short_day else 20), NEW_YORK).astimezone(UTC)
    premarket = datetime.combine(day, time(4), NEW_YORK).astimezone(UTC)
    if profile == EQUITY_LEGACY_ETH or day < EQUITY_23X5_FIRST_TRADE_DATE:
        return ((premarket, closing),)
    overnight = datetime.combine(day - timedelta(days=1), time(21), NEW_YORK).astimezone(UTC)
    if profile == EQUITY_NASDAQ_ETH:
        pause = datetime.combine(day, time(3, 55), NEW_YORK).astimezone(UTC)
        return ((overnight, pause), (premarket, closing))
    return ((overnight, closing),)


def equity_trade_date(moment: datetime, profile: str) -> date | None:
    local_day = moment.astimezone(NEW_YORK).date()
    for day in (local_day, local_day + timedelta(days=1)):
        if any(start <= moment < end for start, end in equity_matching_intervals(day, profile)):
            return day
    return None
