"""Shared Redis history bar cache helpers."""

from __future__ import annotations

import re
from copy import deepcopy
from functools import lru_cache
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.serialization import deserialize_message

_BAR_KEY_PREFIX = "market:history_cache:bars"
_DEFAULT_SLIDING_TTL_SECONDS = 24 * 60 * 60
_TIMEFRAME_ALIAS_PATTERN = re.compile(
    r"^\s*(?:bar_)?(?P<value>\d+)\s*(?P<unit>[a-zA-Z]+)\s*$"
)


def normalize_history_cache_timeframe(value: str | None) -> str | None:
    if value is None:
        return None
    token = value.strip()
    if not token:
        return None
    if token.lower().startswith("bar_"):
        token = token[4:].strip()
    match = _TIMEFRAME_ALIAS_PATTERN.match(token)
    if not match:
        return None
    unit_token = match.group("unit")
    if unit_token == "M":
        unit = "mo"
    else:
        unit = {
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
        }.get(unit_token.lower())
    if unit is None:
        return None
    return f"bar_{match.group('value')}{unit}"


def history_cache_target_key(symbol: str, timeframe: str) -> str:
    return f"{symbol.strip().upper()}:{timeframe.strip().lower()}"


def history_cache_bar_key(symbol: str, timeframe: str) -> str:
    normalized_timeframe = normalize_history_cache_timeframe(timeframe) or timeframe
    return f"{_BAR_KEY_PREFIX}:{history_cache_target_key(symbol, normalized_timeframe)}"


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _normalise_bar(record: Mapping[str, Any], *, symbol: str) -> dict[str, Any] | None:
    timestamp = _parse_timestamp(record.get("timestamp") or record.get("time"))
    if timestamp is None:
        return None
    try:
        normalised = {
            "symbol": str(record.get("symbol") or symbol).strip().upper(),
            "timestamp": timestamp.isoformat(),
            "time": timestamp.isoformat(),
            "open": float(record.get("open")),
            "high": float(record.get("high")),
            "low": float(record.get("low")),
            "close": float(record.get("close")),
            "volume": float(record.get("volume") or 0.0),
        }
        for key in ("start", "end", "timeframe", "interval", "is_closed"):
            if key in record:
                normalised[key] = record[key]
        return normalised
    except (TypeError, ValueError):
        return None


@lru_cache(maxsize=131_072)
def _decode_cached_history_bar(payload: str | bytes, symbol: str, decoder):
    """Reuse only byte-identical evidence; corrections always have a new key.

    The bounded cache saves repeated JSON/date parsing of large session-time
    windows. Redis is still read on every source-triggered request; no snapshot
    freshness, source ordering or historical coverage check is skipped.
    """
    decoded = decoder(payload)
    normalised = _normalise_bar(decoded, symbol=symbol) if isinstance(decoded, Mapping) else None
    return normalised, _parse_timestamp(normalised['timestamp']) if normalised is not None else None


class RedisHistoryBarCache:
    """Read historical bars written by the market-data history cache."""

    def __init__(
        self,
        redis_manager: RedisClientManager | None,
        *,
        ttl_seconds: int = _DEFAULT_SLIDING_TTL_SECONDS,
    ) -> None:
        self._redis_manager = redis_manager
        # History bars use one platform-wide sliding retention policy. Keep the
        # argument for API compatibility, but do not let individual consumers
        # silently extend the shared cache beyond 24 hours.
        del ttl_seconds
        self._ttl_seconds = _DEFAULT_SLIDING_TTL_SECONDS

    async def read_bars(
        self,
        *,
        symbol: str,
        timeframe: str,
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        if self._redis_manager is None:
            return []
        normalized_symbol = symbol.strip().upper()
        normalized_timeframe = normalize_history_cache_timeframe(timeframe)
        if not normalized_symbol or normalized_timeframe is None:
            return []
        client = await self._redis_manager.get_client()

        key = history_cache_bar_key(normalized_symbol, normalized_timeframe)
        slice_start = -max(1, int(limit)) if limit is not None and int(limit) > 0 else 0
        payloads = await client.lrange(key, slice_start, -1)
        start_utc = _parse_timestamp(start) if start is not None else None
        end_utc = _parse_timestamp(end) if end is not None else None
        bars: list[dict[str, Any]] = []
        for payload in payloads or []:
            try:
                if isinstance(payload, (str, bytes)):
                    normalised, timestamp = _decode_cached_history_bar(
                        payload, normalized_symbol, deserialize_message,
                    )
                    # Callers own their flat OHLC/clock record. Never expose
                    # the cached dictionary to runtime annotation/mutation.
                    normalised = dict(normalised) if normalised is not None else None
                    if normalised is not None:
                        for field in ('start', 'end', 'timeframe', 'interval', 'is_closed'):
                            if type(normalised.get(field)) in (dict, list):
                                normalised[field] = deepcopy(normalised[field])
                else:
                    decoded = deserialize_message(payload)
                    normalised = _normalise_bar(decoded, symbol=normalized_symbol) if isinstance(decoded, Mapping) else None
                    timestamp = _parse_timestamp(normalised["timestamp"]) if normalised is not None else None
            except Exception:
                continue
            if normalised is None:
                continue
            if timestamp is None:
                continue
            if start_utc is not None and timestamp < start_utc:
                continue
            if end_utc is not None and timestamp > end_utc:
                continue
            bars.append(normalised)
        bars.sort(key=lambda item: item["timestamp"])
        if limit is not None and int(limit) > 0:
            return bars[-int(limit) :]
        return bars

    async def read_summary(self, *, symbol: str, timeframe: str) -> dict[str, Any]:
        """Read cache size and endpoints without transferring every historical bar."""
        empty = {"count": 0, "firstBarAt": None, "lastBarAt": None}
        if self._redis_manager is None:
            return empty
        normalized_symbol = symbol.strip().upper()
        normalized_timeframe = normalize_history_cache_timeframe(timeframe)
        if not normalized_symbol or normalized_timeframe is None:
            return empty
        client = await self._redis_manager.get_client()
        key = history_cache_bar_key(normalized_symbol, normalized_timeframe)
        count = int(await client.llen(key))
        if count <= 0:
            return empty
        first, last = await client.lrange(key, 0, 0), await client.lrange(key, -1, -1)

        def record(payloads: Any) -> dict[str, Any] | None:
            if not payloads:
                return None
            try:
                decoded = deserialize_message(payloads[0])
            except Exception:
                return None
            if not isinstance(decoded, Mapping):
                return None
            return _normalise_bar(decoded, symbol=normalized_symbol)

        def timestamp(bar: Mapping[str, Any] | None) -> str | None:
            if bar is None:
                return None
            effective_time = _parse_timestamp(bar.get("end") or bar["timestamp"])
            return effective_time.isoformat() if effective_time is not None else None

        first_bar, last_bar = record(first), record(last)
        return {
            "count": count,
            "firstBarAt": timestamp(first_bar),
            "lastBarAt": timestamp(last_bar),
            # Preserve boundary provenance. A raw timestamp is a bar-open
            # label; an explicit end is a close. Consumers must not guess
            # which kind the legacy lastBarAt field happened to contain.
            "lastBar": last_bar,
        }
