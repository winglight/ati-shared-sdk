"""Internal streaming equivalent of runner canonical JSON, not external evidence.

The public artifact continues to contain only its original layer hash/count.
No caller-supplied hash or unvalidated JSON is accepted by the constructor.
"""

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel

from .schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    canonical_decimal_string,
    canonical_utc_timestamp,
)


@dataclass(frozen=True, init=False)
class StreamedRuntimeParityPayload:
    content_hash: str
    item_count: int

    def __init__(self, value):
        digest = hashlib.sha256()
        for chunk in _canonical_chunks(value):
            digest.update(chunk.encode("utf-8"))
        object.__setattr__(self, "content_hash", digest.hexdigest())
        # This matches build_runtime_parity_artifact after parity normalization:
        # every non-text Sequence becomes a list, BaseModel a mapping.
        normalized = (
            value.model_dump(mode="json", by_alias=True, exclude_none=True)
            if isinstance(value, BaseModel)
            else value
        )
        count = (
            len({str(key) for key in normalized})
            if isinstance(normalized, Mapping)
            else len(normalized)
            if isinstance(normalized, Sequence)
            and not isinstance(normalized, (str, bytes, bytearray))
            else 1
        )
        object.__setattr__(self, "item_count", count)


def _canonical_chunks(value):
    if isinstance(value, BaseModel):
        yield from _canonical_chunks(
            value.model_dump(mode="json", by_alias=True, exclude_none=True)
        )
        return
    if isinstance(value, Mapping):
        # Preserve the legacy conversion's string-key collision behavior.
        fields = {}
        for key, item in sorted(value.items(), key=lambda p: str(p[0])):
            key = str(key)
            if key in fields:
                # Legacy normalization validates each value even when a later
                # stringified key overwrites it. Consume without retaining JSON.
                for _ in _canonical_chunks(fields[key]):
                    pass
            fields[key] = item
        yield "{"
        for i, key in enumerate(sorted(fields)):
            if i:
                yield ","
            yield json.dumps(key, ensure_ascii=False)
            yield ":"
            yield from _canonical_chunks(fields[key])
        yield "}"
        return
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        yield "["
        for i, item in enumerate(value):
            if i:
                yield ","
            yield from _canonical_chunks(item)
        yield "]"
        return
    if isinstance(value, datetime):
        value = canonical_utc_timestamp(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise UnifiedRuntimeContractError("runner parity values must be finite")
        value = canonical_decimal_string(Decimal(str(value)))
    elif isinstance(value, Decimal):
        value = canonical_decimal_string(value)
    if value is None or isinstance(value, (str, int, bool)):
        yield json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
        return
    raise UnifiedRuntimeContractError(
        f"unsupported runner parity value: {type(value).__name__}"
    )
