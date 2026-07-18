"""Input normalization for shared Monte Carlo analysis."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .schemas import MonteCarloInputSet


def stable_input_hash(input_set: MonteCarloInputSet) -> str:
    payload = input_set.model_dump(mode="json", by_alias=True, exclude_none=True)
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def coerce_float(value: Any, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed == parsed else default
