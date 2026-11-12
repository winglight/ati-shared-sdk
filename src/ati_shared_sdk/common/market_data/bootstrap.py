"""Utilities for bootstrapping market data subscriptions for internal services."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Collection, FrozenSet, Mapping, Sequence, TypeVar

import httpx

from ati_shared_sdk.common.market_data.api import (
    MarketDataRangeResponse,
    MarketDataServiceClient,
    MarketDataSubscriptionConfig,
    MarketDataServiceResponseError,
    MarketDataServiceUnavailable,
    MarketDataSubscriptionStartRequest,
    MarketDataSubscriptionStopRequest,
)

__all__ = [
    "MarketDataSubscriptionBootstrapper",
    "RetryPolicy",
    "SubscriptionEnsureResult",
    "SubscriptionReleaseResult",
]


@dataclass(slots=True, frozen=True)
class _SubscriptionKey:
    """Internal key used to deduplicate subscriptions per owner."""

    owner_id: str
    symbol: str
    timeframe: str | None


_T = TypeVar("_T")


class _CrossLoopAsyncLock:
    """Async context manager backed by a thread lock.

    ``asyncio.Lock`` instances are bound to the loop where they were created.
    Strategy runtime flows may invoke the bootstrapper from different loops,
    so we use a loop-agnostic lock and poll cooperatively.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()

    async def __aenter__(self) -> "_CrossLoopAsyncLock":
        while True:
            if self._lock.acquire(blocking=False):
                return self
            await asyncio.sleep(0.001)

    async def __aexit__(self, *_: object) -> None:
        self._lock.release()


_STREAM_FRIENDLY_NAMES: Mapping[str, str] = {
    "dom": "Depth of Market",
    "ticker": "Ticker Quotes",
    "latest_price": "Latest Price",
    "bar": "Bar Data",
}


