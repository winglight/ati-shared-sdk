"""Canonical bar timeframe parsing shared by API consumers."""
import re

_TIMEFRAME_ALIAS_PATTERN = re.compile(r"^\s*(?:bar_)?(?P<value>\d+)\s*(?P<unit>[a-zA-Z]+)\s*$")

def coerce_supported_bar_timeframe(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return normalise_bar_timeframe(value)
    except ValueError:
        return None

def normalise_bar_timeframe(value: str | None) -> str:
    if value is None:
        raise ValueError("timeframe must be provided")
    value = value.strip()
    from ati_shared_sdk.common.workflow_timeframes import normalize_workflow_timeframe_token

    canonical = normalize_workflow_timeframe_token(value)
    if canonical is not None:
        return f"bar_{canonical}"
    if not value:
        raise ValueError("timeframe must be a non-empty string")
    if value.lower().startswith("bar_"):
        value = value[4:].strip()

    match = _TIMEFRAME_ALIAS_PATTERN.match(value)
    if not match:
        raise ValueError(f"Unsupported timeframe format: {value}")

    unit_token = match.group("unit")
    if unit_token == "M":
        unit = "mo"
    else:
        unit_alias = unit_token.lower()
        unit_map = {
            "s": "s",
            "sec": "s",
            "secs": "s",
            "second": "s",
            "seconds": "s",
            "m": "m",
            "min": "m",
            "mins": "m",
            "minute": "m",
            "minutes": "m",
            "h": "h",
            "hr": "h",
            "hrs": "h",
            "hour": "h",
            "hours": "h",
            "d": "d",
            "day": "d",
            "days": "d",
            "w": "w",
            "week": "w",
            "weeks": "w",
            "mo": "mo",
            "mon": "mo",
            "month": "mo",
            "months": "mo",
            "y": "y",
            "yr": "y",
            "year": "y",
            "years": "y",
        }
        unit = unit_map.get(unit_alias)
        if unit is None:
            raise ValueError(f"Unsupported timeframe unit: {unit_alias}")

    numeric = int(match.group("value"))
    if numeric <= 0:
        raise ValueError("timeframe must be positive")
    return f"bar_{numeric}{unit}"

