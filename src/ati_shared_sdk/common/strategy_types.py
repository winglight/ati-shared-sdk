"""Common typing helpers for strategy identifiers."""

from __future__ import annotations

from typing import Any, Union

__all__ = ["StrategyIdentifier", "normalize_strategy_identifier"]

StrategyIdentifier = Union[int, str]


def normalize_strategy_identifier(value: Any) -> StrategyIdentifier | None:
    """Coerce arbitrary strategy identifier inputs into a canonical form."""

    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        try:
            return int(text)
        except ValueError:
            return text
    return text
