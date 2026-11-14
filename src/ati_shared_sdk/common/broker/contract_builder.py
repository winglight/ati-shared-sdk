"""Exchange contract conventions and legacy neutral-query compatibility."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Mapping
from zoneinfo import ZoneInfo


INDEX_FUTURE_SYMBOLS: frozenset[str] = frozenset(
    {
        "ES",
        "MES",
        "NQ",
        "MNQ",
        "YM",
        "MYM",
        "RTY",
        "M2K",
    }
)

INDEX_FUTURE_DEFAULT_EXCHANGES: dict[str, str] = {
    "ES": "CME",
    "MES": "CME",
    "NQ": "CME",
    "MNQ": "CME",
    "YM": "CBOT",
    "MYM": "CBOT",
    "RTY": "CME",
    "M2K": "CME",
}

INDEX_FUTURE_EXCHANGE_OVERRIDES: dict[str, str | None] = {
    "SMART": None,
    "NYBOT": "CME",
    "ICE": "CME",
    "ICEUS": "CME",
}

INDEX_FUTURE_ROOTS: tuple[str, ...] = tuple(sorted(INDEX_FUTURE_SYMBOLS, key=len, reverse=True))

VIX_FUTURE_ROOTS: frozenset[str] = frozenset({"VX", "VIX"})

# 特殊月度期货根符号（目前覆盖 MET），用于到期推断；交易所仍使用 CME
CRYPTO_FUTURE_ROOTS: frozenset[str] = frozenset({"MET"})

# Recognize currency pairs before the USD crypto heuristic. Keep the vocabulary
# bounded so arbitrary six-letter equity symbols do not become FX contracts.
FIAT_CURRENCY_CODES: frozenset[str] = frozenset({
    "USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD", "CNH", "CNY",
    "HKD", "SGD", "SEK", "NOK", "DKK", "MXN", "ZAR", "PLN", "HUF", "CZK",
    "ILS", "TRY", "KRW", "INR", "BRL",
})

FUTURE_EXCHANGE_FALLBACKS: dict[str, tuple[str, ...]] = {
    "GLOBEX": ("GLOBEX", "CME", "CFE"),
    "CME": ("CME", "GLOBEX", "CFE"),
    "ECBOT": ("ECBOT", "CBOT"),
    "CBOT": ("CBOT", "ECBOT"),
    "CBOE": ("CBOE", "CFE"),
    "NYBOT": ("NYBOT", "CME", "ICEUS", "ICE"),
    "ICEUS": ("ICEUS", "CME", "NYBOT"),
    "ICE": ("ICE", "CME", "NYBOT"),
    "SMART": ("SMART", "CFE"),
    "CFE": ("CFE", "CBOE"),
}

FUTURE_SYMBOL_CODE_PATTERN = re.compile(r"^[A-Z]{1,3}[FGHJKMNQUVXZ]\d{1,4}$")

CONTRACT_MONTH_CODES: dict[str, int] = {
    "F": 1,
    "G": 2,
    "H": 3,
    "J": 4,
    "K": 5,
    "M": 6,
    "N": 7,
    "Q": 8,
    "U": 9,
    "V": 10,
    "X": 11,
    "Z": 12,
}

QUARTERLY_CONTRACT_MONTHS: tuple[int, ...] = (3, 6, 9, 12)
NEW_YORK_TZ = ZoneInfo("America/New_York")


@dataclass(slots=True)
class ContractDefaults:
    """Default exchanges and currencies used when values are not supplied."""

    stock_exchange: str | None = None
    stock_currency: str | None = None
    future_exchange: str | None = None
    future_currency: str | None = None
    index_exchange: str | None = None
    index_currency: str | None = None
    forex_exchange: str | None = None
    forex_currency: str | None = None


@dataclass(slots=True)
class ContractParams:
    """Normalized inputs for building a contract."""

    symbol: str
    sec_type: str | None = None
    exchange: str | None = None
    currency: str | None = None
    local_symbol: str | None = None
    primary_exchange: str | None = None
    trading_class: str | None = None
    last_trade_date_or_contract_month: str | None = None
    include_expired: bool | None = None
    strike: float | None = None
    right: str | None = None
    multiplier: str | None = None
    sec_id_type: str | None = None
    sec_id: str | None = None
    con_id: int | str | None = None
    metadata: Mapping[str, Any] | None = None


@dataclass(slots=True)
class ContractBuildResult:
    """Rendered contract alongside normalized attributes."""

    contract: Any
    exchange: str | None
    currency: str | None
    local_symbol: str | None
    sec_type: str


def IBContractFactory(defaults=None):
    """Legacy public name; delegates to the neutral query factory."""
    from .instrument_factory import BrokerContractFactory
    return BrokerContractFactory(defaults)


def _normalise_con_id(con_id: int | str | None, metadata: Mapping[str, Any]) -> int | str | None:
    candidate = con_id
    if candidate is None:
        raw_metadata_con_id = metadata.get("con_id", metadata.get("conId"))
        candidate = raw_metadata_con_id
    if isinstance(candidate, str):
        token = candidate.strip()
        if not token:
            return None
        try:
            return int(token)
        except ValueError:
            return token
    if candidate is None:
        return None
    try:
        return int(candidate)
    except (TypeError, ValueError):
        return str(candidate)


def _normalise_string(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _string_upper(value: Any) -> str | None:
    normalised = _normalise_string(value)
    return normalised.upper() if normalised else None


def _extract_metadata_sec_type(metadata: Mapping[str, Any]) -> str | None:
    for key in (
        "sec_type",
        "secType",
        "instrument_type",
        "instrumentType",
        "type",
    ):
        candidate = _string_upper(metadata.get(key))
        if candidate:
            return candidate
    instrument = metadata.get("instrument")
    if isinstance(instrument, str):
        parts = [part.strip() for part in instrument.split("|")]
        if len(parts) > 1 and parts[1]:
            return parts[1].upper()
    return None


def _extract_local_symbol(metadata: Mapping[str, Any]) -> str | None:
    for key in ("local_symbol", "localSymbol", "ib_local_symbol", "ibLocalSymbol"):
        value = metadata.get(key)
        normalised = _normalise_string(value)
        if normalised:
            simplified = re.sub(r"\s+", "", normalised).upper()
            if simplified:
                return simplified
    return None


def normalize_contract_local_symbol(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    simplified = re.sub(r"\s+", "", value).upper()
    return simplified or None


def extract_local_symbol_from_metadata(metadata: Mapping[str, Any]) -> str | None:
    return _extract_local_symbol(metadata)


def _coerce_reference_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(NEW_YORK_TZ).date()
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            return parsed.astimezone(NEW_YORK_TZ).date()
        return parsed.date()
    return None


def _infer_security_type(symbol: str, sec_type: str | None, metadata: Mapping[str, Any]) -> str:
    metadata_type = _extract_metadata_sec_type(metadata)
    initial = _string_upper(sec_type) or metadata_type or "STK"

    if metadata_type and metadata_type != "STK":
        return metadata_type

    if initial and initial != "STK":
        return initial

    symbol_key = _string_upper(symbol) or ""
    if FUTURE_SYMBOL_CODE_PATTERN.match(symbol_key):
        return "FUT"

    # Index futures like ES/NQ/YM should be treated as futures even when
    # provided without an explicit contract month (e.g., "NQ"). The previous
    # length guard incorrectly excluded two-letter roots and caused STK
    # inference, leading to conId qualification failures for DOM/ticker/bar
    # subscriptions. Map all known index future roots to FUT here.
    if symbol_key in INDEX_FUTURE_SYMBOLS:
        return "FUT"

    root = _resolve_future_root(symbol, metadata)
    if root and root in VIX_FUTURE_ROOTS:
        return "FUT"

    if (len(symbol_key) == 6 and symbol_key[:3] in FIAT_CURRENCY_CODES
            and symbol_key[3:] in FIAT_CURRENCY_CODES and symbol_key[:3] != symbol_key[3:]):
        return "CASH"

    # Spot gold/silver use commodity contracts, retaining the full symbol.
    # Check these bounded identifiers before the broad USD crypto heuristic.
    if symbol_key in {"XAUUSD", "XAGUSD"}:
        return "CMDTY"

    # Heuristics: common crypto USD pairs like BTCUSD/ETHUSDT should map to CRYPTO.
    symbol_key = _string_upper(symbol) or ""
    if symbol_key and (
        re.match(r"^[A-Z]{2,6}(?:USD|USDT|USDC)$", symbol_key)
        or re.match(r"^[A-Z]{2,6}[-/](?:USD|USDT|USDC)$", symbol_key)
    ):
        return "CRYPTO"

    local_symbol = _extract_local_symbol(metadata)
    if local_symbol and FUTURE_SYMBOL_CODE_PATTERN.match(local_symbol):
        return "FUT"

    return "STK"


def infer_security_type(symbol: str, sec_type: str | None, metadata: Mapping[str, Any]) -> str:
    return _infer_security_type(symbol, sec_type, metadata)


def _index_future_root(symbol: str) -> str | None:
    token = (symbol or "").strip().upper()
    if not token:
        return None
    for candidate in INDEX_FUTURE_ROOTS:
        if token.startswith(candidate):
            return candidate
    return None


def resolve_index_future_root(symbol: str) -> str | None:
    return _index_future_root(symbol)


def _normalise_index_future_exchange(symbol: str, exchange: str | None) -> str:
    normalised_exchange = (exchange or "").upper()
    root = _index_future_root(symbol)
    if root is None:
        return normalised_exchange

    default_exchange = INDEX_FUTURE_DEFAULT_EXCHANGES.get(root, "CME")
    if not normalised_exchange:
        return default_exchange

    override = INDEX_FUTURE_EXCHANGE_OVERRIDES.get(normalised_exchange)
    if override is not None:
        return override or default_exchange

    if normalised_exchange == default_exchange:
        return normalised_exchange

    return default_exchange


def normalize_index_future_exchange(symbol: str, exchange: str | None) -> str:
    return _normalise_index_future_exchange(symbol, exchange)


def _third_friday(year: int, month: int) -> date:
    first_day = date(year, month, 1)
    days_until_friday = (4 - first_day.weekday()) % 7
    first_friday = first_day + timedelta(days=days_until_friday)
    return first_friday + timedelta(days=14)


def _current_new_york_date() -> date:
    return datetime.now(NEW_YORK_TZ).date()


def _quarterly_rollover_date(expiry: date) -> date:
    return expiry - timedelta(days=4)


def _increment_month(year: int, month: int) -> tuple[int, int]:
    if month == 12:
        return year + 1, 1
    return year, month + 1


def _resolve_year_from_suffix(year_code: str, *, today: date | None = None) -> int | None:
    if not year_code or not year_code.isdigit():
        return None

    digits = len(year_code)
    suffix = int(year_code)
    if today is None:
        today = _current_new_york_date()

    if digits >= 4:
        return suffix

    current_year = today.year
    base = current_year - (current_year % (10**digits))
    year = base + suffix
    while year < current_year - 1:
        year += 10**digits
    return year


def _expiry_from_local_symbol(local_symbol: str, *, today: date | None = None) -> str | None:
    simplified = re.sub(r"\s+", "", local_symbol or "").upper()
    if not simplified:
        return None

    match = re.match(r"^[A-Z]+([FGHJKMNQUVXZ])(\d{1,4})$", simplified)
    if not match:
        return None

    month_code, year_code = match.groups()
    month = CONTRACT_MONTH_CODES.get(month_code)
    if month is None:
        return None

    year = _resolve_year_from_suffix(year_code, today=today)
    if year is None:
        return None

    return f"{year}{month:02d}"


def _nearest_quarterly_expiry(*, today: date | None = None, offset: int = 0) -> str:
    if today is None:
        today = _current_new_york_date()

    quarter_offset = max(0, int(offset))
    year = today.year
    while True:
        for month in QUARTERLY_CONTRACT_MONTHS:
            expiry = _third_friday(year, month)
            if today >= _quarterly_rollover_date(expiry):
                continue
            if quarter_offset:
                quarter_offset -= 1
                continue
            return expiry.strftime("%Y%m%d")
        year += 1


def _resolve_future_root(symbol: str, metadata: Mapping[str, Any]) -> str | None:
    candidates: tuple[Any, ...] = (
        symbol,
        metadata.get("resolved_symbol"),
        metadata.get("symbol"),
        metadata.get("root"),
        metadata.get("root_symbol"),
        metadata.get("rootSymbol"),
        metadata.get("trading_class"),
        metadata.get("tradingClass"),
    )

    for candidate in candidates:
        token = _string_upper(candidate)
        if not token:
            continue
        match = re.match(r"^([A-Z]{1,3})", token)
        if match:
            return match.group(1)
    return None


def _vix_monthly_settlement(year: int, month: int) -> date:
    next_year, next_month = _increment_month(year, month)
    third_friday_next_month = _third_friday(next_year, next_month)
    return third_friday_next_month - timedelta(days=30)


def _nearest_vix_expiry(*, today: date | None = None, offset: int = 0) -> str:
    if today is None:
        today = _current_new_york_date()

    month_offset = max(0, int(offset))
    year = today.year
    month = today.month

    while True:
        settlement = _vix_monthly_settlement(year, month)
        if settlement >= today:
            if month_offset == 0:
                return settlement.strftime("%Y%m%d")
            month_offset -= 1
        year, month = _increment_month(year, month)


def _infer_future_expiry(
    symbol: str,
    metadata: Mapping[str, Any],
    *,
    local_symbol: str | None = None,
    today: date | None = None,
) -> str:
    offset_value = metadata.get("expiry_offset") or metadata.get("front_month_offset")
    try:
        month_offset = int(offset_value) if offset_value is not None else 0
    except (TypeError, ValueError):
        month_offset = 0

    root = _resolve_future_root(symbol, metadata) or ""
    if root in VIX_FUTURE_ROOTS:
        return _nearest_vix_expiry(today=today, offset=month_offset)

    # Crypto futures typically list monthly contracts; infer the nearest month.
    if root in CRYPTO_FUTURE_ROOTS:
        return _nearest_monthly_contract_month(today=today, offset=month_offset)

    if symbol.upper() in INDEX_FUTURE_SYMBOLS:
        return _nearest_quarterly_expiry(today=today, offset=month_offset)

    if local_symbol:
        inferred = _expiry_from_local_symbol(local_symbol, today=today)
        if inferred:
            return inferred

    return ""


def infer_future_expiry(
    symbol: str,
    metadata: Mapping[str, Any],
    *,
    local_symbol: str | None = None,
    today: date | None = None,
) -> str:
    return _infer_future_expiry(
        symbol,
        metadata,
        local_symbol=local_symbol,
        today=today,
    )


def _nearest_monthly_contract_month(*, today: date | None = None, offset: int = 0) -> str:
    """Return the current or next monthly contract month in YYYYMM format.

    Used for non-index futures like CME crypto contracts where monthly listings
    are the norm. Resolve their exchange expiry before qualification.
    """
    if today is None:
        today = _current_new_york_date()
    month_offset = max(0, int(offset))
    year = today.year
    month = today.month
    for _ in range(month_offset):
        year, month = _increment_month(year, month)
    return f"{year}{month:02d}"


def _contract_month_token(value: str | None) -> str | None:
    token = str(value or "").strip()
    if re.fullmatch(r"\d{8}", token):
        return token[:6]
    if re.fullmatch(r"\d{6}", token):
        return token
    return None


def _build_index_future_local_symbol(symbol: str, contract_month: str) -> str | None:
    match = re.fullmatch(r"(\d{4})(\d{2})", contract_month or "")
    if not match:
        return None
    year = int(match.group(1))
    month = int(match.group(2))
    month_codes = {
        1: "F",
        2: "G",
        3: "H",
        4: "J",
        5: "K",
        6: "M",
        7: "N",
        8: "Q",
        9: "U",
        10: "V",
        11: "X",
        12: "Z",
    }
    month_code = month_codes.get(month)
    if month_code is None:
        return None
    return f"{symbol}{month_code}{year % 10}"


__all__ = [
    "ContractDefaults",
    "ContractParams",
    "ContractBuildResult",
    "IBContractFactory",
    "INDEX_FUTURE_SYMBOLS",
    "INDEX_FUTURE_DEFAULT_EXCHANGES",
    "INDEX_FUTURE_EXCHANGE_OVERRIDES",
    "INDEX_FUTURE_ROOTS",
    "FUTURE_EXCHANGE_FALLBACKS",
    "FUTURE_SYMBOL_CODE_PATTERN",
    "extract_local_symbol_from_metadata",
    "infer_future_expiry",
    "infer_security_type",
    "normalize_contract_local_symbol",
    "normalize_index_future_exchange",
    "resolve_index_future_root",
]
