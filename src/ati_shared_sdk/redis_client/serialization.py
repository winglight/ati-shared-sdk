"""Helper utilities to encode and decode Redis pub/sub messages."""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
import json
from pathlib import Path
from typing import Any, Mapping
from uuid import UUID


class MessageEncodingError(RuntimeError):
    """Raised when a message cannot be encoded into JSON."""


def _default_json_encoder(value: Any) -> Any:
    """Provide JSON fallbacks for common domain objects."""

    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return list(value)
    if is_dataclass(value):
        return asdict(value)
    if hasattr(value, "model_dump") and callable(value.model_dump):
        return value.model_dump()
    if hasattr(value, "dict") and callable(value.dict):
        return value.dict()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    raise TypeError(f"Object of type {value.__class__.__name__} is not JSON serializable")


def serialize_message(message: Mapping[str, Any]) -> str:
    """Serialize a message mapping into a JSON string."""

    try:
        return json.dumps(
            message,
            separators=(",", ":"),
            sort_keys=True,
            default=_default_json_encoder,
        )
    except (TypeError, ValueError) as exc:  # pragma: no cover - rarely triggered
        raise MessageEncodingError("Message is not JSON serializable") from exc


def deserialize_message(payload: Any) -> Any:
    """Decode the given payload into a Python object."""

    if isinstance(payload, bytes):
        payload = payload.decode("utf-8")
    if isinstance(payload, str):
        return json.loads(payload)
    return payload
