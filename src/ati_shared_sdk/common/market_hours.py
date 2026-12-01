"""Unified market-hours helpers (crypto, NYSE/NASDAQ, and CME futures)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .market_data.equity_calendar import (
    EQUITY_LEGACY_ETH, cash_sessions, equity_matching_intervals, equity_trade_date,
)

__all__ = [
    "DEFAULT_MARKET_TIMEZONE",
    "is_market_open",
    "next_market_open",
    "is_us_equity_holiday",
    "is_us_equity_trading_day",
]

DEFAULT_MARKET_TIMEZONE = "America/New_York"
_MARKET_TZ_CACHE: ZoneInfo | None = None

_CME_FUTURE_EXCHANGES = {"CME", "CBOT", "NYMEX", "COMEX"}
_US_EQUITY_EXCHANGES = {"NASDAQ", "NYSE", "ARCA", "BATS", "IEX", "SMART", "ISLAND", "EDGX", "MEMX", "24X"}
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


def is_us_equity_holiday(day: date) -> bool:
    return day.weekday() < 5 and not is_us_equity_trading_day(day)


def is_us_equity_trading_day(day: date) -> bool:
    return day in cash_sessions(day.year)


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
    if sec_type_token == "STK":
        return "us_equity"
    if _is_index_future_symbol(symbol):
        return "cme_index_future"
    if sec_type_token == "FUT" and exchange_token in _CME_FUTURE_EXCHANGES:
        return "cme_index_future"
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
    equity_eth: str = EQUITY_LEGACY_ETH,
) -> bool:
    local = _to_market_time(moment)
    kind = _market_kind(symbol=symbol, exchange=exchange, sec_type=sec_type)
    if kind == "crypto_24x7":
        return True
    if kind == "cme_index_future":
        return _is_cme_open(local)
    if kind == "us_equity":
        return equity_trade_date(local, equity_eth if extended_hours else "US_EQUITIES_RTH") is not None
    return local.weekday() < 5


def next_market_open(
    moment: datetime,
    *,
    symbol: str | None = None,
    exchange: str | None = None,
    sec_type: str | None = None,
    extended_hours: bool = False,
    equity_eth: str = EQUITY_LEGACY_ETH,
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
        profile = equity_eth if extended_hours else "US_EQUITIES_RTH"
        while True:
            for opened, _ in equity_matching_intervals(candidate_day, profile):
                if opened > local:
                    return opened.astimezone(_market_tz())
            candidate_day += timedelta(days=1)

    # Generic weekday fallback
    if local.weekday() < 5:
        return local
    days = (7 - local.weekday()) % 7
    if days == 0:
        days = 1
    return datetime.combine(local.date() + timedelta(days=days), time(0, 0), tzinfo=_market_tz())
