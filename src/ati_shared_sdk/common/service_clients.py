"""Common service discovery and client binding helpers."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Sequence

from ati_shared_sdk.common.discovery import RedisServiceDiscovery, ServiceDiscovery
from ati_shared_sdk.common.change_signals import ChangeSignals
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.shared.service_config import ServiceConfigResolver

LOGGER = logging.getLogger(__name__)

ClientFactory = Callable[[ServiceConfigResolver], Any]
ClientUpdateCallback = Callable[
    [ServiceDiscovery | None, Mapping[str, Any], Mapping[str, ServiceConfigResolver]],
    Awaitable[None] | None,
]


@dataclass(slots=True, frozen=True)
class DiscoveredServiceClientSpec:
    """Declaration for a service client resolved through service discovery."""

    service_name: str
    state_attr: str
    factory: ClientFactory
    explicit_base_url: str | None = None
    metadata_keys: Sequence[str] = field(
        default_factory=lambda: ("rest_base_url", "api_url", "url")
    )
    channel_prefix: str | None = None
    channels: Mapping[str, str] = field(default_factory=dict)


class DiscoveredServiceClientBootstrap:
    """Bind service clients once Redis-backed discovery becomes available.

    The bootstrapper is intentionally generic: service applications declare only
    the logical service names they need and how to construct their client from a
    resolver. Redis reconnect, discovery object creation, resolver rebinding and
    application-state updates are handled here.
    """

    def __init__(
        self,
        *,
        redis_manager: RedisClientManager | None,
        app_state: Any,
        registry_key: str = "services:registry",
        enabled: bool = True,
        discovery: ServiceDiscovery | None = None,
        specs: Sequence[DiscoveredServiceClientSpec] = (),
        retry_interval: float = 5.0,
        on_update: ClientUpdateCallback | None = None,
        logger: logging.Logger | None = None,
        change_signals=None,
    ) -> None:
        self._redis_manager = redis_manager
        self._app_state = app_state
        self._registry_key = (registry_key or "services:registry").strip()
        self._enabled = bool(enabled)
        self._specs = tuple(specs)
        self._retry_interval = max(0.25, float(retry_interval))
        self._on_update = on_update
        self._logger = logger or LOGGER
        self._discovery: ServiceDiscovery | None = discovery
        self._clients: dict[str, Any] = {}
        self._resolvers: dict[str, ServiceConfigResolver] = {}
        self._stop_event = asyncio.Event()
        self._change_signals = change_signals or (
            ChangeSignals(redis_manager, key=self._registry_key + ':changes') if redis_manager is not None else None)

    @property
    def discovery(self) -> ServiceDiscovery | None:
        return self._discovery

    @property
    def clients(self) -> Mapping[str, Any]:
        return dict(self._clients)

    @property
    def resolvers(self) -> Mapping[str, ServiceConfigResolver]:
        return dict(self._resolvers)

    async def ensure_once(self) -> bool:
        """Try to initialise discovery and bind declared clients once."""

        if not self._enabled:
            return False
        if self._discovery is not None:
            setattr(self._app_state, "service_discovery", self._discovery)
            for spec in self._specs:
                self._bind_spec(spec)
            await self._notify_update()
            return True
        manager = self._redis_manager
        if manager is None:
            return False
        try:
            connected = await manager.ensure_connected()
        except Exception:
            self._logger.warning("Redis connection recovery failed", exc_info=True)
            return False
        if not connected:
            return False
        try:
            client = await manager.get_client()
            setattr(self._app_state, "redis_client", client)
        except Exception:
            self._logger.warning("Redis client unavailable after recovery", exc_info=True)
            return False
        if self._discovery is None:
            self._discovery = RedisServiceDiscovery(
                manager,
                registry_key=self._registry_key,
            )
            setattr(self._app_state, "service_discovery", self._discovery)
        for spec in self._specs:
            self._bind_spec(spec)
        await self._notify_update()
        return True

    async def run_forever(self) -> None:
        """Bind on startup/reconnect and committed registry changes, never poll."""
        if not self._enabled or self._change_signals is None:
            await self.ensure_once()
            await self._stop_event.wait()
            return
        stopped = asyncio.create_task(self._stop_event.wait())
        try:
            while not self._stop_event.is_set():
                try:
                    # Capture before binding, including topology updates that
                    # arrive while dependent service clients are constructed.
                    changes = await self._change_signals.open()
                    await self._bind_notified()
                    while not self._stop_event.is_set():
                        waiting = asyncio.create_task(changes.wait())
                        try:
                            done, _ = await asyncio.wait({waiting, stopped}, return_when=asyncio.FIRST_COMPLETED)
                            if stopped in done:
                                return
                            hints = waiting.result()
                        finally:
                            waiting.cancel()
                            await asyncio.gather(waiting, return_exceptions=True)
                        if any(topic in {'service.registry', 'runtime.resync'} for topic, _ in hints):
                            await self._bind_notified()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self._logger.exception('Discovery notification transport disconnected')
                    # Retry only a failed subscription transport. An idle,
                    # healthy subscription never repeats ensure_once or HTTP.
                    try:
                        async with asyncio.timeout(self._retry_interval):
                            await self._stop_event.wait()
                    except asyncio.TimeoutError:
                        pass
        finally:
            stopped.cancel()
            await asyncio.gather(stopped, return_exceptions=True)

    async def _bind_notified(self):
        try:
            await self.ensure_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            self._logger.exception('Client binding awaits another registry notification')

    def stop(self) -> None:
        self._stop_event.set()

    async def aclose(self) -> None:
        self.stop()
        for client in list(self._clients.values()):
            close = getattr(client, "aclose", None)
            if callable(close):
                try:
                    result = close()
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:
                    self._logger.debug("Failed to close discovered service client", exc_info=True)

    def _bind_spec(self, spec: DiscoveredServiceClientSpec) -> None:
        resolver = self._resolvers.get(spec.state_attr)
        if resolver is None:
            resolver = ServiceConfigResolver(
                spec.service_name,
                discovery=self._discovery,
                metadata_keys=spec.metadata_keys,
                explicit_base_url=spec.explicit_base_url,
                explicit_channel_prefix=spec.channel_prefix,
                explicit_channels=spec.channels,
            )
            self._resolvers[spec.state_attr] = resolver
            setattr(self._app_state, f"{spec.state_attr}_resolver", resolver)
        client = self._clients.get(spec.state_attr)
        if client is None:
            client = spec.factory(resolver)
            self._clients[spec.state_attr] = client
            setattr(self._app_state, spec.state_attr, client)
            return
        endpoint = resolver.endpoint
        setter = getattr(client, "set_base_url_resolver", None)
        if callable(setter) and endpoint is not None:
            try:
                setter(endpoint.resolve)
            except Exception:
                self._logger.debug(
                    "Failed to update resolver for service client %s",
                    spec.state_attr,
                    exc_info=True,
                )

    async def _notify_update(self) -> None:
        if self._on_update is None:
            return
        result = self._on_update(self._discovery, self._clients, self._resolvers)
        if asyncio.iscoroutine(result):
            await result


async def stop_discovered_service_clients(
    task: asyncio.Task[Any] | None,
    bootstrap: DiscoveredServiceClientBootstrap | None,
) -> None:
    """Cancel a discovery bootstrap task and close clients."""

    if bootstrap is not None:
        bootstrap.stop()
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    if bootstrap is not None:
        await bootstrap.aclose()
