from __future__ import annotations

import math
import re
from typing import Any, Mapping

__all__ = ["normalize_order_submission_payload"]

_VALID_ORDER_TYPES: frozenset[str] = frozenset({"MKT", "LMT", "STP", "STP LMT", "TRAIL"})
_VALID_SIDES: frozenset[str] = frozenset({"BUY", "SELL"})
_FUTURE_SYMBOL_CODE_PATTERN = re.compile(r"^[A-Z]{1,3}[FGHJKMNQUVXZ]\d{1,4}$")
_INDEX_FUTURE_ROOTS: tuple[str, ...] = ("MES", "MNQ", "ES", "NQ", "YM", "MYM", "RTY", "M2K")
_VALID_OPTION_RIGHTS: frozenset[str] = frozenset({"C", "P"})


def normalize_order_submission_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    symbol = _coerce_text(payload.get("symbol")).upper()
    if not symbol:
        raise ValueError("symbol must not be empty")

    sec_type = _coerce_text(payload.get("sec_type") or "STK").upper() or "STK"
    raw_local_symbol = _coerce_nullable_text(payload.get("local_symbol")) or None
    local_symbol = raw_local_symbol.upper() if raw_local_symbol is not None else None
    strike = _coerce_optional_number(payload.get("strike"), field="strike")
    right: str | None = None
    underlying_symbol = _coerce_nullable_text(payload.get("underlying_symbol")).upper() or None

    if _FUTURE_SYMBOL_CODE_PATTERN.match(symbol):
        sec_type = "FUT"
    if sec_type == "FUT":
        local_symbol = _normalize_contract_local_symbol(raw_local_symbol)
        symbol, local_symbol = _normalize_future_identity(symbol, local_symbol)

    side = _coerce_text(payload.get("side")).upper()
    if side not in _VALID_SIDES:
        raise ValueError(f"unsupported side: {side or 'empty'}")

    order_type = _normalize_order_type(payload.get("order_type"))
    quantity = _coerce_number(payload.get("quantity"), field="quantity", allow_zero=False)
    limit_price = _coerce_optional_number(payload.get("limit_price"), field="limit_price")
    stop_price = _coerce_optional_number(payload.get("stop_price"), field="stop_price")

    if order_type == "LMT" and limit_price is None:
        raise ValueError("limit_price is required for LMT order_type")
    if order_type in {"STP", "STP LMT"} and stop_price is None:
        raise ValueError("stop_price is required for stop order_type")

    last_trade_date = _normalize_last_trade_date(payload.get("last_trade_date"))
    if sec_type == "FUT" and last_trade_date is not None:
        if not re.fullmatch(r"\d{6}|\d{8}", last_trade_date):
            raise ValueError("last_trade_date must be YYYYMM or YYYYMMDD for FUT")
    if sec_type == "FUT":
        if local_symbol is not None and not re.fullmatch(
            r"^[A-Z]{1,3}[FGHJKMNQUVXZ]\d{1,4}$", local_symbol
        ):
            raise ValueError("local_symbol must be an explicit futures contract code")
        if (
            local_symbol is None
            and last_trade_date is None
            and not _is_index_future_symbol(symbol)
        ):
            raise ValueError("FUT order must provide local_symbol or last_trade_date")
    if sec_type in {"OPT", "IOPT"}:
        right = _normalize_option_right(payload.get("right"))
        if local_symbol is None and (
            last_trade_date is None or strike is None or right is None
        ):
            raise ValueError(
                "OPT order must provide local_symbol or explicit last_trade_date, strike, and right"
            )

    normalized["symbol"] = symbol
    normalized["sec_type"] = sec_type
    normalized["local_symbol"] = local_symbol
    normalized["side"] = side
    normalized["order_type"] = order_type
    normalized["quantity"] = quantity
    normalized["limit_price"] = limit_price
    normalized["stop_price"] = stop_price
    normalized["last_trade_date"] = last_trade_date
    normalized["strike"] = strike
    normalized["right"] = right
    normalized["underlying_symbol"] = underlying_symbol
    normalized["exchange"] = _coerce_nullable_text(payload.get("exchange")).upper() or None
    normalized["currency"] = _coerce_nullable_text(payload.get("currency")).upper() or None
    return normalized


def _normalize_future_identity(symbol: str, local_symbol: str | None) -> tuple[str, str | None]:
    if _FUTURE_SYMBOL_CODE_PATTERN.match(symbol):
        if local_symbol is None:
            local_symbol = symbol
        match = re.match(r"^([A-Z]{1,3})[FGHJKMNQUVXZ]\d{1,4}$", symbol)
        if match:
            symbol = match.group(1)
    return symbol, local_symbol


def _normalize_order_type(value: Any) -> str:
    text = _coerce_text(value).upper()
    aliases = {
        "MARKET": "MKT",
        "LIMIT": "LMT",
        "STOP": "STP",
        "STOP_LIMIT": "STP LMT",
        "STOPLIMIT": "STP LMT",
        "TRAILING": "TRAIL",
    }
    text = aliases.get(text, text)
    if text not in _VALID_ORDER_TYPES:
        raise ValueError(f"unsupported order_type: {text or 'empty'}")
    return text


def _coerce_text(value: Any) -> str:
    if hasattr(value, "value"):
        value = getattr(value, "value")
    text = str(value or "").strip()
    return text


def _coerce_nullable_text(value: Any) -> str:
    if value is None:
        return ""
    return _coerce_text(value)


def _coerce_number(value: Any, *, field: str, allow_zero: bool) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be finite")
    if allow_zero:
        if number < 0:
            raise ValueError(f"{field} must be >= 0")
    elif number <= 0:
        raise ValueError(f"{field} must be > 0")
    return number


def _coerce_optional_number(value: Any, *, field: str) -> float | None:
    if value is None or value == "":
        return None
    return _coerce_number(value, field=field, allow_zero=False)


def _normalize_last_trade_date(value: Any) -> str | None:
    text = _coerce_nullable_text(value)
    if not text:
        return None
    return text


def _normalize_option_right(value: Any) -> str | None:
    text = _coerce_nullable_text(value).upper()
    if not text:
        return None
    aliases = {"CALL": "C", "PUT": "P"}
    text = aliases.get(text, text)
    if text not in _VALID_OPTION_RIGHTS:
        raise ValueError("right must be CALL/PUT or C/P for OPT")
    return text


def _normalize_contract_local_symbol(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    simplified = re.sub(r"\s+", "", value).upper()
    return simplified or None


def _is_index_future_symbol(symbol: str) -> bool:
    token = (symbol or "").strip().upper()
    if not token:
        return False
    return any(token == root or token.startswith(root) for root in _INDEX_FUTURE_ROOTS)
