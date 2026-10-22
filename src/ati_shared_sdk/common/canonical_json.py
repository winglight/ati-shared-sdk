"""ATI canonical JSON V1; one implementation for source and research contracts."""
from __future__ import annotations
import hashlib
import json
import math
from typing import Any
from .contract_value_error import ContractError
MAX_SAFE_INTEGER = 9_007_199_254_740_991

def _validate_json_value(value: Any) -> None:
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, int):
        if abs(value) > MAX_SAFE_INTEGER:
            raise ContractError("INVALID_DEFINITION", "integer exceeds JSON safe range")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ContractError("INVALID_DEFINITION", "NaN and Infinity are forbidden")
        return
    if isinstance(value, list):
        for item in value:
            _validate_json_value(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ContractError("INVALID_DEFINITION", "JSON object keys must be strings")
            _validate_json_value(item)
        return
    raise ContractError("INVALID_DEFINITION", f"unsupported JSON value: {type(value).__name__}")


def canonical_json(value: Any) -> bytes:
    """Serialize ATI_CANONICAL_JSON_V1 bytes.

    CPython's encoder provides binary64 shortest-roundtrip numbers and Unicode
    code-point key ordering.  The preflight adds V3's finite/safe-number rules
    and normalizes negative zero.
    """

    _validate_json_value(value)

    def normalize(item: Any) -> Any:
        if isinstance(item, float) and item == 0:
            return 0
        if isinstance(item, list):
            return [normalize(child) for child in item]
        if isinstance(item, dict):
            return {key: normalize(child) for key, child in item.items()}
        return item

    return json.dumps(
        normalize(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def canonical_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def absent_value_hash() -> str:
    return canonical_hash({"atiAbsent": True})

