"""Redis-backed implementation of the unified data source manager."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
import time
import logging
import threading
from typing import Any, Awaitable, Callable, Mapping, Sequence
from uuid import uuid4

from . import (
    BusSubscriptionToken,
    DataSourceError,
    DataSourceManagerProtocol,
    DataSubscriptionRequest,
    DataSubscriptionToken,
    EventBusProtocol,
    EventEnvelope,
)
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.pubsub import PubSubChannel, PubSubListener
from ati_shared_sdk.common.market_data.api import (
    MarketDataBarPayload,
    MarketDataRangeResponse,
    MarketDataServiceClient,
    MarketDataServiceUnavailable,
    MarketDataServiceResponseError,
)
from ati_shared_sdk.common.market_data.aggregation import normalize_interval_token

LOGGER = logging.getLogger(__name__)

def _normalize_requested_interval(value: str | None) -> str | None:
    return normalize_interval_token(value)


def _to_timestamp_ns(value: Any) -> int | None:
    """Normalise *value* to a nanosecond timestamp when possible."""

    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return int(float(value) * 1_000_000_000)
        except (TypeError, ValueError):
            return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    else:
        moment = moment.astimezone(timezone.utc)
    return int(moment.timestamp() * 1_000_000_000)


def _extract_timestamp_ns(payload: Mapping[str, Any]) -> int | None:
    """Attempt to extract a timestamp from *payload* in nanoseconds."""

    candidates: list[Any] = []
    for key in ("ts_ns", "timestamp", "ts", "time"):
        if key in payload:
            candidates.append(payload.get(key))
    bar_payload = payload.get("bar")
    if isinstance(bar_payload, Mapping):
        for key in ("timestamp", "end", "start"):
            if key in bar_payload:
                candidates.append(bar_payload.get(key))
    for candidate in candidates:
        ns_value = _to_timestamp_ns(candidate)
        if ns_value is not None:
            return ns_value
    return None


class _RedisEventBus(EventBusProtocol):
    """Event bus implementation backed by Redis pub/sub."""

    def __init__(self, pubsub: PubSubChannel) -> None:
        self._pubsub = pubsub
        self._redis_manager = getattr(pubsub, "_manager", None)
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._cleanup_tasks: set[asyncio.Task[Any]] = set()
        self._stopping = False

    def subscribe(
        self, pattern: str, callback: Callable[[EventEnvelope], Any]
    ) -> BusSubscriptionToken:
        identifier = uuid4().hex
        loop = self._ensure_loop()
        future = asyncio.run_coroutine_threadsafe(
            self._start_listener(identifier, pattern, callback), loop
        )
        future.result()
        return BusSubscriptionToken(topic=pattern, identifier=identifier)

    def unsubscribe(self, token: BusSubscriptionToken) -> None:
        loop = self._loop
        if loop is None:
            return

        def _cancel() -> None:
            task = self._tasks.pop(token.identifier, None)
            if task is None:
                return
            if not task.done():
                task.cancel()

        loop.call_soon_threadsafe(_cancel)

    async def _start_listener(
        self,
        identifier: str,
        pattern: str,
        callback: Callable[[EventEnvelope], Any],
    ) -> None:
        async def _open_listener() -> PubSubListener:
            attempt = 0
            while True:
                try:
                    return await self._pubsub.listen(pattern)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    from ati_shared_sdk.common.event_consumers import transport_failure
                    if not transport_failure(exc):
                        raise
                    attempt = min(attempt + 1, 10)
                    delay = min(5.0, 0.5 * (2 ** (attempt - 1)))
                    ensure = getattr(self._redis_manager, "ensure_connected", None)
                    if callable(ensure):
                        with contextlib.suppress(Exception):
                            await ensure()
                    await asyncio.sleep(delay)

        async def _runner() -> None:
            restart_attempt = 0
            while True:
                listener: PubSubListener | None = None
                try:
                    listener = await _open_listener()
                    restart_attempt = 0
                    async for message in listener:
                        if not isinstance(message, Mapping):
                            continue
                        symbol = message.get("symbol")
                        ts_ns = _extract_timestamp_ns(message)
                        envelope = EventEnvelope(
                            topic=pattern,
                            symbol=str(symbol).strip().upper() if symbol else None,
                            payload=message,
                            ts_ns=ts_ns,
                        )
                        try:
                            callback(envelope)
                        except Exception:  # pragma: no cover - defensive callback guard
                            LOGGER.exception(
                                "Event bus callback failed for pattern %s", pattern
                            )
                    LOGGER.warning(
                        "Redis event bus listener ended unexpectedly for %s; restarting",
                        pattern,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # pragma: no cover - defensive runtime guard
                    from ati_shared_sdk.common.event_consumers import transport_failure
                    if not transport_failure(exc):
                        LOGGER.exception('Redis event bus source rejected for %s; awaiting explicit restart', pattern)
                        return
                    LOGGER.exception(
                        "Redis event bus listener crashed for %s; restarting",
                        pattern,
                    )
                finally:
                    if listener is not None:
                        with contextlib.suppress(Exception):
                            await listener.aclose()
                if self._stopping:
                    return
                restart_attempt = min(restart_attempt + 1, 10)
                delay = min(5.0, 0.5 * (2 ** (restart_attempt - 1)))
                await asyncio.sleep(delay)

        loop = asyncio.get_running_loop()
        task = loop.create_task(_runner())

        def _finalize(_: asyncio.Future[Any]) -> None:
            self._tasks.pop(identifier, None)

        task.add_done_callback(_finalize)
        self._tasks[identifier] = task

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None:
                return self._loop

            loop = asyncio.new_event_loop()

            def _run() -> None:
                asyncio.set_event_loop(loop)
                try:
                    loop.run_forever()
                finally:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(
                            asyncio.gather(*pending, return_exceptions=True)
                        )
                    loop.run_until_complete(loop.shutdown_asyncgens())
                    loop.close()

            thread = threading.Thread(target=_run, name="redis-event-bus", daemon=True)
            thread.start()
            self._loop = loop
            self._thread = thread
            return loop

    def close(self) -> None:
        loop = None
        thread = None
        with self._lock:
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None
        if loop is None:
            return

        async def _shutdown() -> None:
            self._stopping = True
            for task in list(self._tasks.values()):
                if not task.done():
                    task.cancel()
            self._tasks.clear()

            pending_tasks = [task for task in asyncio.all_tasks(loop) if task is not asyncio.current_task(loop)]
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)

            loop.stop()

        future = asyncio.run_coroutine_threadsafe(_shutdown(), loop)
        future.result()

        if thread is not None:
            thread.join(timeout=5.0)

class RedisDataLayerManager(DataSourceManagerProtocol):
    """Redis-backed unified data source manager implementation."""

    def __init__(
        self,
        redis_manager: RedisClientManager,
        *,
        market_data_client: MarketDataServiceClient,
        pubsub: PubSubChannel | None = None,
    ) -> None:
        self._redis_manager = redis_manager
        self._client = market_data_client
        self._pubsub = pubsub or PubSubChannel(redis_manager)
        self.event_bus = _RedisEventBus(self._pubsub)
        self._subscriptions: dict[str, DataSubscriptionRequest] = {}
        self._subscriptions_lock = asyncio.Lock()
        self._history_backoff: dict[tuple[str, str], tuple[int, float]] = {}
        self._backoff_prefix = "data_layer:history_backoff"

    async def history(
        self, request: DataSubscriptionRequest
    ) -> Sequence[Mapping[str, Any]]:
        raw_interval = request.interval or (request.options or {}).get("interval")
        if not raw_interval:
            raise DataSourceError("Historical requests require an interval")
        interval = _normalize_requested_interval(str(raw_interval))
        if not interval:
            raise DataSourceError(
                f"Unsupported historical interval: {raw_interval}"
            )
        # Extract optional parameters from request options
        options = request.options or {}
        start_opt = options.get("start")
        end_opt = options.get("end")
        source_opt = options.get("source")
        force_ib_opt = options.get("force_ib")

        def _to_datetime(value: Any) -> datetime | None:
            if value is None:
                return None
            if isinstance(value, datetime):
                moment = value
            elif isinstance(value, (int, float)):
                try:
                    moment = datetime.fromtimestamp(float(value), tz=timezone.utc)
                except Exception:
                    return None
            elif isinstance(value, str):
                text = value.strip()
                if not text:
                    return None
                if text.endswith("Z"):
                    text = text[:-1] + "+00:00"
                try:
                    moment = datetime.fromisoformat(text)
                except ValueError:
                    return None
            else:
                return None
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            else:
                moment = moment.astimezone(timezone.utc)
            return moment
        key = (request.symbol, str(interval))
        now_mono = time.monotonic()
        # Global throttle via Redis to coordinate across processes
        throttle_key = f"{self._backoff_prefix}:{request.symbol}:{str(interval)}"
        try:
            client = await self._redis_manager.get_client()
            raw = await client.get(throttle_key)
        except Exception:
            raw = None
        if raw is not None:
            try:
                import json
                import time as _time
                payload = json.loads(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw))
                next_allowed_wall = float(payload.get("next_allowed", 0.0))
                if _time.time() < next_allowed_wall:
                    raise DataSourceError("historical backoff active")
            except Exception:
                # Malformed payload; ignore and proceed
                pass
        # Local backoff guard
        state = self._history_backoff.get(key)
        if state is not None:
            attempt, next_allowed = state
            if next_allowed is not None and now_mono < next_allowed:
                raise DataSourceError("historical backoff active")

        try:
            response = await self._client.fetch_historical(
                symbol=request.symbol,
                timeframe=str(interval),
                start=_to_datetime(start_opt),
                end=_to_datetime(end_opt),
                source=str(source_opt).strip() if isinstance(source_opt, str) and source_opt.strip() else None,
                force_ib=force_ib_opt if isinstance(force_ib_opt, bool) else None,
            )
            if getattr(response, "count", 0) <= 0:
                availability = None
                try:
                    availability = await self._client.fetch_availability(
                        symbol=request.symbol,
                        timeframe=str(interval),
                        refresh=False,
                    )
                except Exception:
                    availability = None
                if availability is None or getattr(availability, "status", "") != "ready" or getattr(
                    availability, "pending_backfill", False
                ):
                     # Allow strategies to proceed with live data even if history is incomplete
                     return []
        except MarketDataServiceUnavailable as exc:
            attempt = (self._history_backoff.get(key, (0, 0.0))[0] + 1)
            delay = min(300.0, 5.0 * (2 ** (attempt - 1)))
            self._history_backoff[key] = (attempt, now_mono + delay)
            # Persist shared backoff window in Redis
            try:
                import json
                import time as _time
                client = await self._redis_manager.get_client()
                next_allowed_wall = _time.time() + delay
                await client.setex(
                    throttle_key,
                    int(delay) + 1,
                    json.dumps({"attempt": attempt, "next_allowed": next_allowed_wall}),
                )
            except Exception:
                pass
            message = (str(exc) or "Market data service unavailable")
            raise DataSourceError(message) from exc
        except MarketDataServiceResponseError as exc:
            # Preserve actionable details from the downstream service in the unified error
            attempt = (self._history_backoff.get(key, (0, 0.0))[0] + 1)
            delay = min(300.0, 5.0 * (2 ** (attempt - 1)))
            self._history_backoff[key] = (attempt, now_mono + delay)
            try:
                import json
                import time as _time
                client = await self._redis_manager.get_client()
                next_allowed_wall = _time.time() + delay
                await client.setex(
                    throttle_key,
                    int(delay) + 1,
                    json.dumps({"attempt": attempt, "next_allowed": next_allowed_wall}),
                )
            except Exception:
                pass
            message = str(exc.detail) if exc.detail is not None else "Historical market data request failed"
            raise DataSourceError(message) from exc
        except Exception as exc:  # pragma: no cover - defensive guard
            raise DataSourceError(f"Failed to load historical market data: {exc}") from exc
        if not isinstance(response, MarketDataRangeResponse):
            return []
        symbol = (response.symbol or request.symbol or "").upper()
        history: list[Mapping[str, Any]] = []
        for item in response.items:
            if not isinstance(item, MarketDataBarPayload):
                continue
            payload = {
                "symbol": symbol,
                "interval": str(interval),
                "start": item.timestamp.isoformat(),
                "open": item.open,
                "high": item.high,
                "low": item.low,
                "close": item.close,
                "volume": item.volume or 0.0,
                "is_closed": True,
            }
            history.append(payload)
        if history:
            self._history_backoff.pop(key, None)
            # Clear shared backoff key on success
            try:
                client = await self._redis_manager.get_client()
                await client.delete(throttle_key)
            except Exception:
                pass
        else:
            attempt = (self._history_backoff.get(key, (0, 0.0))[0] + 1)
            delay = min(300.0, 5.0 * (2 ** (attempt - 1)))
            self._history_backoff[key] = (attempt, now_mono + delay)
            try:
                import json
                import time as _time
                client = await self._redis_manager.get_client()
                next_allowed_wall = _time.time() + delay
                await client.setex(
                    throttle_key,
                    int(delay) + 1,
                    json.dumps({"attempt": attempt, "next_allowed": next_allowed_wall}),
                )
            except Exception:
                pass
        return history

    async def subscribe(
        self, request: DataSubscriptionRequest
    ) -> DataSubscriptionToken:
        identifier = uuid4().hex
        token = DataSubscriptionToken(
            channel=request.channel,
            symbol=request.symbol,
            identifier=identifier,
            options=request.options,
        )
        async with self._subscriptions_lock:
            self._subscriptions[identifier] = request
        return token

    async def unsubscribe(self, token: DataSubscriptionToken) -> None:
        async with self._subscriptions_lock:
            self._subscriptions.pop(token.identifier, None)

    def set_base_url_resolver(
        self, resolver: Callable[[], Awaitable[str | None]] | None
    ) -> None:
        """Proxy resolver updates to the underlying market data client."""

        try:
            self._client.set_base_url_resolver(resolver)
        except Exception:  # pragma: no cover - defensive guard
            LOGGER.debug("Failed to set base URL resolver on market data client")

    async def aclose(self) -> None:
        """Close managed resources."""

        await self._client.aclose()
        self.event_bus.close()
