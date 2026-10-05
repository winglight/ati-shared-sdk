"""RFC 8785 hashing, strict JSON decoding, and exact domain scalars."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, localcontext
import hashlib
import json
import re
from typing import Any

import rfc8785

from .errors import OptionDomainError, require

DECIMAL_PATTERN = re.compile(r"^-?(0|[1-9][0-9]*)(\.[0-9]{1,12})?$")
UTC_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z$")


def decimal_value(value: str) -> Decimal:
    require(type(value) is str and bool(DECIMAL_PATTERN.fullmatch(value)),
            "DECIMAL_INVALID", "Expected a fixed-point decimal string with at most 12 places.")
    result = Decimal(value)
    require(result.copy_abs() < Decimal("1e53"), "DECIMAL_OVERFLOW", "DECIMAL(65,12) overflow.")
    return result


def decimal_string(value: Decimal) -> str:
    require(isinstance(value, Decimal) and value.is_finite(), "DECIMAL_INVALID", "Expected finite Decimal.")
    # normalize() uses the caller's decimal context and can silently round. Format exactly instead.
    text = format(value, "f")
    text = text.rstrip("0").rstrip(".") if "." in text else text
    text = "0" if value == 0 else text
    decimal_value(text)  # Reject overflow or excess precision, never truncate an authoritative value.
    return text


def exact_sum(values) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = 160
        return sum(values, Decimal(0))


def utc_datetime(value: str) -> datetime:
    require(type(value) is str and bool(UTC_PATTERN.fullmatch(value)),
            "TIME_INVALID", "Expected UTC RFC3339 with Z and at most microsecond precision.")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise OptionDomainError("TIME_INVALID", "Invalid UTC date/time.") from exc


def utc_string(value: datetime) -> str:
    require(value.tzinfo is not None, "TIME_INVALID", "Naive datetime is not permitted.")
    value = value.astimezone(timezone.utc)
    text = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        text += "." + f"{value.microsecond:06d}".rstrip("0")
    return text + "Z"


def assert_json_domain(value: Any) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            require(type(key) is str, "SPEC_INVALID", "JSON object keys must be strings.")
            assert_json_domain(child)
    elif isinstance(value, list):
        for child in value:
            assert_json_domain(child)
    elif type(value) is int:
        require(abs(value) <= 2**53 - 1, "SPEC_INVALID", "Integer exceeds interoperable JSON range.")
    elif value is not None and type(value) not in (str, bool):
        raise OptionDomainError("SPEC_INVALID", "Floats and non-JSON values are forbidden; use decimal strings.")


def canonical_bytes(value: Any) -> bytes:
    assert_json_domain(value)
    try:
        return rfc8785.dumps(value)
    except (ValueError, UnicodeError) as exc:
        raise OptionDomainError("SPEC_INVALID", "Value is not valid canonical JSON.") from exc


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def strict_json_loads(value: str | bytes) -> Any:
    def pairs(items):
        result = {}
        for key, child in items:
            require(key not in result, "SPEC_INVALID", "Duplicate JSON key: " + key)
            result[key] = child
        return result

    def invalid_number(_):
        raise OptionDomainError("SPEC_INVALID", "JSON floating-point numbers are forbidden.")

    try:
        result = json.loads(value, object_pairs_hook=pairs, parse_float=invalid_number,
                            parse_constant=invalid_number)
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise OptionDomainError("SPEC_INVALID", "Malformed JSON.") from exc
    canonical_bytes(result)
    return result
