"""Unified market-hours helpers (crypto, NYSE/NASDAQ, and CME futures)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    "DEFAULT_MARKET_TIMEZONE",
    "is_market_open",
    "next_market_open",
    "is_us_equity_holiday",
    "is_us_equity_trading_day",
]

DEFAULT_MARKET_TIMEZONE = "America/New_York"
_MARKET_TZ_CACHE: ZoneInfo | None = None
_US_EQUITY_HOLIDAY_CACHE: dict[int, set[date]] = {}

_CME_FUTURE_EXCHANGES = {"CME", "CBOT", "NYMEX", "COMEX"}
_US_EQUITY_EXCHANGES = {"NASDAQ", "NYSE", "ARCA", "BATS", "IEX", "SMART"}
_CRYPTO_EXCHANGES = {"BINANCE", "BYBIT", "COINBASE", "KRAKEN", "OKX"}
_CRYPTO_SEC_TYPES = {"CRYPTO", "CRYPTO_SPOT", "CRYPTO_PERPETUAL"}
_INDEX_FUTURE_ROOTS = {"ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K"}


def _market_tz() -> ZoneInfo:
    global _MARKET_TZ_CACHE
    if _MARKET_TZ_CACHE is not None:
        return _MARKET_TZ_CACHE
    try:
        _MARKET_TZ_CACHE = ZoneInfo(DEFAULT_MARKET_TIMEZONE)
    except ZoneInfoNotFoundError:
        _MARKET_TZ_CACHE = ZoneInfo("UTC")
    return _MARKET_TZ_CACHE


def _to_market_time(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=ZoneInfo("UTC"))
    return moment.astimezone(_market_tz())


def _observed_us_holiday(day: date) -> date:
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def _nth_weekday_of_month(year: int, month: int, weekday: int, nth: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (nth - 1) * 7)


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    if month == 12:
        next_month = date(year + 1, 1, 1)
    else:
        next_month = date(year, month + 1, 1)
    cursor = next_month - timedelta(days=1)
    while cursor.weekday() != weekday:
        cursor -= timedelta(days=1)
    return cursor


def _easter_sunday(year: int) -> date:
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l_var = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_var) // 451
    month = (h + l_var - 7 * m + 114) // 31
    day = ((h + l_var - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _good_friday(year: int) -> date:
    return _easter_sunday(year) - timedelta(days=2)


def _us_equity_holidays(year: int) -> set[date]:
    cached = _US_EQUITY_HOLIDAY_CACHE.get(year)
    if cached is not None:
        return cached
    holidays = {
        _observed_us_holiday(date(year, 1, 1)),
        _nth_weekday_of_month(year, 1, 0, 3),
        _nth_weekday_of_month(year, 2, 0, 3),
        _good_friday(year),
        _last_weekday_of_month(year, 5, 0),
        _observed_us_holiday(date(year, 6, 19)),
        _observed_us_holiday(date(year, 7, 4)),
        _nth_weekday_of_month(year, 9, 0, 1),
        _nth_weekday_of_month(year, 11, 3, 4),
        _observed_us_holiday(date(year, 12, 25)),
    }
    _US_EQUITY_HOLIDAY_CACHE[year] = holidays
    return holidays


def is_us_equity_holiday(day: date) -> bool:
    return day in _us_equity_holidays(day.year) or day in _us_equity_holidays(day.year + 1)


def is_us_equity_trading_day(day: date) -> bool:
    return day.weekday() < 5 and not is_us_equity_holiday(day)


def _is_us_equity_early_close(day: date) -> bool:
    if day.weekday() >= 5:
        return False
    thanksgiving = _nth_weekday_of_month(day.year, 11, 3, 4)
    if day == thanksgiving + timedelta(days=1):
        return True
    christmas_eve = date(day.year, 12, 24)
    if day == christmas_eve and christmas_eve.weekday() < 5:
        return True
    july_3 = date(day.year, 7, 3)
    if day == july_3 and july_3.weekday() < 5:
        return True
    return False


def _normalise_symbol(symbol: str | None) -> str | None:
    if not isinstance(symbol, str):
        return None
    token = symbol.strip().upper()
    if not token:
        return None
    if token.startswith("FUT:"):
        token = token[4:]
    token = re.sub(r"[\s\-_/].*$", "", token)
    return token or None


def _normalise_exchange(exchange: str | None) -> str | None:
    if not isinstance(exchange, str):
        return None
    token = exchange.strip().upper()
    return token or None


def _normalise_sec_type(sec_type: str | None) -> str | None:
    if not isinstance(sec_type, str):
        return None
    token = sec_type.strip().upper()
    return token or None


def _is_index_future_symbol(symbol: str | None) -> bool:
    token = _normalise_symbol(symbol)
    if not token:
        return False
    if token in _INDEX_FUTURE_ROOTS:
        return True
    # Match roots as prefixes to support expiries like M2KH6 / MNQM6.
    return any(token.startswith(root) for root in _INDEX_FUTURE_ROOTS)


def _is_us_equity_symbol(symbol: str | None) -> bool:
    token = _normalise_symbol(symbol)
    return bool(token and re.fullmatch(r"[A-Z]{1,5}", token))


def _is_cme_open(local: datetime) -> bool:
    weekday = local.weekday()
    current_time = local.time()
    if weekday == 5:
        return False
    if weekday == 6 and current_time < time(18, 0):
        return False
    if weekday in {0, 1, 2, 3} and time(17, 0) <= current_time < time(18, 0):
        return False
    if weekday == 4 and current_time >= time(17, 0):
        return False
    return True


def _is_us_equity_open(local: datetime, *, extended_hours: bool = False) -> bool:
    day = local.date()
    if not is_us_equity_trading_day(day):
        return False
    if extended_hours:
        # IBKR's US-equity extended session is conventionally represented as
        # 04:00–20:00 ET.  Keep the exchange holiday/weekend calendar intact,
        # but allow strategy bars and latency checks to use that session.
        return time(4, 0) <= local.time() < time(20, 0)
    close_time = time(13, 0) if _is_us_equity_early_close(day) else time(16, 0)
    return time(9, 30) <= local.time() < close_time


def _market_kind(
    *,
    symbol: str | None,
    exchange: str | None,
    sec_type: str | None,
) -> str:
    exchange_token = _normalise_exchange(exchange)
    sec_type_token = _normalise_sec_type(sec_type)
    if sec_type_token in _CRYPTO_SEC_TYPES or exchange_token in _CRYPTO_EXCHANGES:
        return "crypto_24x7"
    if _is_index_future_symbol(symbol):
        return "cme_index_future"
    if sec_type_token == "FUT" and exchange_token in _CME_FUTURE_EXCHANGES:
        return "cme_index_future"
    if sec_type_token == "STK":
        return "us_equity"
    if exchange_token in _US_EQUITY_EXCHANGES:
        return "us_equity"
    if _is_us_equity_symbol(symbol):
        return "us_equity"
    return "weekday_generic"


def is_market_open(
    moment: datetime,
    *,
    symbol: str | None = None,
    exchange: str | None = None,
    sec_type: str | None = None,
    extended_hours: bool = False,
) -> bool:
    local = _to_market_time(moment)
    kind = _market_kind(symbol=symbol, exchange=exchange, sec_type=sec_type)
    if kind == "crypto_24x7":
        return True
    if kind == "cme_index_future":
        return _is_cme_open(local)
    if kind == "us_equity":
        return _is_us_equity_open(local, extended_hours=extended_hours)
    return local.weekday() < 5


def next_market_open(
    moment: datetime,
    *,
    symbol: str | None = None,
    exchange: str | None = None,
    sec_type: str | None = None,
    extended_hours: bool = False,
) -> datetime:
    local = _to_market_time(moment)
    kind = _market_kind(symbol=symbol, exchange=exchange, sec_type=sec_type)

    if kind == "crypto_24x7":
        return local

    if kind == "cme_index_future":
        wd = local.weekday()
        t = local.time()
        if wd == 6 and t < time(18, 0):
            return datetime.combine(local.date(), time(18, 0), tzinfo=_market_tz())
        if wd in {0, 1, 2, 3} and time(17, 0) <= t < time(18, 0):
            return datetime.combine(local.date(), time(18, 0), tzinfo=_market_tz())
        if wd == 4 and t >= time(17, 0):
            days = 2
            return datetime.combine(local.date() + timedelta(days=days), time(18, 0), tzinfo=_market_tz())
        if wd == 5:
            days = 1
            return datetime.combine(local.date() + timedelta(days=days), time(18, 0), tzinfo=_market_tz())
        # Already open (or unknown edge): return current local moment.
        return local

    if kind == "us_equity":
        candidate_day = local.date()
        session_open = time(4, 0) if extended_hours else time(9, 30)
        if is_us_equity_trading_day(candidate_day) and local.time() < session_open:
            return datetime.combine(candidate_day, session_open, tzinfo=_market_tz())
        # Find next trading day open.
        candidate_day += timedelta(days=1)
        while not is_us_equity_trading_day(candidate_day):
            candidate_day += timedelta(days=1)
        return datetime.combine(candidate_day, session_open, tzinfo=_market_tz())

    # Generic weekday fallback
    if local.weekday() < 5:
        return local
    days = (7 - local.weekday()) % 7
    if days == 0:
        days = 1
    return datetime.combine(local.date() + timedelta(days=days), time(0, 0), tzinfo=_market_tz())