def _normalise_stream_name(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in {"bar", "bars", "candle", "candles"}:
        return "bar"
    if text in {"dom", "depth", "order_book", "book"}:
        return "dom"
    if text in {"ticker", "tick", "ticks"}:
        return "ticker"
    if text in {"latest_price", "latest-price", "price", "quote", "quotes"}:
        return "latest_price"
    return None


def _normalise_streams(streams: Collection[str] | None) -> FrozenSet[str]:
    if not streams:
        return frozenset()
    normalised = {
        stream
        for stream in (_normalise_stream_name(value) for value in streams)
        if stream
    }
    return frozenset(normalised)


def _streams_from_flags(
    *,
    enable_dom: bool | None,
    enable_ticker: bool | None,
    enable_latest_price: bool | None,
    enable_bars: bool | None,
) -> FrozenSet[str]:
    streams: set[str] = set()
    if enable_dom:
        streams.add("dom")
    if enable_ticker:
        streams.add("ticker")
    if enable_latest_price:
        streams.add("latest_price")
    if enable_bars:
        streams.add("bar")
    return frozenset(streams)


def _clone_symbol_state(value: Any) -> Mapping[str, Any] | None:
    if value is None:
        return None
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return model_dump()
    if isinstance(value, Mapping):
        return dict(value)
    return {"value": value}


def _clone_subscribers(collection: Sequence[Any] | None) -> list[dict[str, Any]]:
    if not collection:
        return []
    cloned: list[dict[str, Any]] = []
    for entry in collection:
        if entry is None:
            continue
        payload: Mapping[str, Any] | None = None
        if isinstance(entry, Mapping):
            payload = entry
        else:
            model_dump = getattr(entry, "model_dump", None)
            if callable(model_dump):
                try:
                    dumped = model_dump(mode="python", exclude_unset=True)
                except TypeError:  # pragma: no cover - legacy pydantic signature
                    dumped = model_dump()
                if isinstance(dumped, Mapping):
                    payload = dumped
            if payload is None:
                owner_attr = getattr(entry, "owner_id", None)
                if owner_attr is None:
                    owner_attr = getattr(entry, "ownerId", None)
                source_attr = getattr(entry, "source", None)
                payload = {
                    "owner_id": owner_attr,
                    "source": source_attr,
                }

        owner_value = payload.get("owner_id") if payload else None
        if not owner_value and payload is not None:
            owner_value = payload.get("ownerId")
        source_value = payload.get("source") if payload else None

        owner_text = str(owner_value).strip() if owner_value is not None else ""
        source_text = str(source_value).strip() if source_value is not None else ""

        if not owner_text and not source_text:
            continue

        if not source_text:
            continue

        entry_payload: dict[str, Any] = dict(payload) if payload else {}
        if owner_text:
            entry_payload["owner_id"] = owner_text
        entry_payload["source"] = source_text
        cloned.append(entry_payload)
    return cloned


def _subscriber_source_present(
    subscribers: Sequence[Mapping[str, Any]] | None,
    *,
    target_source: str,
) -> bool:
    target = str(target_source).strip() if target_source is not None else ""
    if not target or not subscribers:
        return False
    for entry in subscribers:
        source = str(entry.get("source")).strip() if isinstance(entry, Mapping) and entry.get("source") is not None else ""
        if source == target:
            return True
    return False


def _record_source_present_for_streams(
    record: "_SubscriptionRecord",
    *,
    target_source: str,
    streams: FrozenSet[str],
) -> bool:
    if _subscriber_source_present(record.subscribers, target_source=target_source):
        return True
    stream_subscribers: list[Sequence[Mapping[str, Any]]] = []
    if "dom" in streams:
        stream_subscribers.append(record.dom_subscribers)
    if "ticker" in streams:
        stream_subscribers.append(record.ticker_subscribers)
    if "latest_price" in streams:
        stream_subscribers.append(record.latest_price_subscribers)
    if "bar" in streams:
        stream_subscribers.append(record.bar_subscribers)
    return all(
        _subscriber_source_present(subscribers, target_source=target_source)
        for subscribers in stream_subscribers
    )


def _resolve_enable_flag(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return bool(value)


def _clone_historical_bars(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, Collection) or isinstance(value, (str, bytes, bytearray)):
        return []
    bars: list[dict[str, Any]] = []
    for item in value:
        if isinstance(item, Mapping):
            bars.append(dict(item))
            continue
        model_dump = getattr(item, "model_dump", None)
        if callable(model_dump):
            try:
                payload = model_dump(mode="python")
            except TypeError:  # pragma: no cover - legacy pydantic signature
                payload = model_dump()
            if isinstance(payload, Mapping):
                bars.append(dict(payload))
    return bars


def _build_subscriber_entry(
    owner_id: str,
    timeframe: str | None,
    streams: Collection[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "owner_id": owner_id,
    }
    if streams:
        normalised_streams = {
            stream
            for stream in (_normalise_stream_name(value) for value in streams)
            if stream
        }
        if normalised_streams:
            entry["streams"] = sorted(normalised_streams)
    if timeframe:
        entry["timeframe"] = timeframe
    if metadata:
        normalised_metadata = {
            str(key): str(value)
            for key, value in metadata.items()
            if value is not None
        }
        if normalised_metadata:
            entry["metadata"] = normalised_metadata
    return entry


def _normalise_subscriber_entries(
    value: object,
    owner_id: str,
    timeframe: str | None,
    default_streams: FrozenSet[str],
    *,
    assign_default_streams: bool = True,
) -> list[dict[str, Any]]:
    if isinstance(value, (str, bytes)):
        return []
    if not isinstance(value, Collection):
        return []
    entries: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, Mapping):
            continue
        entry: dict[str, Any] = {}
        raw_owner = raw.get("owner_id") or raw.get("ownerId")
        owner_text = str(raw_owner).strip() if raw_owner is not None else ""
        if owner_text:
            entry["owner_id"] = owner_text
        raw_timeframe = raw.get("timeframe")
        timeframe_text = str(raw_timeframe).strip() if raw_timeframe else ""
        if timeframe_text:
            entry["timeframe"] = timeframe_text
        raw_streams = raw.get("streams")
        if raw_streams is not None:
            normalised_streams = _normalise_streams(
                raw_streams if isinstance(raw_streams, Collection) else [raw_streams]
            )
            if normalised_streams:
                entry["streams"] = sorted(normalised_streams)
        raw_metadata = raw.get("metadata")
        if isinstance(raw_metadata, Mapping):
            metadata_payload = {
                str(key): str(value)
                for key, value in raw_metadata.items()
                if value is not None
            }
            if metadata_payload:
                entry["metadata"] = metadata_payload
        for key, value in raw.items():
            if key in {"owner_id", "ownerId", "timeframe", "streams", "metadata"}:
                continue
            if value is None:
                continue
            entry[str(key)] = str(value)
        if "owner_id" not in entry and owner_id:
            entry["owner_id"] = owner_id
        if timeframe and "timeframe" not in entry:
            entry["timeframe"] = timeframe
        if assign_default_streams and "streams" not in entry:
            entry["streams"] = sorted(default_streams)
        entries.append(entry)
    return entries


def _append_unique_entry(
    entries: list[dict[str, Any]], candidate: dict[str, Any]
) -> None:
    for existing in entries:
        if existing == candidate:
            return
    entries.append(candidate)


def _compose_metadata_payload(
    owner_id: str,
    timeframe: str | None,
    streams: FrozenSet[str],
    metadata: Mapping[str, Any] | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"owner_id": owner_id}
    if timeframe:
        payload["timeframe"] = timeframe

    canonical_streams = {stream for stream in streams}
    stream_overrides: dict[str, dict[str, Any]] = {}
    subscribers: list[dict[str, Any]] = []
    per_stream_subscribers: dict[str, list[dict[str, Any]]] = {
        stream: [] for stream in canonical_streams
    }
    extra_metadata: dict[str, Any] = {}

    if metadata:
        for raw_key, value in metadata.items():
            if value is None:
                continue
            if raw_key == "subscribers":
                subscribers.extend(
                    _normalise_subscriber_entries(
                        value, owner_id, timeframe, streams
                    )
                )
                continue
            stream_key = _normalise_stream_name(raw_key)
            if stream_key in canonical_streams and isinstance(value, Mapping):
                stream_overrides[stream_key] = dict(value)
                raw_subscribers = value.get("subscribers")
                if raw_subscribers is not None:
                    per_stream_subscribers.setdefault(stream_key, []).extend(
                        _normalise_subscriber_entries(
                            raw_subscribers,
                            owner_id,
                            timeframe,
                            frozenset({stream_key}),
                            assign_default_streams=False,
                        )
                    )
                continue
            extra_metadata[str(raw_key)] = value

    if extra_metadata:
        for key, value in extra_metadata.items():
            key_text = str(key)
            if isinstance(value, Mapping):
                payload[key_text] = {
                    str(sub_key): (
                        list(sub_value)
                        if isinstance(sub_value, (list, tuple, set))
                        else (
                            dict(sub_value)
                            if isinstance(sub_value, Mapping)
                            else str(sub_value)
                        )
                    )
                    for sub_key, sub_value in value.items()
                    if sub_value is not None
                }
            elif isinstance(value, (list, tuple, set)):
                payload[key_text] = [item for item in value]
            else:
                payload[key_text] = str(value)

    default_metadata = {
        str(key): str(value)
        for key, value in extra_metadata.items()
        if value is not None and not isinstance(value, (Mapping, list, tuple, set))
    }
    default_entry = _build_subscriber_entry(
        owner_id,
        timeframe,
        streams,
        default_metadata if default_metadata else None,
    )
    _append_unique_entry(subscribers, default_entry)

    for entry in list(subscribers):
        stream_list = entry.get("streams")
        if stream_list:
            target_streams = {
                stream
                for stream in (
                    _normalise_stream_name(value) for value in stream_list
                )
                if stream in canonical_streams
            }
        else:
            target_streams = canonical_streams
        for stream in target_streams:
            stream_entry = dict(entry)
            stream_entry.pop("streams", None)
            _append_unique_entry(per_stream_subscribers.setdefault(stream, []), stream_entry)

    for stream, overrides in stream_overrides.items():
        raw_stream_subscribers = overrides.get("subscribers")
        if raw_stream_subscribers is not None:
            overrides = dict(overrides)
            overrides.pop("subscribers", None)
        stream_overrides[stream] = overrides

    stream_payloads: dict[str, dict[str, Any]] = {}
    for stream in canonical_streams:
        block = dict(stream_overrides.get(stream, {}))
        friendly_name = _STREAM_FRIENDLY_NAMES.get(stream)
        if friendly_name and not block.get("friendly_name"):
            block["friendly_name"] = friendly_name
        entries = per_stream_subscribers.get(stream, [])
        if entries:
            block["subscribers"] = entries
        stream_payloads[stream] = block

    if subscribers:
        payload["subscribers"] = subscribers

    for stream, block in stream_payloads.items():
        metadata_key = "bars" if stream == "bar" else stream
        payload[metadata_key] = block
        if stream == "bar":
            payload.setdefault("bar", block)

    return payload


def _select_throttles(
    streams: FrozenSet[str], throttles: Mapping[str, float | None]
) -> Mapping[str, float | None]:
    if not throttles:
        return {}
    return {stream: throttles.get(stream) for stream in streams if stream in throttles}


def _normalise_channels(channels: Mapping[str, str] | None) -> Mapping[str, str]:
    if not channels:
        return {}
    normalised: dict[str, str] = {}
    for stream_name, channel in channels.items():
        stream = _normalise_stream_name(stream_name)
        if not stream:
            continue
        if channel is None:
            continue
        text = str(channel).strip()
        if not text:
            continue
        normalised[stream] = text
    return normalised


def _select_channels(
    streams: FrozenSet[str], channels: Mapping[str, str] | None
) -> Mapping[str, str]:
    if not channels:
        return {}
    return {
        stream: channels[stream]
        for stream in streams
        if stream in channels and channels[stream]
    }


def _throttles_match(
    expected: Mapping[str, float | None],
    candidate: Mapping[str, float | None],
    streams: FrozenSet[str],
) -> bool:
    if not streams:
        return True
    for stream in streams:
        if expected.get(stream) != candidate.get(stream):
            return False
    return True


def _channels_match(
    expected: Mapping[str, str],
    candidate: Mapping[str, str],
    streams: FrozenSet[str],
) -> bool:
    if not streams:
        return True
    for stream in streams:
        expected_value = expected.get(stream)
        candidate_value = candidate.get(stream)
        if (expected_value or "") != (candidate_value or ""):
            return False
    return True


@dataclass(slots=True)
class _SubscriptionRecord:
    """Track active subscriptions, streams and local reference counts."""

    subscription_id: str
    count: int = 0
    streams: FrozenSet[str] = field(default_factory=frozenset)
    enable_dom: bool = False
    enable_ticker: bool = False
    enable_latest_price: bool = False
    enable_bars: bool = False
    symbol_state: Mapping[str, Any] | None = None
    subscribers: list[dict[str, Any]] = field(default_factory=list)
    dom_subscribers: list[dict[str, Any]] = field(default_factory=list)
    ticker_subscribers: list[dict[str, Any]] = field(default_factory=list)
    latest_price_subscribers: list[dict[str, Any]] = field(default_factory=list)
    bar_subscribers: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True, frozen=True)
class RetryPolicy:
    """Simple retry policy with exponential backoff."""

    max_attempts: int = 3
    initial_delay: float = 0.5
    backoff_multiplier: float = 2.0
    max_delay: float | None = 5.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if self.initial_delay < 0:
            raise ValueError("initial_delay must be non-negative")
        if self.backoff_multiplier < 1.0:
            raise ValueError("backoff_multiplier must be >= 1.0")
        if self.max_delay is not None and self.max_delay < 0:
            raise ValueError("max_delay must be non-negative when provided")

    def delay_for_attempt(self, attempt: int) -> float | None:
        """Return the delay (in seconds) before *attempt* + 1."""

        if attempt >= self.max_attempts:
            return None
        if self.max_attempts == 1:
            return None
        delay = self.initial_delay * (self.backoff_multiplier ** max(attempt - 1, 0))
        if self.max_delay is not None:
            delay = min(delay, self.max_delay)
        return max(delay, 0.0)


@dataclass(slots=True, frozen=True)
class SubscriptionEnsureResult:
    """Outcome returned when ensuring a market data subscription."""

    success: bool
    subscription_id: str | None
    attempts: int
    error: Exception | None = None
    enabled_streams: FrozenSet[str] = field(default_factory=frozenset)
    symbol_state: Mapping[str, Any] | None = None
    subscribers: list[dict[str, Any]] = field(default_factory=list)
    dom_subscribers: list[dict[str, Any]] = field(default_factory=list)
    ticker_subscribers: list[dict[str, Any]] = field(default_factory=list)
    latest_price_subscribers: list[dict[str, Any]] = field(default_factory=list)
    bar_subscribers: list[dict[str, Any]] = field(default_factory=list)
    historical_bars: list[dict[str, Any]] = field(default_factory=list)

    def __bool__(self) -> bool:  # pragma: no cover - convenience boolean conversion
        return self.success


@dataclass(slots=True, frozen=True)
class SubscriptionReleaseResult:
    """Outcome returned when releasing a market data subscription."""

    success: bool
    subscription_id: str | None
    attempts: int
    error: Exception | None = None
    enabled_streams: FrozenSet[str] = field(default_factory=frozenset)
    symbol_state: Mapping[str, Any] | None = None
    subscribers: list[dict[str, Any]] = field(default_factory=list)
    dom_subscribers: list[dict[str, Any]] = field(default_factory=list)
    ticker_subscribers: list[dict[str, Any]] = field(default_factory=list)
    latest_price_subscribers: list[dict[str, Any]] = field(default_factory=list)
    bar_subscribers: list[dict[str, Any]] = field(default_factory=list)

    def __bool__(self) -> bool:  # pragma: no cover - convenience boolean conversion
        return self.success


class MarketDataSubscriptionBootstrapper:
    """Ensure downstream market data subscriptions are provisioned when needed."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float | httpx.Timeout | None = None,
        client: MarketDataServiceClient | None = None,
        base_url_resolver: Callable[[], Awaitable[str | None]] | None = None,
        retry_policy: RetryPolicy | None = None,
    ) -> None:
        effective_timeout: float | httpx.Timeout
        if timeout is None:
            effective_timeout = 20.0
        else:
            effective_timeout = timeout
        if client is None:
            self._client = MarketDataServiceClient(
                base_url,
                timeout=effective_timeout,
                base_url_resolver=base_url_resolver,
            )
        else:
            self._client = client
            if base_url_resolver is not None:
                with contextlib.suppress(AttributeError):
                    client.set_base_url_resolver(base_url_resolver)
        self._owns_client = client is None
        self._lock = _CrossLoopAsyncLock()
        self._subscriptions: dict[_SubscriptionKey, _SubscriptionRecord] = {}
        self._subscription_locks: dict[_SubscriptionKey, _CrossLoopAsyncLock] = {}
        self._retry_policy = retry_policy or RetryPolicy()

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        """Update the resolver used to refresh the market data base URL."""

        with contextlib.suppress(AttributeError):
            self._client.set_base_url_resolver(resolver)

    @staticmethod
    def _normalise_source(source: str) -> str:
        text = str(source).strip()
        if not text:
            raise ValueError("source must be a non-empty string")
        return text

    async def _subscription_lock_for(
        self, key: _SubscriptionKey
    ) -> _CrossLoopAsyncLock:
        async with self._lock:
            existing = self._subscription_locks.get(key)
            if existing is not None:
                return existing
            created = _CrossLoopAsyncLock()
            self._subscription_locks[key] = created
            return created

    @staticmethod
    def _build_start_request(
        *,
        owner_id: str,
        source: str,
        symbol: str,
        streams: FrozenSet[str],
        subscription_id: str | None = None,
        throttles: Mapping[str, float | None] | None = None,
        channels: Mapping[str, str] | None = None,
        metadata: Mapping[str, Any] | None = None,
        bar_timeframe: str | None = None,
        bar_duration: str | None = None,
        force_restart: bool = False,
    ) -> MarketDataSubscriptionStartRequest:
        throttle_map = throttles or {}
        channel_map = channels or {}
        metadata_map = dict(metadata) if isinstance(metadata, Mapping) else None
        raw_bar_use_rth = metadata_map.get("bar_use_rth") if metadata_map else None
        if isinstance(raw_bar_use_rth, str):
            bar_use_rth = raw_bar_use_rth.strip().lower() in {"1", "true", "yes", "on"}
        elif isinstance(raw_bar_use_rth, bool):
            bar_use_rth = raw_bar_use_rth
        else:
            bar_use_rth = None
        return MarketDataSubscriptionStartRequest(
            subscription_id=subscription_id,
            owner_id=owner_id,
            source=source,
            symbol=symbol,
            enable_dom="dom" in streams,
            enable_ticker="ticker" in streams,
            enable_latest_price="latest_price" in streams,
            enable_bars="bar" in streams,
            dom_throttle_seconds=throttle_map.get("dom"),
            ticker_throttle_seconds=throttle_map.get("ticker"),
            bar_throttle_seconds=throttle_map.get("bar"),
            dom_channel=channel_map.get("dom"),
            ticker_channel=channel_map.get("ticker"),
            latest_price_channel=channel_map.get("latest_price"),
            bar_channel=channel_map.get("bar"),
            bar_timeframe=bar_timeframe,
            bar_duration=bar_duration,
            bar_use_rth=bar_use_rth,
            metadata=metadata_map,
            force_restart=force_restart,
        )

    @staticmethod
    def _build_stop_request(
        *,
        owner_id: str,
        source: str,
        subscription_id: str,
        symbol: str,
        timeframe: str | None,
        streams_to_disable: FrozenSet[str],
    ) -> MarketDataSubscriptionStopRequest:
        if not streams_to_disable:
            return MarketDataSubscriptionStopRequest(
                subscription_id=subscription_id,
                symbol=symbol,
                bar_timeframe=timeframe,
                owner_id=owner_id,
                source=source,
                enable_dom=False,
                enable_ticker=False,
                enable_latest_price=False,
                enable_bars=False,
            )
        return MarketDataSubscriptionStopRequest(
            subscription_id=subscription_id,
            symbol=symbol,
            bar_timeframe=timeframe,
            owner_id=owner_id,
            source=source,
            enable_dom=False if "dom" in streams_to_disable else None,
            enable_ticker=False if "ticker" in streams_to_disable else None,
            enable_latest_price=False if "latest_price" in streams_to_disable else None,
            enable_bars=False if "bar" in streams_to_disable else None,
        )

    async def _execute_with_retry(
        self, operation: Callable[[], Awaitable[_T]]
    ) -> tuple[bool, _T | None, int, Exception | None]:
        """Execute *operation* with retry semantics."""

        policy = self._retry_policy
        attempts = 0
        last_error: Exception | None = None

        while attempts < policy.max_attempts:
            attempts += 1
            try:
                result = await operation()
            except MarketDataServiceUnavailable as exc:
                last_error = exc
                if not getattr(exc, "retryable", True) or attempts >= policy.max_attempts:
                    return False, None, attempts, exc
                delay = policy.delay_for_attempt(attempts)
                if delay:
                    await asyncio.sleep(delay)
                continue
            return True, result, attempts, None

        return False, None, attempts, last_error

    async def ensure_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        throttles: Mapping[str, float | None] | None = None,
        *,
        source: str,
        streams: Collection[str],
        bar_duration: str | None = None,
        metadata: Mapping[str, str] | None = None,
        channels: Mapping[str, str] | None = None,
        force_restart: bool = False,
        replay_cached_request: bool = False,
    ) -> SubscriptionEnsureResult:
        """Create or update a market data subscription.

        ``replay_cached_request`` sends one idempotent start request even when
        this helper already has a matching local record. Callers use it only
        after observing stale data or in response to an explicit refresh; the
        market-data service decides whether the underlying stream needs work.
        """

        normalized_symbol = symbol.strip().upper()
        normalized_source = self._normalise_source(source)
        subscription_key = _SubscriptionKey(
            owner_id=owner_id, symbol=normalized_symbol, timeframe=timeframe
        )
        requested_streams = _normalise_streams(streams)
        if not requested_streams:
            raise ValueError("At least one market data stream must be enabled")

        normalised_throttles = (
            _select_throttles(requested_streams, throttles or {}) if throttles else {}
        )
        normalised_channels = _select_channels(
            requested_streams, _normalise_channels(channels)
        )
        metadata_payload = dict(metadata) if isinstance(metadata, Mapping) else None
        subscription_lock = await self._subscription_lock_for(subscription_key)

        async with subscription_lock:
            increment_reference = True
            async with self._lock:
                record = self._subscriptions.get(subscription_key)
                if record is not None:
                    source_already_present = _record_source_present_for_streams(
                        record,
                        target_source=normalized_source,
                        streams=requested_streams,
                    )
                    increment_reference = not (
                        requested_streams.issubset(record.streams)
                        and source_already_present
                    )

            if record is not None:
                if (
                    not increment_reference
                    and not force_restart
                    and not replay_cached_request
                ):
                    return SubscriptionEnsureResult(
                        success=True,
                        subscription_id=record.subscription_id,
                        attempts=0,
                        enabled_streams=record.streams,
                        symbol_state=record.symbol_state,
                        subscribers=list(record.subscribers),
                        dom_subscribers=list(record.dom_subscribers),
                        ticker_subscribers=list(record.ticker_subscribers),
                        latest_price_subscribers=list(record.latest_price_subscribers),
                        bar_subscribers=list(record.bar_subscribers),
                        historical_bars=[],
                    )

                async def _restart() -> _T:
                    request = self._build_start_request(
                        subscription_id=record.subscription_id,
                        owner_id=owner_id,
                        source=normalized_source,
                        symbol=normalized_symbol,
                        streams=requested_streams,
                        throttles=normalised_throttles,
                        channels=normalised_channels,
                        metadata=metadata_payload,
                        bar_timeframe=timeframe,
                        bar_duration=bar_duration,
                        force_restart=force_restart,
                    )
                    return await self._client.start_subscription(request)

                success, response, attempts, error = await self._execute_with_retry(
                    _restart
                )
                if not success or response is None:
                    return SubscriptionEnsureResult(
                        success=False,
                        subscription_id=record.subscription_id,
                        attempts=attempts,
                        error=error,
                        enabled_streams=record.streams,
                        symbol_state=record.symbol_state,
                        subscribers=list(record.subscribers),
                        dom_subscribers=list(record.dom_subscribers),
                        ticker_subscribers=list(record.ticker_subscribers),
                        bar_subscribers=list(record.bar_subscribers),
                    )

                subscription_id = getattr(response, "subscription_id", None)

                enable_dom = _resolve_enable_flag(
                    getattr(response, "enable_dom", None), "dom" in requested_streams
                )
                enable_ticker = _resolve_enable_flag(
                    getattr(response, "enable_ticker", None), "ticker" in requested_streams
                )
                enable_latest_price = _resolve_enable_flag(
                    getattr(response, "enable_latest_price", None),
                    "latest_price" in requested_streams,
                )
                enable_bars = _resolve_enable_flag(
                    getattr(response, "enable_bars", None), "bar" in requested_streams
                )
                active_streams = _streams_from_flags(
                    enable_dom=enable_dom,
                    enable_ticker=enable_ticker,
                    enable_latest_price=enable_latest_price,
                    enable_bars=enable_bars,
                )
                symbol_state = _clone_symbol_state(getattr(response, "symbol_state", None))
                subscribers = _clone_subscribers(getattr(response, "subscribers", None))
                dom_subscribers = _clone_subscribers(getattr(response, "dom_subscribers", None))
                ticker_subscribers = _clone_subscribers(
                    getattr(response, "ticker_subscribers", None)
                )
                latest_price_subscribers = _clone_subscribers(
                    getattr(response, "latest_price_subscribers", None)
                )
                bar_subscribers = _clone_subscribers(getattr(response, "bar_subscribers", None))
                historical_bars = _clone_historical_bars(
                    getattr(response, "historical_bars", None)
                )

                async with self._lock:
                    record = self._subscriptions.get(subscription_key)
                    if record is None:
                        if isinstance(subscription_id, str) and subscription_id.strip():
                            record = _SubscriptionRecord(
                                subscription_id=subscription_id.strip()
                            )
                            self._subscriptions[subscription_key] = record

                    if record is not None:
                        if isinstance(subscription_id, str) and subscription_id.strip():
                            record.subscription_id = subscription_id.strip()

                        record.streams = active_streams
                        record.enable_dom = enable_dom
                        record.enable_ticker = enable_ticker
                        record.enable_latest_price = enable_latest_price
                        record.enable_bars = enable_bars
                        record.symbol_state = symbol_state
                        record.subscribers = list(subscribers)
                        record.dom_subscribers = list(dom_subscribers)
                        record.ticker_subscribers = list(ticker_subscribers)
                        record.latest_price_subscribers = list(latest_price_subscribers)
                        record.bar_subscribers = list(bar_subscribers)
                        if increment_reference:
                            record.count += 1

                return SubscriptionEnsureResult(
                    success=True,
                    subscription_id=record.subscription_id if record else (subscription_id or ""),
                    attempts=attempts,
                    enabled_streams=active_streams,
                    symbol_state=symbol_state,
                    subscribers=subscribers,
                    dom_subscribers=dom_subscribers,
                    ticker_subscribers=ticker_subscribers,
                    latest_price_subscribers=latest_price_subscribers,
                    bar_subscribers=bar_subscribers,
                    historical_bars=historical_bars,
                )

            async def _start() -> _T:
                request = self._build_start_request(
                    owner_id=owner_id,
                    source=normalized_source,
                    symbol=normalized_symbol,
                    streams=requested_streams,
                    throttles=normalised_throttles,
                    channels=normalised_channels,
                    metadata=metadata_payload,
                    bar_timeframe=timeframe,
                    bar_duration=bar_duration,
                    force_restart=force_restart,
                )
                return await self._client.start_subscription(request)

            success, response, attempts, error = await self._execute_with_retry(_start)
            if not success or response is None:
                return SubscriptionEnsureResult(
                    success=False,
                    subscription_id=None,
                    attempts=attempts,
                    error=error,
                    enabled_streams=frozenset(),
                )

            subscription_id = getattr(response, "subscription_id", None)
            if not isinstance(subscription_id, str) or not subscription_id.strip():
                failure = RuntimeError(
                    "Market data service returned an empty subscription_id"
                )
                return SubscriptionEnsureResult(
                    success=False,
                    subscription_id=None,
                    attempts=attempts,
                    error=failure,
                    enabled_streams=frozenset(),
                )

            subscription_id = subscription_id.strip()
            enable_dom = _resolve_enable_flag(
                getattr(response, "enable_dom", None), "dom" in requested_streams
            )
            enable_ticker = _resolve_enable_flag(
                getattr(response, "enable_ticker", None), "ticker" in requested_streams
            )
            enable_latest_price = _resolve_enable_flag(
                getattr(response, "enable_latest_price", None),
                "latest_price" in requested_streams,
            )
            enable_bars = _resolve_enable_flag(
                getattr(response, "enable_bars", None), "bar" in requested_streams
            )
            active_streams = _streams_from_flags(
                enable_dom=enable_dom,
                enable_ticker=enable_ticker,
                enable_latest_price=enable_latest_price,
                enable_bars=enable_bars,
            )
            symbol_state = _clone_symbol_state(getattr(response, "symbol_state", None))
            subscribers = _clone_subscribers(getattr(response, "subscribers", None))
            dom_subscribers = _clone_subscribers(getattr(response, "dom_subscribers", None))
            ticker_subscribers = _clone_subscribers(
                getattr(response, "ticker_subscribers", None)
            )
            latest_price_subscribers = _clone_subscribers(
                getattr(response, "latest_price_subscribers", None)
            )
            bar_subscribers = _clone_subscribers(getattr(response, "bar_subscribers", None))
            historical_bars = _clone_historical_bars(
                getattr(response, "historical_bars", None)
            )

            async with self._lock:
                record = self._subscriptions.setdefault(
                    subscription_key,
                    _SubscriptionRecord(subscription_id=subscription_id),
                )
                record.count += 1
                record.streams = active_streams
                record.enable_dom = enable_dom
                record.enable_ticker = enable_ticker
                record.enable_latest_price = enable_latest_price
                record.enable_bars = enable_bars
                record.symbol_state = symbol_state
                record.subscribers = list(subscribers)
                record.dom_subscribers = list(dom_subscribers)
                record.ticker_subscribers = list(ticker_subscribers)
                record.latest_price_subscribers = list(latest_price_subscribers)
                record.bar_subscribers = list(bar_subscribers)

            return SubscriptionEnsureResult(
                success=True,
                subscription_id=subscription_id,
                attempts=attempts,
                enabled_streams=active_streams,
                symbol_state=symbol_state,
                subscribers=subscribers,
                dom_subscribers=dom_subscribers,
                ticker_subscribers=ticker_subscribers,
                latest_price_subscribers=latest_price_subscribers,
                bar_subscribers=bar_subscribers,
                historical_bars=historical_bars,
            )

    async def fetch_historical(
        self,
        *,
        symbol: str,
        timeframe: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        source: str | None = None,
        force_ib: bool | None = None,
    ) -> MarketDataRangeResponse:
        """Proxy historical bar requests through the configured market-data client."""

        return await self._client.fetch_historical(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            source=source,
            force_ib=force_ib,
        )

    async def list_subscriptions(self) -> list[MarketDataSubscriptionConfig]:
        """Fetch the current subscription list from the market-data service."""

        return await self._client.list_subscriptions(include_historical=False)

    async def list_subscription_history(self, subscription_id: str) -> list[MarketDataSubscriptionConfig]:
        """Read cached bars and their qualified identity for one exact stream."""
        return await self._client.list_subscriptions(
            include_historical=True, subscription_ids=[subscription_id],
        )

    async def fetch_latest_price(
        self,
        *,
        symbol: str,
        subscription_id: str | None = None,
        force_refresh: bool = False,
    ) -> Mapping[str, Any]:
        """Fetch one latest-price payload, optionally forcing a broker snapshot."""

        response = await self._client.fetch_latest_price(
            symbol,
            subscription_id=subscription_id,
            snapshot=force_refresh,
            force_refresh=force_refresh,
        )
        if hasattr(response, "model_dump"):
            payload = response.model_dump(mode="json")
            if isinstance(payload, Mapping):
                result = dict(payload)
                result.setdefault("symbol", symbol)
                if subscription_id:
                    result.setdefault("subscription_id", subscription_id)
                return result
        if isinstance(response, Mapping):
            result = dict(response)
            result.setdefault("symbol", symbol)
            if subscription_id:
                result.setdefault("subscription_id", subscription_id)
            return result
        raise MarketDataServiceResponseError(
            500,
            "Market data service returned an invalid latest-price payload",
        )

    async def release_subscription(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
        *,
        source: str,
        streams: Collection[str] | None = None,
        throttles: Mapping[str, float | None] | None = None,
        channels: Mapping[str, str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> SubscriptionReleaseResult:
        """Release or downgrade a previously ensured subscription."""

        normalized_symbol = symbol.strip().upper()
        normalized_source = self._normalise_source(source)
        key = _SubscriptionKey(
            owner_id=owner_id, symbol=normalized_symbol, timeframe=timeframe
        )
        subscription_lock = await self._subscription_lock_for(key)
        restore_record: _SubscriptionRecord | None = None
        streams_to_disable: FrozenSet[str] = frozenset()

        async with subscription_lock:
            async with self._lock:
                record = self._subscriptions.get(key)
                if record is None:
                    subscription_id = (
                        normalized_symbol
                        if timeframe is None
                        else f"{normalized_symbol}|{timeframe}"
                    )
                    stop_request = self._build_stop_request(
                        subscription_id=subscription_id,
                        symbol=normalized_symbol,
                        timeframe=timeframe,
                        owner_id=owner_id,
                        source=normalized_source,
                        streams_to_disable=frozenset(),
                    )

                    async def _stop_stale() -> _T:
                        return await self._client.stop_subscription(stop_request)

                    try:
                        success, response, attempts, error = await self._execute_with_retry(
                            _stop_stale
                        )
                    except MarketDataServiceResponseError as exc:
                        if exc.status_code == httpx.codes.NOT_FOUND:
                            return SubscriptionReleaseResult(
                                success=True,
                                subscription_id=subscription_id,
                                attempts=1,
                                enabled_streams=frozenset(),
                            )
                        raise
                    if not success:
                        return SubscriptionReleaseResult(
                            success=False,
                            subscription_id=subscription_id,
                            attempts=attempts,
                            error=error,
                        )
                    return SubscriptionReleaseResult(
                        success=True,
                        subscription_id=subscription_id,
                        attempts=attempts,
                        enabled_streams=frozenset(),
                        symbol_state=_clone_symbol_state(
                            getattr(response, "symbol_state", None) if response is not None else None
                        ),
                        subscribers=_clone_subscribers(
                            getattr(response, "subscribers", None) if response is not None else None
                        ),
                        dom_subscribers=_clone_subscribers(
                            getattr(response, "dom_subscribers", None) if response is not None else None
                        ),
                        ticker_subscribers=_clone_subscribers(
                            getattr(response, "ticker_subscribers", None) if response is not None else None
                        ),
                        latest_price_subscribers=_clone_subscribers(
                            getattr(response, "latest_price_subscribers", None)
                            if response is not None
                            else None
                        ),
                        bar_subscribers=_clone_subscribers(
                            getattr(response, "bar_subscribers", None) if response is not None else None
                        ),
                    )

                remaining_streams = record.streams
                if streams is not None:
                    remaining_streams = _normalise_streams(streams)
                new_count = record.count - 1

                if new_count <= 0 or not remaining_streams:
                    self._subscriptions.pop(key, None)
                    restore_record = _SubscriptionRecord(
                        subscription_id=record.subscription_id,
                        count=1,
                        streams=record.streams,
                        enable_dom=record.enable_dom,
                        enable_ticker=record.enable_ticker,
                        enable_latest_price=record.enable_latest_price,
                        enable_bars=record.enable_bars,
                        symbol_state=record.symbol_state,
                        subscribers=list(record.subscribers),
                        dom_subscribers=list(record.dom_subscribers),
                        ticker_subscribers=list(record.ticker_subscribers),
                        latest_price_subscribers=list(record.latest_price_subscribers),
                        bar_subscribers=list(record.bar_subscribers),
                    )
                    streams_to_disable = record.streams
                else:
                    streams_to_disable = record.streams - remaining_streams
                    if not streams_to_disable:
                        record.count = new_count
                        return SubscriptionReleaseResult(
                            success=True,
                            subscription_id=record.subscription_id,
                            attempts=0,
                            enabled_streams=record.streams,
                            symbol_state=record.symbol_state,
                            subscribers=list(record.subscribers),
                            dom_subscribers=list(record.dom_subscribers),
                            ticker_subscribers=list(record.ticker_subscribers),
                            bar_subscribers=list(record.bar_subscribers),
                        )

            if restore_record is None:
                async def _partial_stop() -> _T:
                    request = self._build_stop_request(
                        subscription_id=record.subscription_id,
                        symbol=normalized_symbol,
                        timeframe=timeframe,
                        owner_id=owner_id,
                        source=normalized_source,
                        streams_to_disable=streams_to_disable,
                    )
                    return await self._client.stop_subscription(request)

                success, response, attempts, error = await self._execute_with_retry(
                    _partial_stop
                )
                if not success or response is None:
                    return SubscriptionReleaseResult(
                        success=False,
                        subscription_id=record.subscription_id,
                        attempts=attempts,
                        error=error,
                        enabled_streams=record.streams,
                        symbol_state=record.symbol_state,
                        subscribers=list(record.subscribers),
                        dom_subscribers=list(record.dom_subscribers),
                        ticker_subscribers=list(record.ticker_subscribers),
                        bar_subscribers=list(record.bar_subscribers),
                    )

                enable_dom = _resolve_enable_flag(
                    getattr(response, "enable_dom", None), "dom" in remaining_streams
                )
                enable_ticker = _resolve_enable_flag(
                    getattr(response, "enable_ticker", None), "ticker" in remaining_streams
                )
                enable_latest_price = _resolve_enable_flag(
                    getattr(response, "enable_latest_price", None),
                    "latest_price" in remaining_streams,
                )
                enable_bars = _resolve_enable_flag(
                    getattr(response, "enable_bars", None), "bar" in remaining_streams
                )
                active_streams = _streams_from_flags(
                    enable_dom=enable_dom,
                    enable_ticker=enable_ticker,
                    enable_latest_price=enable_latest_price,
                    enable_bars=enable_bars,
                )
                record.streams = active_streams
                record.enable_dom = enable_dom
                record.enable_ticker = enable_ticker
                record.enable_latest_price = enable_latest_price
                record.enable_bars = enable_bars
                record.symbol_state = _clone_symbol_state(
                    getattr(response, "symbol_state", None)
                )
                record.subscribers = _clone_subscribers(
                    getattr(response, "subscribers", None)
                )
                record.dom_subscribers = _clone_subscribers(
                    getattr(response, "dom_subscribers", None)
                )
                record.ticker_subscribers = _clone_subscribers(
                    getattr(response, "ticker_subscribers", None)
                )
                record.latest_price_subscribers = _clone_subscribers(
                    getattr(response, "latest_price_subscribers", None)
                )
                record.bar_subscribers = _clone_subscribers(
                    getattr(response, "bar_subscribers", None)
                )
                record.count = new_count
                return SubscriptionReleaseResult(
                    success=True,
                    subscription_id=record.subscription_id,
                    attempts=attempts,
                    enabled_streams=record.streams,
                    symbol_state=record.symbol_state,
                    subscribers=list(record.subscribers),
                    dom_subscribers=list(record.dom_subscribers),
                    ticker_subscribers=list(record.ticker_subscribers),
                    latest_price_subscribers=list(record.latest_price_subscribers),
                    bar_subscribers=list(record.bar_subscribers),
                )

        stop_request = self._build_stop_request(
            subscription_id=restore_record.subscription_id,
            symbol=normalized_symbol,
            timeframe=timeframe,
            owner_id=owner_id,
            source=normalized_source,
            streams_to_disable=streams_to_disable,
        )

        async def _stop() -> _T:
            try:
                return await self._client.stop_subscription(stop_request)
            except TypeError as exc:  # pragma: no cover - legacy clients without owner kwarg
                message = str(exc)
                if "owner_id" not in message:
                    raise
                return await self._client.stop_subscription(
                    restore_record.subscription_id,
                    symbol=normalized_symbol,
                    owner_id=owner_id,
                    source=normalized_source,
                )

        try:
            success, response, attempts, error = await self._execute_with_retry(_stop)
        except MarketDataServiceResponseError as exc:
            if exc.status_code == httpx.codes.NOT_FOUND:
                return SubscriptionReleaseResult(
                    success=True,
                    subscription_id=restore_record.subscription_id,
                    attempts=1,
                    enabled_streams=frozenset(),
                )
            async with self._lock:
                self._subscriptions.setdefault(key, restore_record)
            raise
        except Exception:
            async with self._lock:
                self._subscriptions.setdefault(key, restore_record)
            raise

        if success:
            enable_dom = _resolve_enable_flag(
                getattr(response, "enable_dom", None), False
            ) if response is not None else False
            enable_ticker = _resolve_enable_flag(
                getattr(response, "enable_ticker", None), False
            ) if response is not None else False
            enable_latest_price = _resolve_enable_flag(
                getattr(response, "enable_latest_price", None), False
            ) if response is not None else False
            enable_bars = _resolve_enable_flag(
                getattr(response, "enable_bars", None), False
            ) if response is not None else False
            active_streams = _streams_from_flags(
                enable_dom=enable_dom,
                enable_ticker=enable_ticker,
                enable_latest_price=enable_latest_price,
                enable_bars=enable_bars,
            )
            symbol_state = _clone_symbol_state(
                getattr(response, "symbol_state", None) if response is not None else None
            )
            subscribers = _clone_subscribers(
                getattr(response, "subscribers", None) if response is not None else None
            )
            dom_subscribers = _clone_subscribers(
                getattr(response, "dom_subscribers", None)
                if response is not None
                else None
            )
            ticker_subscribers = _clone_subscribers(
                getattr(response, "ticker_subscribers", None)
                if response is not None
                else None
            )
            latest_price_subscribers = _clone_subscribers(
                getattr(response, "latest_price_subscribers", None)
                if response is not None
                else None
            )
            bar_subscribers = _clone_subscribers(
                getattr(response, "bar_subscribers", None)
                if response is not None
                else None
            )
            return SubscriptionReleaseResult(
                success=True,
                subscription_id=restore_record.subscription_id,
                attempts=attempts,
                enabled_streams=active_streams,
                symbol_state=symbol_state,
                subscribers=subscribers,
                dom_subscribers=dom_subscribers,
                ticker_subscribers=ticker_subscribers,
                latest_price_subscribers=latest_price_subscribers,
                bar_subscribers=bar_subscribers,
            )

        async with self._lock:
            if key not in self._subscriptions:
                self._subscriptions[key] = restore_record

        return SubscriptionReleaseResult(
            success=False,
            subscription_id=restore_record.subscription_id,
            attempts=attempts,
            error=error,
            enabled_streams=restore_record.streams,
            symbol_state=restore_record.symbol_state,
            subscribers=list(restore_record.subscribers),
            dom_subscribers=list(restore_record.dom_subscribers),
            ticker_subscribers=list(restore_record.ticker_subscribers),
            latest_price_subscribers=list(restore_record.latest_price_subscribers),
            bar_subscribers=list(restore_record.bar_subscribers),
        )

    async def refresh_dom_snapshot(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
    ) -> Mapping[str, Any] | None:
        normalized_symbol = symbol.strip().upper()
        key = _SubscriptionKey(owner_id=owner_id, symbol=normalized_symbol, timeframe=timeframe)
        async with self._lock:
            record = self._subscriptions.get(key)
            subscription_id = record.subscription_id if record is not None else None
        if subscription_id is None:
            return None

        async def _refresh() -> Mapping[str, Any]:
            response = await self._client.fetch_latest_dom(
                subscription_id,
                ensure_snapshot=True,
                subscription_id=subscription_id,
            )
            return response.model_dump()

        try:
            success, payload, _attempts, _error = await self._execute_with_retry(_refresh)
        except MarketDataServiceResponseError as exc:
            if exc.status_code == httpx.codes.NOT_FOUND:
                return None
            raise
        if not success or payload is None:
            return None
        payload.setdefault("subscription_id", subscription_id)
        payload.setdefault("symbol", normalized_symbol)
        return payload

    async def refresh_bar_snapshot(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
    ) -> Mapping[str, Any] | None:
        """Fetch the latest bar snapshot for an ensured subscription.

        Mirrors ``refresh_dom_snapshot`` but queries the bar endpoint.
        Returns ``None`` when no local subscription record exists.
        """
        normalized_symbol = symbol.strip().upper()
        key = _SubscriptionKey(owner_id=owner_id, symbol=normalized_symbol, timeframe=timeframe)
        async with self._lock:
            record = self._subscriptions.get(key)
            subscription_id = record.subscription_id if record is not None else None
        if subscription_id is None:
            return None

        async def _refresh() -> Mapping[str, Any]:
            response = await self._client.fetch_latest_bar(
                subscription_id,
                subscription_id=subscription_id,
            )
            return response.model_dump()

        success, payload, _attempts, _error = await self._execute_with_retry(_refresh)
        if not success or payload is None:
            return None
        payload.setdefault("subscription_id", subscription_id)
        payload.setdefault("symbol", normalized_symbol)
        return payload

    async def refresh_ticker_snapshot(
        self,
        owner_id: str,
        symbol: str,
        timeframe: str | None,
    ) -> Mapping[str, Any] | None:
        normalized_symbol = symbol.strip().upper()
        key = _SubscriptionKey(
            owner_id=owner_id, symbol=normalized_symbol, timeframe=timeframe
        )
        async with self._lock:
            record = self._subscriptions.get(key)
            subscription_id = record.subscription_id if record is not None else None
        if subscription_id is None:
            return None

        async def _refresh() -> Mapping[str, Any]:
            response = await self._client.fetch_latest_ticker(
                subscription_id,
                subscription_id=subscription_id,
            )
            return response.model_dump()

        try:
            success, payload, _attempts, _error = await self._execute_with_retry(
                _refresh
            )
        except MarketDataServiceResponseError as exc:
            if exc.status_code == httpx.codes.NOT_FOUND:
                return None
            raise
        if not success or payload is None:
            return None
        payload.setdefault("subscription_id", subscription_id)
        payload.setdefault("symbol", normalized_symbol)
        return payload

    async def aclose(self) -> None:
        """Close the underlying HTTP client when the bootstrapper owns it."""

        if self._owns_client:
            await self._client.aclose()
