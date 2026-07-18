"""Shared candle aggregation helpers for market data pipelines.

This module now also exposes lightweight utilities for promoting one-minute
bars to higher intervals.  The entry point :func:`aggregate_bars` accepts an
ordered sequence of minute bars together with an interval specification and
returns closed buckets alongside an optional partial bucket snapshot that can
be stored between calls.  The aggregation helper accepts the compact interval
tokens described in :data:`SUPPORTED_INTERVAL_TOKENS` (e.g. ``"1m"``,
``"5m"``, ``"1h"``, ``"1d"``) and understands common aliases such as the
``"bar_"`` prefix or ``"1 minute"`` strings.

Partial buckets are preserved by default so that streaming publishers can
resume aggregation without data loss.  Calling :func:`aggregate_bars` with the
``close_partial=True`` flag or :meth:`MinuteBarAggregator.flush` will close the
current bucket even if it does not contain all expected one-minute samples; in
that case the returned payload marks the bucket as partial via the
``"is_partial"`` and ``"sample_count"`` fields.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from typing import Any, Callable, Iterable, Iterator, Mapping, MutableMapping, Sequence

try:
    from datetime import UTC
except ImportError:  # Python < 3.11
    from datetime import timezone

    UTC = timezone.utc

__all__ = [
    "ensure_utc_datetime",
    "floor_timestamp",
    "start_bucket",
    "merge_partial_bucket",
    "finalise_bucket",
    "accumulate_ohlcv",
    "aggregate_records",
    "IntervalSpec",
    "SUPPORTED_INTERVAL_TOKENS",
    "normalize_interval_token",
    "MinuteBarAggregator",
    "aggregate_bars",
]


def ensure_utc_datetime(value: datetime | None) -> datetime | None:
    """Return *value* normalised to UTC preserving ``None`` values."""

    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def floor_timestamp(value: datetime, interval: timedelta | int | float) -> datetime:
    """Floor *value* to the nearest ``interval`` aligned bucket."""

    seconds = _interval_to_seconds(interval)
    if seconds <= 0:
        raise ValueError("interval must be greater than zero seconds")
    moment = ensure_utc_datetime(value)
    assert moment is not None  # help mypy
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    total_seconds = int((moment - epoch).total_seconds())
    bucket = total_seconds - (total_seconds % seconds)
    return epoch + timedelta(seconds=bucket)


def start_bucket(
    *,
    start: datetime,
    interval: timedelta,
    open_price: float,
    high_price: float,
    low_price: float,
    close_price: float,
    volume: float,
    symbol: str | None = None,
    interval_label: str | None = None,
    last_timestamp: datetime | None = None,
    is_closed: bool = False,
) -> MutableMapping[str, Any]:
    """Create a new mutable candle bucket."""

    bucket_start = ensure_utc_datetime(start)
    assert bucket_start is not None
    bucket: MutableMapping[str, Any] = {
        "start": bucket_start,
        "end": bucket_start + interval,
        "open": float(open_price),
        "high": float(high_price),
        "low": float(low_price),
        "close": float(close_price),
        "volume": float(volume),
        "is_closed": bool(is_closed),
        "last_timestamp": ensure_utc_datetime(last_timestamp) or bucket_start,
    }
    if symbol is not None:
        bucket["symbol"] = symbol
    if interval_label is not None:
        bucket["interval"] = interval_label
    return bucket


def merge_partial_bucket(
    bucket: MutableMapping[str, Any],
    *,
    high_price: float,
    low_price: float,
    close_price: float,
    volume: float,
    timestamp: datetime | None = None,
) -> MutableMapping[str, Any]:
    """Merge partial OHLCV data into an in-flight bucket."""

    bucket["high"] = max(float(bucket.get("high", high_price)), float(high_price))
    bucket["low"] = min(float(bucket.get("low", low_price)), float(low_price))
    bucket["close"] = float(close_price)
    bucket["volume"] = float(bucket.get("volume", 0.0)) + float(volume)
    if timestamp is not None:
        bucket["last_timestamp"] = ensure_utc_datetime(timestamp)
    return bucket


def finalise_bucket(
    bucket: Mapping[str, Any],
    *,
    interval: timedelta,
    symbol: str | None = None,
    interval_label: str | None = None,
    start: datetime | None = None,
    mark_closed: bool = True,
) -> MutableMapping[str, Any]:
    """Return a closed candle payload derived from *bucket*."""

    bucket_start = ensure_utc_datetime(start) or ensure_utc_datetime(
        bucket.get("start")
    )
    if bucket_start is None:
        raise ValueError("bucket must define a start timestamp")
    closed: MutableMapping[str, Any] = dict(bucket)
    closed["start"] = bucket_start
    closed["end"] = bucket_start + interval
    if symbol is not None:
        closed["symbol"] = symbol
    if interval_label is not None:
        closed["interval"] = interval_label
    if mark_closed:
        closed["is_closed"] = True
    closed.pop("last_timestamp", None)
    return closed


def accumulate_ohlcv(
    records: Sequence[Mapping[str, Any]],
    *,
    open_key: str = "open",
    high_key: str = "high",
    low_key: str = "low",
    close_key: str = "close",
    volume_key: str = "volume",
) -> tuple[float, float, float, float, float]:
    """Return aggregated OHLCV values for an ordered *records* sequence."""

    if not records:
        raise ValueError("records must not be empty")
    open_price = _coerce_optional_float(records[0].get(open_key))
    close_price = _coerce_optional_float(records[-1].get(close_key))
    if open_price is None:
        open_price = close_price if close_price is not None else 0.0
    if close_price is None:
        close_price = open_price
    highs = [
        _coerce_optional_float(record.get(high_key))
        for record in records
        if record is not None
    ]
    lows = [
        _coerce_optional_float(record.get(low_key))
        for record in records
        if record is not None
    ]
    high_price = max(
        [value for value in highs if value is not None] or [open_price, close_price]
    )
    low_price = min(
        [value for value in lows if value is not None] or [open_price, close_price]
    )
    volume = sum(
        _coerce_float(record.get(volume_key), default=0.0) for record in records
    )
    return (
        float(open_price),
        float(high_price),
        float(low_price),
        float(close_price),
        float(volume),
    )


def aggregate_records(
    records: Sequence[Mapping[str, Any]],
    *,
    symbol: str | None,
    interval: timedelta,
    timestamp_getter: Callable[[Mapping[str, Any]], datetime | None],
    start: datetime | None = None,
    end: datetime | None = None,
) -> list[MutableMapping[str, Any]]:
    """Aggregate *records* into closed buckets ordered by start time."""

    interval_seconds = interval.total_seconds()
    if interval_seconds <= 0:
        raise ValueError("interval must be greater than zero seconds")
    start_utc = ensure_utc_datetime(start)
    end_utc = ensure_utc_datetime(end)
    ordered: list[tuple[datetime, Mapping[str, Any]]] = []
    for record in records:
        timestamp = timestamp_getter(record)
        if timestamp is None:
            continue
        moment = ensure_utc_datetime(timestamp)
        if moment is None:
            continue
        if start_utc and moment < start_utc:
            continue
        if end_utc and moment > end_utc:
            continue
        ordered.append((moment, record))
    ordered.sort(key=lambda item: item[0])

    buckets: dict[datetime, MutableMapping[str, Any]] = {}
    for moment, record in ordered:
        bucket_start = floor_timestamp(moment, interval)
        open_price = _coerce_optional_float(record.get("open"))
        close_price = _coerce_optional_float(record.get("close"))
        if open_price is None:
            open_price = close_price if close_price is not None else 0.0
        if close_price is None:
            close_price = open_price
        high_price = _coerce_optional_float(record.get("high"))
        if high_price is None:
            high_price = max(open_price, close_price)
        low_price = _coerce_optional_float(record.get("low"))
        if low_price is None:
            low_price = min(open_price, close_price)
        volume = _coerce_float(record.get("volume"), default=0.0)
        bucket = buckets.get(bucket_start)
        if bucket is None:
            bucket = start_bucket(
                start=bucket_start,
                interval=interval,
                open_price=open_price,
                high_price=high_price,
                low_price=low_price,
                close_price=close_price,
                volume=volume,
                symbol=symbol,
                last_timestamp=moment,
            )
            buckets[bucket_start] = bucket
        else:
            merge_partial_bucket(
                bucket,
                high_price=high_price,
                low_price=low_price,
                close_price=close_price,
                volume=volume,
                timestamp=moment,
            )

    return [
        finalise_bucket(bucket, interval=interval, symbol=symbol, start=start_dt)
        for start_dt, bucket in sorted(buckets.items())
    ]


def _interval_to_seconds(interval: timedelta | int | float) -> int:
    if isinstance(interval, timedelta):
        return int(interval.total_seconds())
    return int(interval)


def _coerce_float(value: Any, *, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _coerce_optional_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


_INTERVAL_ALIAS_PATTERN = re.compile(r"^(\d+)([smhd]|mo|y)$", re.IGNORECASE)


def normalize_interval_token(value: str | None) -> str | None:
    """Return a normalised compact interval token (e.g. ``"5m"``).

    The helper understands strings such as ``"bar_1m"``, ``"1 minute"`` or
    ``"4 Hours"`` and converts them into the compact ``"<value><unit>`` form
    where ``unit`` is one of ``s`` (seconds), ``m`` (minutes), ``h`` (hours),
    ``d`` (days), ``mo`` (months) or ``y`` (years). Invalid inputs yield ``None``.
    """

    if not value:
        return None
    text = value.strip().lower()
    if not text:
        return None
    if text.startswith("bar_"):
        text = text[4:]
    text = text.replace(" ", "")
    # Special handling for "1M" (month) if it was case-sensitive, but we lower() above.
    # However, user input might be "1M" which usually means Month vs "1m" Minute.
    # Since we lower(), "1m" and "1M" become "1m". We need to check original value for case sensitivity if we want to distinguish.
    # BUT, IB API uses "1m" for minute and "1m" for month? No.
    # Let's rely on explicit suffixes for month/year in alias replacement.
    # If the user passed "1M", we might want to map it to month if we can.
    # But usually "1m" is minute. Let's assume standard suffixes.
    
    # Handle explicit "M" for month if provided in the raw input before lower()
    raw_value = value.strip()
    if raw_value.endswith("M") and raw_value[:-1].isdigit():
         # Map "1M" -> "1mo"
         text = f"{raw_value[:-1]}mo"
    elif raw_value.endswith("y") and raw_value[:-1].isdigit():
         text = f"{raw_value[:-1]}y"

    replacements = (
        ("seconds", "s"),
        ("second", "s"),
        ("secs", "s"),
        ("sec", "s"),
        ("minutes", "m"),
        ("minute", "m"),
        ("mins", "m"),
        ("min", "m"),
        ("hours", "h"),
        ("hour", "h"),
        ("hrs", "h"),
        ("hr", "h"),
        ("days", "d"),
        ("day", "d"),
        ("months", "mo"),
        ("month", "mo"),
        ("mon", "mo"),
        ("mo", "mo"),
        ("years", "y"),
        ("year", "y"),
        ("yr", "y"),
    )
    for suffix, replacement in replacements:
        if text.endswith(suffix):
            text = f"{text[:-len(suffix)]}{replacement}"
            break
    
    match = _INTERVAL_ALIAS_PATTERN.match(text)
    if not match:
        return None
    value_text, unit = match.groups()
    try:
        quantity = int(value_text)
    except ValueError:
        return None
    if quantity <= 0:
        return None
    return f"{quantity}{unit.lower()}"


_SUPPORTED_INTERVAL_BASES: tuple[tuple[int, str], ...] = (
    (60, "m"),
    (3600, "h"),
    (86400, "d"),
    (2592000, "mo"),  # Approx 30 days
    (31536000, "y"),  # Approx 365 days
)

SUPPORTED_INTERVAL_TOKENS: frozenset[str] = frozenset(
    {
        *(f"{value}m" for value in (1, 2, 3, 4, 5, 10, 15, 20, 30, 45)),
        *(f"{value}h" for value in (1, 2, 4, 6, 8, 12)),
        "1d",
        "1mo",
        "1y",
    }
)


@dataclass(frozen=True)
class IntervalSpec:
    """Representation of an aggregation interval."""

    token: str
    duration: timedelta
    source_seconds: int = 60

    @property
    def seconds(self) -> int:
        return int(self.duration.total_seconds())

    @property
    def expected_samples(self) -> int:
        return max(1, self.seconds // max(self.source_seconds, 1))


def _format_interval_token(seconds: int) -> str:
    if seconds % 86400 == 0:
        return f"{seconds // 86400}d"
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _resolve_interval_seconds(value: str | timedelta | int | float | IntervalSpec) -> tuple[int, str]:
    if isinstance(value, IntervalSpec):
        return value.seconds, value.token
    if isinstance(value, timedelta):
        seconds = int(value.total_seconds())
        return seconds, _format_interval_token(seconds)
    if isinstance(value, (int, float)):
        seconds = int(value)
        return seconds, _format_interval_token(seconds)
    normalized = normalize_interval_token(value)
    if not normalized:
        raise ValueError(f"Unsupported interval token: {value!r}")
    match = _INTERVAL_ALIAS_PATTERN.match(normalized)
    if not match:
        raise ValueError(f"Unsupported interval token: {value!r}")
    quantity = int(match.group(1))
    unit = match.group(2).lower()
    unit_seconds = {"s": 1, "m": 60, "h": 3600, "d": 86400, "mo": 2592000, "y": 31536000}[unit]
    seconds = quantity * unit_seconds
    return seconds, normalized


def resolve_interval_spec(
    value: str | timedelta | int | float | IntervalSpec,
    *,
    source_seconds: int = 60,
) -> IntervalSpec:
    """Normalise an interval specification for aggregation purposes."""

    seconds, token = _resolve_interval_seconds(value)
    if seconds <= 0:
        raise ValueError("interval must be greater than zero seconds")
    if source_seconds <= 0:
        raise ValueError("source_seconds must be greater than zero")
    return IntervalSpec(token=token, duration=timedelta(seconds=seconds), source_seconds=source_seconds)


class MinuteBarAggregator:
    """Aggregate ordered one-minute bars into higher-interval buckets."""

    def __init__(
        self,
        target_interval: str | timedelta | int | float | IntervalSpec,
        *,
        symbol: str | None = None,
        interval_label: str | None = None,
        source_interval_seconds: int = 60,
        state: Mapping[str, Any] | None = None,
    ) -> None:
        spec = resolve_interval_spec(target_interval, source_seconds=source_interval_seconds)
        if spec.seconds % source_interval_seconds != 0:
            raise ValueError("target interval must be a multiple of the source interval")
        self._spec = spec
        self.symbol = symbol
        self.interval_label = interval_label or spec.token
        self._bucket_start: datetime | None = None
        self._bucket: MutableMapping[str, Any] | None = None
        self._sample_count = 0
        self._source_interval = timedelta(seconds=source_interval_seconds)
        if state:
            self.load_state(state)

    # ------------------------------------------------------------------
    @property
    def interval(self) -> timedelta:
        return self._spec.duration

    @property
    def interval_token(self) -> str:
        return self._spec.token

    @property
    def expected_samples(self) -> int:
        return self._spec.expected_samples

    # ------------------------------------------------------------------
    def reset(self) -> None:
        """Clear the in-flight bucket without altering configuration."""

        self._bucket_start = None
        self._bucket = None
        self._sample_count = 0

    # ------------------------------------------------------------------
    def load_state(self, state: Mapping[str, Any]) -> None:
        """Restore aggregation state from :meth:`snapshot` output."""

        start = ensure_utc_datetime(state.get("start"))
        if start is None:
            raise ValueError("state must include a start timestamp")
        open_price = _coerce_float(state.get("open"), default=0.0)
        high_price = _coerce_float(state.get("high"), default=open_price)
        low_price = _coerce_float(state.get("low"), default=open_price)
        close_price = _coerce_float(state.get("close"), default=open_price)
        volume = _coerce_float(state.get("volume"), default=0.0)
        last_timestamp = ensure_utc_datetime(state.get("last_timestamp"))
        sample_count = int(state.get("sample_count") or state.get("count") or 0)
        if sample_count <= 0:
            sample_count = 1
        self._bucket_start = start
        self._bucket = start_bucket(
            start=start,
            interval=self.interval,
            open_price=open_price,
            high_price=high_price,
            low_price=low_price,
            close_price=close_price,
            volume=volume,
            symbol=self.symbol,
            interval_label=self.interval_label,
            last_timestamp=last_timestamp,
        )
        self._sample_count = sample_count

    # ------------------------------------------------------------------
    def snapshot(self) -> Mapping[str, Any] | None:
        """Return a partial bucket snapshot suitable for persistence."""

        if self._bucket is None or self._bucket_start is None:
            return None
        partial = dict(self._bucket)
        partial["start"] = self._bucket_start
        partial["end"] = self._bucket_start + self.interval
        partial["interval"] = self.interval_label
        if self.symbol is not None:
            partial["symbol"] = self.symbol
        partial["is_closed"] = False
        partial["sample_count"] = self._sample_count
        partial["expected_samples"] = self.expected_samples
        partial["is_partial"] = True
        return partial

    # ------------------------------------------------------------------
    def push(
        self,
        record: Mapping[str, Any],
        *,
        close_hint: bool = True,
    ) -> list[MutableMapping[str, Any]]:
        """Consume a single one-minute bar and return closed buckets."""

        normalized = self._normalise_record(record)
        if normalized is None:
            return []
        timestamp = normalized["timestamp"]
        bucket_start = floor_timestamp(timestamp, self.interval)
        # Fix: Do not shift bucket back if timestamp matches start.
        # This was causing start-time based bars (e.g. 10:00) to be assigned to previous bucket (09:45).
        # if timestamp == bucket_start:
        #    bucket_start = bucket_start - self.interval
        if self._bucket_start is not None and bucket_start < self._bucket_start:
            return []

        closed: list[MutableMapping[str, Any]] = []
        if self._bucket_start is not None and bucket_start > self._bucket_start:
            closed.append(self._close_bucket(forced=True))

        if self._bucket is None or bucket_start != self._bucket_start:
            self._start_bucket(bucket_start, normalized)
        else:
            self._merge_bucket(normalized)

        should_close = close_hint and (
            self._sample_count >= self.expected_samples
            or timestamp >= self._bucket_start + self.interval - self._source_interval
        )
        if should_close:
            closed.append(self._close_bucket())
        return closed

    # ------------------------------------------------------------------
    def flush(self, *, close_partial: bool = False) -> list[MutableMapping[str, Any]]:
        """Close and return the in-flight bucket if one exists."""

        if self._bucket is None:
            return []
        if self._sample_count >= self.expected_samples or close_partial:
            return [self._close_bucket(forced=close_partial and self._sample_count < self.expected_samples)]
        return []

    # ------------------------------------------------------------------
    def _start_bucket(self, start: datetime, normalized: Mapping[str, Any]) -> None:
        self._bucket_start = start
        self._sample_count = 1
        self._bucket = start_bucket(
            start=start,
            interval=self.interval,
            open_price=normalized["open"],
            high_price=normalized["high"],
            low_price=normalized["low"],
            close_price=normalized["close"],
            volume=normalized["volume"],
            symbol=self.symbol,
            interval_label=self.interval_label,
            last_timestamp=normalized["timestamp"],
        )

    # ------------------------------------------------------------------
    def _merge_bucket(self, normalized: Mapping[str, Any]) -> None:
        if self._bucket is None:
            return
        merge_partial_bucket(
            self._bucket,
            high_price=normalized["high"],
            low_price=normalized["low"],
            close_price=normalized["close"],
            volume=normalized["volume"],
            timestamp=normalized["timestamp"],
        )
        self._sample_count += 1

    # ------------------------------------------------------------------
    def _close_bucket(self, *, forced: bool = False) -> MutableMapping[str, Any]:
        if self._bucket is None or self._bucket_start is None:
            raise RuntimeError("no bucket to close")
        closed = finalise_bucket(
            self._bucket,
            interval=self.interval,
            symbol=self.symbol,
            interval_label=self.interval_label,
            start=self._bucket_start,
            mark_closed=True,
        )
        closed["sample_count"] = self._sample_count
        closed["expected_samples"] = self.expected_samples
        closed["is_partial"] = forced or self._sample_count < self.expected_samples
        self.reset()
        return closed

    # ------------------------------------------------------------------
    @staticmethod
    def _normalise_record(record: Mapping[str, Any]) -> dict[str, Any] | None:
        timestamp_value = (
            record.get("start")
            or record.get("open_time")
            or record.get("end")
            or record.get("close_time")
            or record.get("timestamp")
            or record.get("time")
        )
        timestamp = ensure_utc_datetime(_coerce_timestamp(timestamp_value))
        if timestamp is None:
            return None
        open_price = _coerce_optional_float(record.get("open"))
        close_price = _coerce_optional_float(record.get("close"))
        if open_price is None and close_price is None:
            return None
        if open_price is None:
            open_price = close_price or 0.0
        if close_price is None:
            close_price = open_price
        high_price = _coerce_optional_float(record.get("high"))
        if high_price is None:
            high_price = max(open_price, close_price)
        low_price = _coerce_optional_float(record.get("low"))
        if low_price is None:
            low_price = min(open_price, close_price)
        volume = _coerce_float(record.get("volume"), default=0.0)
        return {
            "timestamp": timestamp,
            "open": float(open_price),
            "high": float(high_price),
            "low": float(low_price),
            "close": float(close_price),
            "volume": float(volume),
        }


def _coerce_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            try:
                return datetime.fromtimestamp(float(text), tz=UTC)
            except ValueError:
                return None
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=UTC)
    except (TypeError, ValueError):
        return None


@dataclass
class AggregationResult:
    """Result returned by :func:`aggregate_bars`."""

    closed: list[MutableMapping[str, Any]]
    partial: Mapping[str, Any] | None

    def __iter__(self) -> Iterator[MutableMapping[str, Any]]:
        return iter(self.closed)


def aggregate_bars(
    minute_bars: Iterable[Mapping[str, Any]],
    target_interval: str | timedelta | int | float | IntervalSpec,
    *,
    symbol: str | None = None,
    interval_label: str | None = None,
    previous_state: Mapping[str, Any] | None = None,
    close_partial: bool = False,
    source_interval_seconds: int = 60,
) -> AggregationResult:
    """Aggregate ``minute_bars`` into the requested interval.

    Parameters
    ----------
    minute_bars:
        Ordered sequence of one-minute bar payloads.  Each bar must expose the
        canonical OHLCV keys and a timestamp-like field (``timestamp`` or
        ``start``).
    target_interval:
        Target interval as a compact token, :class:`datetime.timedelta`, number
        of seconds or :class:`IntervalSpec`.
    previous_state:
        Optional snapshot returned from a previous aggregation run.  When
        supplied, aggregation resumes from this partial bucket.
    close_partial:
        When ``True`` the currently open bucket is forced closed even if it is
        missing samples.  The resulting payload is marked as partial via the
        ``"is_partial"`` flag.
    """

    aggregator = MinuteBarAggregator(
        target_interval,
        symbol=symbol,
        interval_label=interval_label,
        source_interval_seconds=source_interval_seconds,
        state=previous_state,
    )
    closed: list[MutableMapping[str, Any]] = []
    for record in minute_bars:
        closed.extend(aggregator.push(record))
    if close_partial:
        closed.extend(aggregator.flush(close_partial=True))
        partial = None
    else:
        partial = aggregator.snapshot()
    return AggregationResult(closed=closed, partial=partial)
