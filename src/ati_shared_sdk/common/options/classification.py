"""Asset boundary for legacy symbol-based pricing and exit consumers.

Classification uses explicit broker metadata, never ticker spelling. Unknown
combo positions are excluded too: their legs cannot be valued as one stock.
"""

from collections.abc import Mapping


def requires_contract_accounting(sec_type: object) -> bool:
    return str(sec_type or "").strip().upper() in {
        "OPT", "FOP", "BAG", "OPTION", "OPTIONS", "US_OPTION",
    }


def is_contract_position(payload: Mapping[str, object]) -> bool:
    return any(requires_contract_accounting(payload.get(key)) for key in (
        "sec_type", "secType", "security_type", "asset_class", "assetClass",
    ))
