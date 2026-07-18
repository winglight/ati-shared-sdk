"""Symbol normalization helpers shared across strategy modules."""

from __future__ import annotations

import re
from typing import Iterable

__all__ = [
    "normalize_symbol_token",
    "extract_symbol_root",
    "build_symbol_aliases",
    "symbols_match",
]

_FUTURE_MONTH_CODES = "FGHJKMNQUVXZ"
_FUTURE_CONTRACT_PATTERN = re.compile(r"^([A-Z]{1,8})([FGHJKMNQUVXZ])(\d{1,4})$")
_FUTURE_NUMERIC_SUFFIX_PATTERN = re.compile(r"^([A-Z]{1,8})(\d{4,8})$")


def normalize_symbol_token(value: str | None) -> str | None:
    if value is None:
        return None
    token = str(value).strip().upper()
    if not token:
        return None
    if token.startswith("FUT:"):
        token = token[4:]
    token = token.strip()
    return token or None


def extract_symbol_root(value: str | None) -> str | None:
    token = normalize_symbol_token(value)
    if not token:
        return None

    contract_match = _FUTURE_CONTRACT_PATTERN.match(token)
    if contract_match:
        return contract_match.group(1)

    numeric_match = _FUTURE_NUMERIC_SUFFIX_PATTERN.match(token)
    if numeric_match:
        return numeric_match.group(1)

    letters = "".join(ch for ch in token if ch.isalpha())
    has_digits = any(ch.isdigit() for ch in token)
    if has_digits and letters:
        month_code = letters[-1]
        if month_code in _FUTURE_MONTH_CODES and len(letters) > 1:
            return letters[:-1]
    return letters or token


def build_symbol_aliases(value: str | None) -> tuple[str, ...]:
    token = normalize_symbol_token(value)
    if not token:
        return tuple()
    aliases: list[str] = [token]
    root = extract_symbol_root(token)
    if root and root not in aliases:
        aliases.append(root)
    return tuple(aliases)


def symbols_match(left: str | None, right: str | None) -> bool:
    left_aliases = set(build_symbol_aliases(left))
    right_aliases = set(build_symbol_aliases(right))
    if not left_aliases or not right_aliases:
        return False
    return not left_aliases.isdisjoint(right_aliases)


def iter_symbol_aliases(values: Iterable[str | None]) -> set[str]:
    aliases: set[str] = set()
    for value in values:
        aliases.update(build_symbol_aliases(value))
    return aliases
