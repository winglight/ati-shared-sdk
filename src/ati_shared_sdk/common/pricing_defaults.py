"""Default price normalisation rules shared across services.

The mappings follow the dashboard redesign notes which require index futures
prices to be converted using their contract point values (e.g. MNQ=2, NQ=20,
ES=50). These defaults ensure account snapshots, REST responses and WebSocket
updates are delivered in display-ready prices even when the environment does
not override `*_PRICE_NORMALIZATION_RULES` settings. They are also reused when
deriving currency-denominated PnL for those futures contracts.
"""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Literal, Mapping

_FUTURE_MONTH_CODES = frozenset("FGHJKMNQUVXZ")

# Point value (USD per index point) for major index futures and micro contracts.
_INDEX_FUTURE_POINT_VALUES: Mapping[str, float] = {
    "MNQ": 2.0,
    "NQ": 20.0,
    "ES": 50.0,
    "MES": 5.0,
    "MYM": 0.5,
    "YM": 5.0,
    "RTY": 50.0,
    "M2K": 5.0,
    "NKD": 5.0,
    "NIY": 5.0,
    "DAX": 25.0,
    "FDAX": 25.0,
    "FDXM": 5.0,
    "FESX": 10.0,
    "IF": 300.0,
    "IH": 300.0,
    "IC": 200.0,
    "IM": 200.0,
}

_INDEX_FUTURE_MIN_PRICE_INCREMENTS: Mapping[str, float] = {
    "MNQ": 0.25,
    "NQ": 0.25,
    "ES": 0.25,
    "MES": 0.25,
    "MYM": 1.0,
    "YM": 1.0,
    "RTY": 0.1,
    "M2K": 0.1,
}

# Contract multipliers (underlying units per $1 price move) for major crypto futures.
_CRYPTO_FUTURE_CONTRACT_MULTIPLIERS: Mapping[str, float] = {
    # CME Bitcoin futures (BTC) and Micro Bitcoin futures (MBT)
    "BTC": 5.0,
    "MBT": 0.1,
    # CME Ether futures (ETH) and Micro Ether futures (MET)
    "ETH": 50.0,
    "MET": 0.1,
}


def _build_default_rules() -> Mapping[str, float]:
    rules: dict[str, float] = {}
    for symbol, point_value in _INDEX_FUTURE_POINT_VALUES.items():
        if point_value <= 0:
            continue
        scale = 1.0 / point_value
        rules[symbol] = scale
        rules[f"FUT:{symbol}"] = scale
    return rules


DEFAULT_PRICE_NORMALIZATION_RULES: Mapping[str, float] = _build_default_rules()


def extract_index_future_root(symbol: str | None) -> str:
    """Return the root symbol for an equity index future."""

    if symbol is None:
        return ""
    token = str(symbol).strip().upper()
    if token.startswith("FUT:"):
        token = token[4:]
    if not token:
        return ""
    known_roots = tuple(sorted(_INDEX_FUTURE_POINT_VALUES.keys(), key=len, reverse=True))
    for root in known_roots:
        if token.startswith(root):
            return root
    letters = "".join(ch for ch in token if ch.isalpha())
    has_digits = any(ch.isdigit() for ch in token)
    if has_digits and letters:
        month_code = letters[-1]
        if month_code in _FUTURE_MONTH_CODES and len(letters) > 1:
            return letters[:-1]
    return letters or token


def resolve_index_future_point_value(symbol: str | None) -> float | None:
    """Return the contract point value for ``symbol`` if it is an index future."""

    root = extract_index_future_root(symbol)
    if not root:
        return None
    return _INDEX_FUTURE_POINT_VALUES.get(root)


def resolve_min_price_increment(symbol: str | None, sec_type: str | None = None) -> float | None:
    """Return the default minimum price increment for order prices."""

    root = extract_index_future_root(symbol)
    if root:
        increment = _INDEX_FUTURE_MIN_PRICE_INCREMENTS.get(root)
        if increment is not None:
            return increment
    normalized_sec_type = str(sec_type or "").strip().upper()
    if normalized_sec_type == "FUT":
        return None
    return 0.01


def normalize_stop_order_price(
    price: float,
    *,
    symbol: str | None,
    side: Literal["long", "short"],
    sec_type: str | None = None,
) -> float:
    """Align stop-market trigger prices to the instrument's price increment."""

    value = float(price)
    if not math.isfinite(value):
        return value
    increment = resolve_min_price_increment(symbol, sec_type)
    if increment is None or increment <= 0:
        return value
    value_decimal = Decimal(str(value))
    increment_decimal = Decimal(str(increment))
    rounding = ROUND_FLOOR if side == "long" else ROUND_CEILING
    ticks = (value_decimal / increment_decimal).to_integral_value(rounding=rounding)
    normalized = ticks * increment_decimal
    return float(normalized)


def resolve_crypto_future_multiplier(symbol: str | None) -> float | None:
    """Return the contract multiplier for crypto futures like BTC/ETH/MBT/MET.

    The multiplier represents underlying units per $1 move (e.g., MET=0.1 ETH).
    """

    root = extract_index_future_root(symbol)
    if not root:
        return None
    return _CRYPTO_FUTURE_CONTRACT_MULTIPLIERS.get(root)


__all__ = [
    "DEFAULT_PRICE_NORMALIZATION_RULES",
    "extract_index_future_root",
    "normalize_stop_order_price",
    "resolve_index_future_point_value",
    "resolve_min_price_increment",
    "resolve_crypto_future_multiplier",
]
