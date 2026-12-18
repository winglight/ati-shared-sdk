"""High-level Redis publish/subscribe helpers."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping, Sequence

try:  # pragma: no cover - optional redis dependency
    from redis import exceptions as redis_exceptions
except Exception:  # pragma: no cover - executed when redis is unavailable
    redis_exceptions = None  # type: ignore[assignment]

from .manager import RedisClientManager
from .serialization import deserialize_message, serialize_message

LOGGER = logging.getLogger(__name__)


def _truncate_payload(payload: str, *, max_length: int = 100) -> str:
    """Truncate payloads longer than ``max_length`` characters."""

    if len(payload) <= max_length:
        return payload
    if max_length <= 3:
        return payload[:max_length]
    return payload[: max_length - 3] + "..."


def _is_pattern_channel(channel: str) -> bool:
    return any(token in channel for token in ("*", "?"))


def _is_transport_closed_error(exc: BaseException) -> bool:
    """Return ``True`` when *exc* indicates the Redis connection was closed."""

    if not isinstance(exc, RuntimeError):
        return False
    message = str(exc)
    return "handler is closed" in message or "unable to perform operation" in message


@dataclass
class PubSubListener(AsyncIterator[Any]):
    """Wrapper around a Redis pub/sub listener.

    Exposes the originating event loop so callers can marshal cleanup work onto
    the correct thread.
    """

    _iterator: AsyncIterator[Any]
    pubsub: Any
    loop: asyncio.AbstractEventLoop
    _cleanup: Callable[[], Awaitable[None]]
    _closed: bool = False

    def __aiter__(self) -> "PubSubListener":
        return self

    async def __anext__(self) -> Any:
        return await self._iterator.__anext__()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._cleanup()


class PubSubChannel:
    """Redis publish/subscribe utilities built on top of ``redis.asyncio``."""

    def __init__(
        self,
        manager: RedisClientManager,
        *,
        encoder: Callable[[Mapping[str, Any]], str] = serialize_message,
        decoder: Callable[[Any], Any] = deserialize_message,
        restart_on_reconnect_failure: bool = False,
        reconnect_attempts: int = 6,
        reconnect_initial_delay: float = 0.5,
        reconnect_max_delay: float = 5.0,
        heartbeat_interval: float = 15.0,
        idle_timeout: float = 0.0,
    ) -> None:
        self._manager = manager
        self._encoder = encoder
        self._decoder = decoder
        self._restart_on_reconnect_failure = restart_on_reconnect_failure
        self._reconnect_attempts = reconnect_attempts
        self._reconnect_initial_delay = reconnect_initial_delay
        self._reconnect_max_delay = reconnect_max_delay
        self._heartbeat_interval = heartbeat_interval if heartbeat_interval > 0 else 0.0
        self._idle_timeout = idle_timeout if idle_timeout and idle_timeout > 0 else 0.0

    async def publish(self, channel: str, message: Mapping[str, Any]) -> int:
        """Publish a message to the given channel."""

        client = await self._manager.get_client()
        payload = self._encoder(message)
        truncated_payload = _truncate_payload(payload)
        LOGGER.debug(
            "Publishing to channel %s payload: %s",
            channel,
            truncated_payload,
            extra={"payload": payload},
        )

        if redis_exceptions is not None:  # pragma: no branch - small tuple creation
            timeout_errors: tuple[type[BaseException], ...] = (
                asyncio.TimeoutError,
                redis_exceptions.TimeoutError,
            )
            reconnect_errors: tuple[type[BaseException], ...] = (
                redis_exceptions.ConnectionError,
            )
        else:
            timeout_errors = (asyncio.TimeoutError,)
            reconnect_errors = ()

        try:
            return await client.publish(channel, payload)
        except timeout_errors as exc:
            LOGGER.warning(
                "Redis publish timeout on channel %s: %s - reconnecting",
                channel,
                exc,
            )
            ok = await self._manager.ensure_connected(
                attempts=self._reconnect_attempts,
                initial_delay=self._reconnect_initial_delay,
                max_delay=self._reconnect_max_delay,
            )
            if not ok:
                LOGGER.critical(
                    "Redis connectivity unrecoverable during publish to %s",
                    channel,
                )
                raise RuntimeError(
                    f"Redis connectivity unrecoverable during publish to {channel}"
                ) from exc
            client = await self._manager.get_client()
            return await client.publish(channel, payload)
        except Exception as exc:
            should_reconnect = False
            if reconnect_errors and isinstance(exc, reconnect_errors):
                should_reconnect = True
            elif isinstance(exc, (ConnectionError, BrokenPipeError, ConnectionResetError)):
                should_reconnect = True
            elif _is_transport_closed_error(exc):
                should_reconnect = True

            if should_reconnect:
                LOGGER.warning(
                    "Redis publish connection error on channel %s: %s - reconnecting",
                    channel,
                    exc,
                )
                ok = await self._manager.ensure_connected(
                    attempts=self._reconnect_attempts,
                    initial_delay=self._reconnect_initial_delay,
                    max_delay=self._reconnect_max_delay,
                )
                if not ok:
                    LOGGER.critical(
                        "Redis connectivity unrecoverable during publish to %s",
                        channel,
                    )
                    raise RuntimeError(
                        f"Redis connectivity unrecoverable during publish to {channel}"
                    ) from exc
                client = await self._manager.get_client()
                return await client.publish(channel, payload)

            raise

    async def subscribe(self, channel: str):
        """Subscribe to a channel and return the Redis PubSub object."""

        return await self._subscribe_channels([channel], asyncio.get_running_loop())

    async def _subscribe_channels(self, channels: Sequence[str], loop: asyncio.AbstractEventLoop):
        client = await self._manager.get_pubsub_client()
        pubsub = None
        try:
            pubsub = client.pubsub()
            for channel in channels:
                if _is_pattern_channel(channel):
                    await pubsub.psubscribe(channel)
                    LOGGER.debug("Subscribed to pattern channel %s", channel)
                else:
                    await pubsub.subscribe(channel)
                    LOGGER.debug("Subscribed to channel %s", channel)
        except BaseException:
            # The caller owns a pool reference even when SUBSCRIBE is canceled
            # before the listener can take ownership of the connection.
            await self._safe_close_pubsub(pubsub, loop)
            raise
        return pubsub

    async def listen(self, channel: str | Sequence[str]) -> PubSubListener:
        """Yield decoded messages received from the channel(s)."""

        if isinstance(channel, str):
            channels = [channel]
        else:
            channels = [item for item in channel if isinstance(item, str) and item.strip()]
        if not channels:
            raise ValueError("At least one channel is required for pubsub listen")

        loop = asyncio.get_running_loop()
        pubsub = await self._subscribe_channels(channels, loop)

        cleanup_called = False
        cleanup_lock = asyncio.Lock()

        async def _release_current() -> None:
            nonlocal pubsub
            current, pubsub = pubsub, None
            if current is None:
                return
            try:
                for entry in channels:
                    await self._safe_unsubscribe(current, entry, pattern=_is_pattern_channel(entry))
            finally:
                await self._safe_close_pubsub(current, loop)

        async def _cleanup() -> None:
            nonlocal cleanup_called
            async with cleanup_lock:
                if cleanup_called:
                    return
                cleanup_called = True
            await _release_current()

        async def _start_heartbeat(current_pubsub: Any) -> asyncio.Task[None] | None:
            interval = self._heartbeat_interval
            if interval <= 0:
                return None

            async def _heartbeat_loop() -> None:
                try:
                    while True:
                        await asyncio.sleep(interval)
                        try:
                            await current_pubsub.ping()
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:  # pragma: no cover - heartbeat is best-effort
                            LOGGER.warning(
                                "Redis pubsub heartbeat failed on %s: %s - closing connection to force reconnect",
                                channels,
                                exc,
                            )
                            # Unblock the listener without releasing its shared pool reference.
                            await self._safe_close_pubsub(current_pubsub, loop, release_client=False)
                            return
                except asyncio.CancelledError:
                    raise

            return asyncio.create_task(_heartbeat_loop())

        async def _cancel_heartbeat(task: asyncio.Task[None] | None) -> None:
            if task is None:
                return
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        async def _generator() -> AsyncIterator[Any]:
            # Ensure assignments update the outer-scoped variable rather than
            # creating a new local, preventing UnboundLocalError when we
            # re-create the pubsub on reconnect.
            nonlocal pubsub
            if redis_exceptions is not None:  # pragma: no branch - small tuple creation
                timeout_errors = (
                    asyncio.TimeoutError,
                    redis_exceptions.TimeoutError,
                )
                reconnect_errors = (
                    redis_exceptions.ConnectionError,
                )
            else:
                timeout_errors = (asyncio.TimeoutError,)
                reconnect_errors = ()

            # Small pause used to avoid tight retry loops in adverse conditions.
            retry_pause = 0.25

            heartbeat_task = None
            try:
                if cleanup_called:
                    return
                listener = pubsub.listen()
                heartbeat_task = await _start_heartbeat(pubsub)
                while True:
                    try:
                        async for message in listener:
                            message_type = message.get("type")
                            if message_type not in {"message", "pmessage"}:
                                continue
                            raw_data = message.get("data")
                            if raw_data is None:
                                continue
                            try:
                                data = self._decoder(raw_data)
                            except Exception:
                                LOGGER.exception('Rejected Redis event payload on %s; awaiting next event', channels)
                                continue
                            # if is_pattern and source_channel != channel:
                            #     LOGGER.debug(
                            #         "Received message on %s via pattern %s: %s",
                            #         source_channel,
                            #         channel,
                            #         data,
                            #     )
                            # else:
                            #     LOGGER.debug(
                            #         "Received message on %s: %s", source_channel, data
                            #     )
                            yield data
                        break
                    except asyncio.CancelledError:  # pragma: no cover - cooperative cancel
                        raise
                    except timeout_errors as exc:
                        LOGGER.debug(
                            "Redis pubsub listen timeout on %s: %s - retrying",
                            channels,
                            exc,
                        )
                        listener = pubsub.listen()
                        await asyncio.sleep(retry_pause)
                        continue
                    except Exception as exc:
                        should_reconnect = False
                        if reconnect_errors and isinstance(exc, reconnect_errors):
                            should_reconnect = True
                        elif isinstance(exc, (ConnectionError, BrokenPipeError, ConnectionResetError)):
                            should_reconnect = True
                        elif _is_transport_closed_error(exc):
                            should_reconnect = True

                        if not should_reconnect:
                            LOGGER.error(
                                "Redis subscription rejected on %s: %s",
                                channels,
                                exc,
                                exc_info=True,
                            )
                            raise

                        if should_reconnect:
                            LOGGER.warning(
                                "Redis pubsub connection error on %s: %s - reconnecting",
                                channels,
                                exc,
                            )
                            await _cancel_heartbeat(heartbeat_task)
                            heartbeat_task = None
                            await _release_current()
                            while not cleanup_called:
                                ok = await self._manager.ensure_connected(
                                    attempts=self._reconnect_attempts,
                                    initial_delay=self._reconnect_initial_delay,
                                    max_delay=self._reconnect_max_delay,
                                )
                                if ok:
                                    break
                                LOGGER.critical(
                                    "Redis connectivity unrecoverable during listen on %s",
                                    channels,
                                )
                                if self._restart_on_reconnect_failure:
                                    LOGGER.error(
                                        "restart_on_reconnect_failure requested for %s, "
                                        "but process-level exits are disabled; "
                                        "continuing with backoff retry",
                                        channels,
                                    )
                                await asyncio.sleep(
                                    max(retry_pause, self._reconnect_max_delay)
                                )
                            if cleanup_called:
                                return
                            pubsub = await self._subscribe_channels(channels, loop)
                            if cleanup_called:
                                await _release_current()
                                return
                            listener = pubsub.listen()
                            heartbeat_task = await _start_heartbeat(pubsub)
                            await asyncio.sleep(retry_pause)
                            continue
            finally:
                try:
                    await _cancel_heartbeat(heartbeat_task)
                finally:
                    await _cleanup()

        return PubSubListener(
            _generator(),
            pubsub,
            loop,
            _cleanup,
        )

    async def _safe_close_pubsub(
        self,
        pubsub: Any,
        loop: asyncio.AbstractEventLoop,
        *,
        release_client: bool = True,
    ) -> None:
        try:
            close = getattr(pubsub, "close", None)
            if close is not None:
                result = close()
                if asyncio.iscoroutine(result):
                    await result
        except Exception:  # pragma: no cover - defensive cleanup
            LOGGER.exception("Failed to close pubsub")
        finally:
            if release_client:
                try:
                    await self._manager.close_pubsub_client(loop=loop)
                except Exception:  # pragma: no cover - defensive cleanup
                    LOGGER.exception("Failed to release Redis pubsub client")

    async def _safe_unsubscribe(
        self,
        pubsub: Any,
        channel: str,
        *,
        pattern: bool,
    ) -> None:
        try:
            if pattern:
                await pubsub.punsubscribe(channel)
            else:
                await pubsub.unsubscribe(channel)
        except Exception as exc:  # pragma: no cover - defensive cleanup
            ignore = False
            if redis_exceptions is not None:
                if isinstance(exc, (redis_exceptions.ConnectionError, redis_exceptions.TimeoutError)):
                    ignore = True
            if isinstance(exc, (asyncio.TimeoutError, ConnectionResetError)):
                ignore = True
            if ignore or _is_transport_closed_error(exc):
                LOGGER.warning(
                    "Redis unsubscribe skipped due to closed connection on %s: %s",
                    channel,
                    exc,
                )
            else:
                LOGGER.exception("Failed to unsubscribe from channel %s", channel)
