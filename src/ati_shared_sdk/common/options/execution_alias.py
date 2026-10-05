"""Alpaca match candidates, not unconditional activity ID truncation.

A candidate alone is never a financial key. Orders must first verify retained
account/order/leg/contract/side/quantity/price evidence under its account lock.
"""

from uuid import UUID

from .errors import require


def alpaca_match_candidate(source, native_id):
    if source == "ALPACA_TRADE_UPDATES":
        candidate = native_id
    else:
        require(source == "ALPACA_ACTIVITY_FILL" and native_id.count("::") == 1,
                "EXECUTION_ALIAS_INVALID", "Only a FILL activity has an execution UUID candidate.")
        prefix, candidate = native_id.split("::")
        require(bool(prefix), "EXECUTION_ALIAS_INVALID", "Activity prefix must remain present.")
    try:
        valid = str(UUID(candidate)) == candidate
    except (ValueError, TypeError, AttributeError):
        valid = False
    require(valid, "EXECUTION_ALIAS_INVALID", "Execution match candidate must be a canonical UUID.")
    return candidate
