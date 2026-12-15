"""Client compatible with the current IBAsyncClient service-facing surface."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping
from uuid import uuid4

import httpx

from ati_shared_sdk.common.trade_update import TradeUpdate
from ati_shared_sdk.redis_client.manager import RedisClientManager
from ati_shared_sdk.redis_client.pubsub import PubSubChannel, PubSubListener
from ati_shared_sdk.shared.service_config import ServiceConfigResolver

from .dto import (
    AccountSummaryItem,
    BrokerFundamentalReport,
    BrokerHistoricalNewsItem,
    BrokerHistoricalNewsRequest,
    BrokerNewsProvider,
    FutureOrderRequest,
    HistoricalBar,
    HistoricalTickBidAsk,
    HistoricalTickLast,
    OptionOrderRequest,
    OrderResult,
    PositionItem,
    RealTimePrice,
    ScreenerDiscoveryRequest,
    ScreenerSnapshot,
    StockOrderRequest,
    TickByTickBidAsk,
    TickByTickLast,
    TickByTickMidPoint,
    dataclass_from_payload,
    dataclass_to_payload,
    parse_datetime,
    screener_snapshot_from_payload,
    trade_update_from_payload,
)
from .errors import (
    BrokerCapabilityError,
    BrokerConnectionError,
    BrokerContractError,
    BrokerError,
    BrokerOrderError,
    options_trading_not_supported,
)
from .options_client import OptionsReadClientMixin


LOGGER = logging.getLogger(__name__)
LAST_REPLAY_TIMEOUT = 1.5
LAST_REPLAY_MAX_AGE = timedelta(seconds=4)


async def _renew_stream_owner(client: "BrokerRunnerClient", stream_id: str, owner_id: str) -> None:
    try:
        await client._post(
            f"/broker/streams/{stream_id}/heartbeat", {"owner_id": owner_id}
        )
    except BrokerError as exc:
        # Runner restarts invalidate its in-memory stream owners. This exact
        # lease rejection requires a new stream, not a permission/source change.
        if exc.code != "broker_stream_owner_not_found":
            raise
        raise BrokerError(
            str(exc), code=exc.code, details={**exc.details, "recovery": "RECONNECT_STREAM"}
        ) from exc


class _RemoteStream:
    def __init__(
        self,
        *,
        client: "BrokerRunnerClient",
        stream_id: str,
        req_id: int | None,
        listener: PubSubListener,
        item_cls: type[Any] | None,
        owner_id: str | None = None,
        heartbeat_timeout_seconds: float | None = None,
        replayable: bool = False,
    ) -> None:
        self._client = client
        self._stream_id = stream_id
        self._listener = listener
        self._item_cls = item_cls
        self.req_id = req_id
        self._closed = False
        self.last_sequence: int | None = None
        self.last_envelope: Mapping[str, Any] | None = None
        self._owner_id = owner_id
        self._replayable = replayable and bool(owner_id)
        self._replay_buffer: deque[Mapping[str, Any]] = deque()
        self._heartbeat_interval = (
            max(1.0, float(heartbeat_timeout_seconds) / 3.0)
            if owner_id and heartbeat_timeout_seconds
            else None
        )
        self._heartbeat_task = (
            asyncio.create_task(self._heartbeat_loop())
            if self._heartbeat_interval is not None
            else None
        )

    def __aiter__(self) -> "_RemoteStream":
        return self

    async def __anext__(self) -> Any:
        while True:
            message = (self._replay_buffer.popleft() if self._replay_buffer else await self._next_message())
            if isinstance(message, Mapping):
                if self._replayable and type(message.get("sequence")) is int:
                    if message.get("stream_id") != self._stream_id:
                        raise BrokerError("Native Last envelope belongs to another stream",
                                          code="broker_last_stream_identity_changed")
                    expected = (self.last_sequence or 0) + 1
                    actual = message["sequence"]
                    if actual > 0 and actual < expected:
                        continue  # A buffered event can also arrive through pub/sub.
                    if actual > expected:
                        await self._recover_last(expected, actual, message)
                        continue
                self._accept_envelope(message)
            payload = message.get("payload") if isinstance(message, Mapping) else message
            if isinstance(message, Mapping) and message.get("event_kind") == "status":
                status = str(payload.get("status") or "") if isinstance(payload, Mapping) else ""
                if status == "CANCELLED":
                    raise StopAsyncIteration
                if status == "RETRYING":
                    continue
                error = payload.get("error") if isinstance(payload, Mapping) else None
                raise BrokerError(
                    str(error.get("message") or "Broker stream failed") if isinstance(error, Mapping) else "Broker stream failed",
                    code=str(error.get("code") or "broker_stream_error") if isinstance(error, Mapping) else "broker_stream_error",
                    details=(error.get("details") if isinstance(error, Mapping) and isinstance(error.get("details"), Mapping) else {}),
                )
            if self._item_cls is not None and isinstance(payload, Mapping):
                if self._item_cls is ScreenerSnapshot:
                    return screener_snapshot_from_payload(payload)
                return dataclass_from_payload(self._item_cls, payload)
            return payload

    async def _recover_last(self, expected: int, actual: int, following: Mapping[str, Any]) -> None:
        try:
            async with asyncio.timeout(LAST_REPLAY_TIMEOUT):
                response = await self._client._post(
                    f"/broker/streams/{self._stream_id}/last-replay",
                    {"owner_id": self._owner_id, "first": expected, "last": actual - 1},
                )
            events = response["events"]
            if (not isinstance(events, list) or len(events) != actual - expected
                    or any(not isinstance(item, Mapping) or item.get("stream_id") != self._stream_id
                           or type(item.get("sequence")) is not int or item["sequence"] != sequence
                           or item.get("event_kind") != "data"
                           for sequence, item in enumerate(events, expected))):
                raise ValueError("Last replay sequence or source is incomplete")
            now = datetime.now(timezone.utc)
            if any(not timedelta(0) <= now - datetime.fromisoformat(item["payload"]["time"]) <= LAST_REPLAY_MAX_AGE
                   for item in events):
                raise ValueError("Last replay is outside the live evidence window")
        except (BrokerError, httpx.TransportError, TimeoutError, ArithmeticError, KeyError, TypeError, ValueError) as error:
            raise BrokerError(
                "The native trade stream has an unrecovered sequence gap",
                code="broker_last_replay_unavailable",
                details={"streamId": self._stream_id, "expected": expected, "actual": actual},
            ) from error
        self._replay_buffer.extend(events)
        self._replay_buffer.append(following)
        LOGGER.info("Recovered %s native Last events for stream %s", len(events), self._stream_id)

    async def _next_message(self) -> Any:
        if self._closed:
            raise StopAsyncIteration
        heartbeat = self._heartbeat_task
        if heartbeat is None:
            return await self._listener.__anext__()
        # A dead owner can never publish another Redis message. Surface the
        # heartbeat failure to the blocked consumer so its normal reconnect
        # path can acquire a new owner without waiting for a manual restart.
        message = asyncio.create_task(self._listener.__anext__())
        try:
            done, _ = await asyncio.wait(
                (message, heartbeat), return_when=asyncio.FIRST_COMPLETED
            )
            if heartbeat in done:
                if self._closed:
                    raise StopAsyncIteration
                heartbeat.result()
                raise StopAsyncIteration
            return message.result()
        finally:
            if not message.done():
                message.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await message

    def _accept_envelope(self, envelope: Mapping[str, Any]) -> None:
        raw_sequence = envelope.get("sequence")
        if raw_sequence is None:
            return
        try:
            sequence = int(raw_sequence)
        except (TypeError, ValueError) as exc:
            raise BrokerError(
                "Broker stream envelope sequence is invalid",
                code="screeners_stream_sequence_invalid",
            ) from exc
        if sequence <= 0:
            raise BrokerError(
                "Broker stream envelope sequence is invalid",
                code="screeners_stream_sequence_invalid",
            )
        if self.last_sequence is not None and sequence != self.last_sequence + 1:
            raise BrokerError(
                (
                    "Broker stream sequence gap: expected "
                    f"{self.last_sequence + 1}, got {sequence}"
                ),
                code="screeners_stream_sequence_gap",
                details={
                    "streamId": self._stream_id,
                    "expected": self.last_sequence + 1,
                    "actual": sequence,
                },
            )
        self.last_sequence = sequence
        self.last_envelope = envelope

    async def _heartbeat_loop(self) -> None:
        try:
            while not self._closed and self._heartbeat_interval is not None:
                await asyncio.sleep(self._heartbeat_interval)
                if self._closed:
                    return
                await _renew_stream_owner(self._client, self._stream_id, self._owner_id)
        except asyncio.CancelledError:
            raise

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        heartbeat_task = self._heartbeat_task
        self._heartbeat_task = None
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await heartbeat_task
        with suppress(Exception):
            await self._listener.aclose()
        with suppress(Exception):
            await self._client._delete(f"/broker/streams/{self._stream_id}")


class BrokerRunnerClient(OptionsReadClientMixin):
    """REST/pubsub client exposing the broker adapter surface to services."""

    def __init__(
        self,
        resolver: ServiceConfigResolver,
        *,
        redis_manager: RedisClientManager | None = None,
        timeout: float = 20.0,
        market_data_timeout: float | None = None,
        explicit_channels: Mapping[str, str] | None = None,
        options_service_token: str | None = None,
    ) -> None:
        self._resolver = resolver
        self._redis_manager = redis_manager
        self._timeout = timeout
        if options_service_token is not None and (len(options_service_token) < 32 or
                any(ord(char) <= 32 or ord(char) >= 127 for char in options_service_token)):
            raise ValueError("Options service token must contain at least 32 visible ASCII characters")
        self._options_service_token = options_service_token
        self._market_data_timeout = (
            max(float(market_data_timeout), float(timeout))
            if market_data_timeout is not None
            else float(timeout)
        )
        self._client: httpx.AsyncClient | None = None
        self._base_url: str | None = None
        self._trade_update_handler: Callable[[TradeUpdate], Awaitable[None]] | None = None
        self._position_update_handler: Callable[[list[PositionItem]], Awaitable[None]] | None = None
        self._account_update_handler: Callable[[list[AccountSummaryItem]], Awaitable[None]] | None = None
        self._connection_listeners: list[
            Callable[[str, Mapping[str, Any]], Awaitable[None] | None]
        ] = []
        self._resub_tasks: list[Callable[[], Awaitable[None]]] = []
        self._resub_lock = asyncio.Lock()
        self._resub_task: asyncio.Task[None] | None = None
        self._event_tasks: list[asyncio.Task[None]] = []
        self._pubsub = PubSubChannel(redis_manager) if redis_manager is not None else None
        self._explicit_channels = dict(explicit_channels or {})

    @property
    def is_connected(self) -> bool:
        return True

    @property
    def client_id(self) -> int:
        return 0

    async def start(self) -> None:
        # Broker Runner owns the underlying broker connection lifecycle.  A
        # consumer starting its REST/pubsub client must only verify that the
        # runner is reachable; calling /broker/connect here makes every
        # dependent service request an IB connection from the runner.
        await self.ensure_connected()
        self._ensure_event_tasks()

    async def close(self) -> None:
        for task in list(self._event_tasks):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self._event_tasks.clear()
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()

    async def connect(self) -> None:
        await self._post("/broker/connect", {})

    async def disconnect(self, reason: str | None = None) -> None:
        await self._post("/broker/disconnect", {"reason": reason})

    async def reconnect(self, *, reason: str | None = None) -> None:
        await self._post("/broker/reconnect", {"reason": reason})

    async def ensure_connected(self) -> None:
        await self.read_connection_state()

    async def read_connection_state(self) -> Mapping[str, Any]:
        return await self._get("/broker/connection")

    def connection_state_snapshot(self) -> Mapping[str, Any]:
        return {"connected": True, "adapter": "broker-runner"}

    async def get_manifest(self) -> Mapping[str, Any]:
        return await self._get("/broker/manifest")

    async def get_capabilities(self) -> Mapping[str, Any]:
        return await self._get("/broker/capabilities")

    async def get_scanner_parameters(self) -> str:
        payload = await self._get("/broker/scanner/parameters")
        xml = payload.get("xml") if isinstance(payload, Mapping) else None
        if not isinstance(xml, str) or not xml.strip():
            raise BrokerContractError("Broker Runner returned no scanner parameter XML")
        return xml

    def set_trade_update_handler(
        self, handler: Callable[[TradeUpdate], Awaitable[None]] | None
    ) -> None:
        self._trade_update_handler = handler
        self._ensure_event_tasks()

    def set_position_update_handler(
        self, handler: Callable[[list[PositionItem]], Awaitable[None]] | None
    ) -> None:
        self._position_update_handler = handler
        self._ensure_event_tasks()

    def set_account_update_handler(
        self, handler: Callable[[list[AccountSummaryItem]], Awaitable[None]] | None
    ) -> None:
        self._account_update_handler = handler
        self._ensure_event_tasks()

    def add_connection_listener(
        self, listener: Callable[[str, Mapping[str, Any]], Awaitable[None] | None]
    ) -> None:
        self._connection_listeners.append(listener)
        self._ensure_event_tasks()

    def remove_connection_listener(
        self, listener: Callable[[str, Mapping[str, Any]], Awaitable[None] | None]
    ) -> None:
        with suppress(ValueError):
            self._connection_listeners.remove(listener)

    def add_resub_task(self, coro_factory: Callable[[], Awaitable[None]]) -> None:
        self._resub_tasks.append(coro_factory)
        # A resubscription callback is driven by Broker Runner connection-state
        # events.  Services such as market-data may not register any of the
        # trade/account handlers, so registering this callback must itself
        # start the Redis event listeners.
        self._ensure_event_tasks()

    async def get_account_summary(self, account: str | None = None) -> list[AccountSummaryItem]:
        payload = await self._get("/broker/account/summary", params={"account": account})
        return [dataclass_from_payload(AccountSummaryItem, item) for item in payload]

    async def get_performance_account_scope(self, *, internal_token: str) -> dict[str, Any]:
        """Verified persisted reporting identity, independent of broker connectivity."""
        client = await self._ensure_client()
        response = await client.get("/broker/account/performance-scope", headers={
            "X-Broker-Admin-Token": internal_token, "X-Service-Identity": "orders-service",
        })
        return self._handle_response(response)

    async def get_account_pnl(
        self,
        account: str | None = None,
        *,
        model_code: str | None = None,
        timeout: float = 5.0,
    ) -> dict[str, float | None] | None:
        return await self._get(
            "/broker/account/pnl",
            params={"model_code": model_code, "timeout": timeout},
        )

    async def get_positions(self) -> list[PositionItem]:
        payload = await self._get("/broker/account/positions")
        return [dataclass_from_payload(PositionItem, item) for item in payload]

    async def place_stock_order(self, request: StockOrderRequest) -> OrderResult:
        return dataclass_from_payload(
            OrderResult,
            await self._post_order("/broker/orders/stock", dataclass_to_payload(request), timeout=request.adapter_parameters.get("executionRequestTimeoutSeconds")),
        )

    async def prepare_perpetual_order(self, payload: Mapping[str, Any]):
        return await self._post('/broker/execution/perpetual/prepare', dict(payload))

    async def place_order_v2(self, payload: Mapping[str, Any], *, execution_purpose: str | None = None,
                             timeout: float | None = None) -> Mapping[str, Any]:
        """Submit a broker-neutral V2 order through the active Runner."""

        headers = {'X-Execution-Purpose': execution_purpose} if execution_purpose is not None else None
        result = await self._post_order("/broker/v2/orders", payload, headers=headers, timeout=timeout)
        if not isinstance(result, Mapping):
            raise BrokerContractError("Broker Runner returned an invalid V2 order update")
        return dict(result)

    async def cancel_order_v2(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        """Cancel a broker-neutral V2 order through the active Runner."""

        result = await self._post("/broker/v2/orders/cancel", payload)
        if not isinstance(result, Mapping):
            raise BrokerContractError("Broker Runner returned an invalid V2 cancel update")
        return dict(result)

    async def crypto_strategy_market(self, market: Mapping[str, Any]) -> dict[str, Any]:
        result = await self._post("/broker/execution/crypto-strategy-market", market)
        if not isinstance(result, Mapping):
            raise BrokerContractError("Broker Runner returned an invalid crypto market state")
        return dict(result)

    async def recover_crypto_strategy_order(self, payload: Mapping[str, Any]) -> None:
        await self._post("/broker/execution/crypto-strategy-order-recovery", payload)

    async def market_metadata_v2(
        self, execution_target_id: str | None = None
    ) -> list[Mapping[str, Any]]:
        result = await self._get(
            "/broker/v2/market-metadata",
            params={"executionTargetId": execution_target_id},
        )
        if not isinstance(result, list) or not all(
            isinstance(item, Mapping) for item in result
        ):
            raise BrokerContractError("Broker Runner returned invalid V2 market metadata")
        return [dict(item) for item in result]

    async def market_data_objects_v1(
        self, market_data_target_id: str | None = None
    ) -> list[Mapping[str, Any]]:
        result = await self._get(
            "/broker/v2/market-data-objects",
            params={"marketDataTargetId": market_data_target_id},
        )
        if not isinstance(result, list) or not all(
            isinstance(item, Mapping) for item in result
        ):
            raise BrokerContractError("Broker Runner returned invalid market-data objects")
        return [dict(item) for item in result]

    async def position_risk_v1(
        self, execution_target_id: str | None = None
    ) -> list[Mapping[str, Any]]:
        result = await self._get(
            "/broker/v2/position-risk",
            params={"executionTargetId": execution_target_id},
        )
        if not isinstance(result, list) or not all(
            isinstance(item, Mapping) for item in result
        ):
            raise BrokerContractError("Broker Runner returned invalid position risk")
        return [dict(item) for item in result]

    async def funding_ledger_v1(
        self, execution_target_id: str | None = None
    ) -> list[Mapping[str, Any]]:
        result = await self._get(
            "/broker/v2/funding-ledger",
            params={"executionTargetId": execution_target_id},
        )
        if not isinstance(result, list) or not all(
            isinstance(item, Mapping) for item in result
        ):
            raise BrokerContractError("Broker Runner returned invalid funding ledger")
        return [dict(item) for item in result]

    async def place_future_order(self, request: FutureOrderRequest) -> OrderResult:
        return dataclass_from_payload(
            OrderResult,
            await self._post_order("/broker/orders/future", dataclass_to_payload(request), timeout=request.adapter_parameters.get("executionRequestTimeoutSeconds")),
        )

    async def place_option_order(self, request: OptionOrderRequest) -> OrderResult:
        return dataclass_from_payload(
            OrderResult,
            await self._post_order("/broker/orders/option", dataclass_to_payload(request), timeout=request.adapter_parameters.get("executionRequestTimeoutSeconds")),
        )

    async def cancel_order(self, order_id: int | str) -> None:
        await self._post(f"/broker/orders/{order_id}/cancel", {})

    async def request_open_orders(self) -> list[TradeUpdate]:
        payload = await self._get("/broker/orders/open")
        return [trade_update_from_payload(item) for item in payload]

    async def request_executions(self, since: datetime | str | None = None) -> list[TradeUpdate]:
        payload = await self._get("/broker/orders/executions", params={"since": since})
        return [trade_update_from_payload(item) for item in payload]

    async def request_completed_orders(self) -> list[TradeUpdate]:
        payload = await self._get("/broker/orders/completed")
        return [trade_update_from_payload(item) for item in payload]

    async def qualify_contract(self, contract: Mapping[str, Any] | Any) -> dict[str, Any] | Any:
        payload = await self._post("/broker/contracts/qualify", _contract_payload(contract))
        return _contract_result(payload, like=contract)

    async def check_trading_gate(self) -> dict[str, Any]:
        return await self._get('/broker/execution/trading-gate')

    async def prepare_execution(self, *, contract: Mapping[str, Any], instrument_id: str,
                                side: str, position_effect: str,
                                preferences: Mapping[str, Any] | None = None,
                                explicit_entry_type: str | None = None,
                                explicit_limit_price: float | None = None) -> dict[str, Any]:
        return await self._post('/broker/execution/prepare', {
            'contract': dict(contract), 'instrument_id': instrument_id,
            'side': side, 'position_effect': position_effect,
            'preferences': dict(preferences) if preferences is not None else None,
            **({'explicit_entry_type': explicit_entry_type, 'explicit_limit_price': explicit_limit_price}
               if explicit_entry_type is not None else {}),
        })

    async def request_contract_details(self, contract: Mapping[str, Any] | Any) -> list[dict[str, Any]]:
        return await self._post("/broker/contracts/details", _contract_payload(contract))

    async def request_session_calendar(self, contract, *, symbol, session, session_profile=None, timestamp):
        return await self._post('/broker/contracts/session-calendar',dict(contract=_contract_payload(contract),
            symbol=symbol,session=session,session_profile=session_profile,timestamp=timestamp.isoformat()))

    async def request_option_parameters(
        self, *, symbol: str, con_id: int, sec_type: str = "STK", exchange: str = ""
    ) -> list[dict[str, Any]]:
        raise options_trading_not_supported()

    async def request_scanner_parameters(self) -> str:
        payload = await self._get("/broker/scanner/parameters")
        return str(payload.get("xml", ""))

    async def request_scanner_data(
        self,
        payload: Mapping[str, Any],
        *,
        tag_filters: Any = None,
        stream_seconds: float | None = None,
    ) -> list[dict[str, Any]]:
        return await self._post(
            "/broker/scanner/data",
            {
                "payload": dict(payload),
                "tag_filters": tag_filters,
                "stream_seconds": stream_seconds,
            },
        )

    async def stream_scanner_data(
        self,
        request: ScreenerDiscoveryRequest,
    ) -> AsyncIterator[ScreenerSnapshot]:
        owner_id = f"broker-runner-client:{uuid4().hex}"
        handle = await self._post(
            "/broker/streams/scanner",
            {
                "owner_id": owner_id,
                "heartbeat_timeout_seconds": 90.0,
                "request": dataclass_to_payload(request),
            },
            timeout=self._market_data_timeout,
        )
        return await self._remote_stream(handle, ScreenerSnapshot)

    async def request_news_providers(self) -> list[BrokerNewsProvider]:
        payload = await self._get("/broker/news/providers")
        return [
            dataclass_from_payload(BrokerNewsProvider, item)
            for item in payload.get("items", ())
            if isinstance(item, Mapping)
        ]

    async def request_historical_news(
        self,
        request: BrokerHistoricalNewsRequest,
    ) -> list[BrokerHistoricalNewsItem]:
        payload = await self._post(
            "/broker/news/historical",
            dataclass_to_payload(request),
            timeout=self._market_data_timeout,
        )
        result: list[BrokerHistoricalNewsItem] = []
        for item in payload.get("items", ()):
            if not isinstance(item, Mapping):
                continue
            published_at = parse_datetime(item.get("published_at"))
            if published_at is None:
                continue
            result.append(
                BrokerHistoricalNewsItem(
                    article_id=str(item.get("article_id") or ""),
                    provider_code=str(item.get("provider_code") or ""),
                    published_at=published_at,
                    headline=str(item.get("headline") or "").strip() or None,
                )
            )
        return result

    async def request_fundamental_report(
        self,
        contract: Mapping[str, Any] | Any,
        *,
        report_type: str,
    ) -> BrokerFundamentalReport:
        payload = await self._post(
            "/broker/fundamentals/report",
            {"contract": _contract_payload(contract), "report_type": report_type},
            timeout=self._market_data_timeout,
        )
        received_at = parse_datetime(payload.get("received_at"))
        if received_at is None:
            raise BrokerError(
                "Broker runner returned an invalid fundamental report timestamp",
                code="screener_fundamental_payload_invalid",
            )
        return BrokerFundamentalReport(
            report_type=str(payload.get("report_type") or ""),
            content=str(payload.get("content") or ""),
            received_at=received_at,
        )

    async def request_market_snapshot(
        self,
        contract: Mapping[str, Any] | Any,
        *,
        generic_tick_list: str = "",
        snapshot_timeout: float | None = None,
    ) -> dict[str, Any]:
        return await self._post(
            "/broker/market/snapshot",
            {
                "contract": _contract_payload(contract),
                "generic_tick_list": generic_tick_list,
                "snapshot_timeout": snapshot_timeout,
            },
        )

    async def request_option_snapshot(
        self, contract: Mapping[str, Any] | Any, *, snapshot_timeout: float | None = None
    ) -> dict[str, Any]:
        raise options_trading_not_supported()

    async def request_option_greeks(
        self, contract: Mapping[str, Any] | Any, *, snapshot_timeout: float | None = None
    ) -> dict[str, Any]:
        raise options_trading_not_supported()

    async def get_historical_data(
        self,
        contract: Mapping[str, Any] | Any,
        *,
        end_datetime: datetime | str | None = None,
        duration: str = "1 D",
        bar_size: str = "1 min",
        what_to_show: str = "TRADES",
        use_rth: bool = True,
    ) -> list[HistoricalBar]:
        payload = await self._post(
            "/broker/market/historical-bars",
            {
                "contract": _contract_payload(contract),
                "end_datetime": _datetime_payload(end_datetime),
                "duration": duration,
                "bar_size": bar_size,
                "what_to_show": what_to_show,
                "use_rth": use_rth,
            },
            timeout=self._market_data_timeout,
        )
        return [dataclass_from_payload(HistoricalBar, item) for item in payload]

    async def get_historical_ticks(
        self,
        contract: Mapping[str, Any] | Any,
        *,
        start_datetime: datetime | str | None = None,
        end_datetime: datetime | str | None = None,
        number_of_ticks: int = 1000,
        what_to_show: str = "MIDPOINT",
        use_rth: bool = False,
        ignore_size: bool = False,
    ) -> list[HistoricalTickBidAsk | HistoricalTickLast]:
        payload = await self._post(
            "/broker/market/historical-ticks",
            {
                "contract": _contract_payload(contract),
                "start_datetime": _datetime_payload(start_datetime),
                "end_datetime": _datetime_payload(end_datetime),
                "number_of_ticks": number_of_ticks,
                "what_to_show": what_to_show,
                "use_rth": use_rth,
                "ignore_size": ignore_size,
            },
            timeout=self._market_data_timeout,
        )
        result: list[HistoricalTickBidAsk | HistoricalTickLast] = []
        for item in payload:
            if "bid_price" in item:
                result.append(dataclass_from_payload(HistoricalTickBidAsk, item))
            else:
                result.append(dataclass_from_payload(HistoricalTickLast, item))
        return result

    async def stream_historical_bars(
        self,
        contract: Mapping[str, Any] | Any,
        *,
        end_datetime: datetime | str | None = None,
        duration: str = "1 D",
        bar_size: str = "1 min",
        what_to_show: str = "TRADES",
        use_rth: bool = True,
        keep_up_to_date: bool = True,
        emit_history: bool = False,
        include_open: bool = False,
    ) -> AsyncIterator[HistoricalBar]:
        # The runner can publish the bootstrap bar immediately after creating
        # the stream.  Activate it only after this client has attached its
        # Redis listener, otherwise that first bar is lost and long-period
        # subscriptions can appear idle until the next close.
        owner_id = f"broker-runner-client:{uuid4().hex}"
        handle = await self._post(
            "/broker/streams/historical-bars",
            {
                "owner_id": owner_id,
                "heartbeat_timeout_seconds": 90.0,
                "contract": _contract_payload(contract),
                "end_datetime": _datetime_payload(end_datetime),
                "duration": duration,
                "bar_size": bar_size,
                "what_to_show": what_to_show,
                "use_rth": use_rth,
                "keep_up_to_date": keep_up_to_date,
                "emit_history": emit_history,
                **({"include_open": True} if include_open else {}),
            },
            timeout=self._market_data_timeout,
        )
        return await self._remote_stream(handle, HistoricalBar)

    async def stream_real_time_price(
        self, contract: Mapping[str, Any] | Any, *, snapshot: bool = False
    ) -> AsyncIterator[RealTimePrice]:
        # A snapshot may publish its only tick before the HTTP handle returns.
        # Keep its owner inactive until _remote_stream has attached Redis.
        owner_id = f"broker-runner-client:{uuid4().hex}"
        handle = await self._post(
            "/broker/streams/realtime-price",
            {"contract": _contract_payload(contract), "snapshot": snapshot,
             "owner_id": owner_id, "heartbeat_timeout_seconds": 90.0},
            timeout=self._market_data_timeout,
        )
        return await self._remote_stream(handle, RealTimePrice)

    async def stream_tick_by_tick_data(
        self,
        contract: Mapping[str, Any] | Any,
        *,
        tick_type: str = "BidAsk",
        number_of_ticks: int = 0,
        ignore_size: bool = False,
    ) -> AsyncIterator[TickByTickBidAsk | TickByTickLast | TickByTickMidPoint]:
        handle = await self._post(
            "/broker/streams/tick-by-tick",
            {
                "contract": _contract_payload(contract),
                "tick_type": tick_type,
                "number_of_ticks": number_of_ticks,
                "ignore_size": ignore_size,
            },
            timeout=self._market_data_timeout,
        )
        return await self._remote_stream(handle, None)

    async def stream_market_depth(self, contract: Mapping[str, Any] | Any, *, depth: int | None = None):
        await self._post("/broker/streams/dom", {"contract": _contract_payload(contract), "depth": depth})

    async def _remote_stream(self, handle: Mapping[str, Any], item_cls: type[Any] | None):
        owner_id = str(handle.get("owner_id") or "").strip() or None
        listener = None
        try:
            if self._pubsub is None:
                raise BrokerConnectionError("Redis pub/sub is required for broker runner streams")
            listener = await self._pubsub.listen(str(handle["channel"]))
            if owner_id is not None and bool(handle.get("activation_required")):
                await _renew_stream_owner(self, str(handle["stream_id"]), owner_id)
        except BaseException:
            # Cancellation and listener setup failure must release the native
            # request too, including close before the first __anext__ call.
            if listener is not None:
                with suppress(asyncio.CancelledError, Exception):
                    await listener.aclose()
            with suppress(asyncio.CancelledError, Exception):
                await self._delete(f"/broker/streams/{handle['stream_id']}")
            raise
        return _RemoteStream(
            client=self,
            stream_id=str(handle["stream_id"]),
            req_id=handle.get("req_id"),
            listener=listener,
            item_cls=item_cls,
            owner_id=owner_id,
            heartbeat_timeout_seconds=handle.get("heartbeat_timeout_seconds"),
            replayable=handle.get("replayable") is True,
        )

    def _ensure_event_tasks(self) -> None:
        if self._pubsub is None:
            return
        live_tasks: list[asyncio.Task[None]] = []
        live_names: set[str] = set()
        for task in self._event_tasks:
            if task.done():
                if not task.cancelled():
                    with suppress(Exception):
                        task.exception()
                continue
            live_tasks.append(task)
            live_names.add(task.get_name())
        self._event_tasks = live_tasks

        subscriptions = (
            (
                "broker-runner-trade-updates",
                self._listen_trade_updates,
                self._channel("trade_updates", "broker_runner.trade_updates"),
            ),
            (
                "broker-runner-account-summaries",
                self._listen_account_summaries,
                self._channel("account_summaries", "broker_runner.account_summaries"),
            ),
            (
                "broker-runner-position-snapshots",
                self._listen_positions,
                self._channel("position_snapshots", "broker_runner.position_snapshots"),
            ),
            (
                "broker-runner-connection-state",
                self._listen_connection,
                self._channel("connection_state", "broker_runner.connection_state"),
            ),
        )
        for name, listener, channel in subscriptions:
            if name in live_names:
                continue
            self._event_tasks.append(
                asyncio.create_task(listener(channel), name=name)
            )

    async def _listen_trade_updates(self, channel: str) -> None:
        listener = await self._pubsub.listen(channel)  # type: ignore[union-attr]
        async for message in listener:
            handler = self._trade_update_handler
            if handler is not None and isinstance(message, Mapping):
                await handler(trade_update_from_payload(message))

    async def _listen_account_summaries(self, channel: str) -> None:
        listener = await self._pubsub.listen(channel)  # type: ignore[union-attr]
        async for message in listener:
            handler = self._account_update_handler
            if handler is None or not isinstance(message, Mapping):
                continue
            raw_summary = message.get("summary") or []
            items = [
                dataclass_from_payload(AccountSummaryItem, item)
                for item in raw_summary
                if isinstance(item, Mapping)
            ]
            if items:
                await handler(items)

    async def _listen_positions(self, channel: str) -> None:
        listener = await self._pubsub.listen(channel)  # type: ignore[union-attr]
        async for message in listener:
            handler = self._position_update_handler
            if handler is None or not isinstance(message, Mapping):
                continue
            raw_positions = message.get("positions") or []
            positions = [
                dataclass_from_payload(PositionItem, item)
                for item in raw_positions
                if isinstance(item, Mapping)
            ]
            await handler(positions)

    async def _listen_connection(self, channel: str) -> None:
        listener = await self._pubsub.listen(channel)  # type: ignore[union-attr]
        async for message in listener:
            if not isinstance(message, Mapping):
                continue
            state = str(message.get("state") or "")
            for listener_cb in list(self._connection_listeners):
                result = listener_cb(state, message)
                if asyncio.iscoroutine(result):
                    await result
            if state in {"connected", "restored"}:
                self._schedule_resubscribe(reason=f"connection_state:{state}")

    def _schedule_resubscribe(self, *, reason: str) -> None:
        if not self._resub_tasks:
            return
        task = self._resub_task
        if task is not None and not task.done():
            return
        self._resub_task = asyncio.create_task(
            self._resubscribe_after_reconnect(reason=reason),
            name="broker_runner_client.resubscribe",
        )

    async def _resubscribe_after_reconnect(self, *, reason: str) -> None:
        async with self._resub_lock:
            for fn in list(self._resub_tasks):
                try:
                    await fn()
                except Exception as exc:  # pragma: no cover - subscription failure
                    LOGGER.error(
                        "Broker runner resubscribe task failed: %r",
                        exc,
                        extra={"event": "broker_runner_client.resubscribe_failed", "reason": reason},
                    )

    def _channel(self, key: str, default: str) -> str:
        return self._explicit_channels.get(key) or self._resolver.current.channel(key, default) or default

    async def _get(self, path: str, *, params: Mapping[str, Any] | None = None) -> Any:
        client = await self._ensure_client()
        response = await client.get(path, params=_filter_params(params))
        return self._handle_response(response)

    async def _post_order(self, path: str, payload: Mapping[str, Any], *, timeout: float | None = None,
                          headers: Mapping[str, str] | None = None) -> Any:
        kwargs: dict[str, Any] = {}
        if timeout is not None:
            kwargs["timeout"] = timeout
        if headers is not None:
            kwargs["headers"] = headers
        try:
            return await self._post(path, payload, **kwargs)
        except httpx.TransportError as exc:
            # A lost HTTP response cannot prove that the broker rejected the order.
            # The persisted client order id must be reconciled before any retry.
            raise BrokerOrderError("Broker order outcome is unknown; reconcile before retrying",
                                   code="broker_order_outcome_unknown") from exc

    async def _post(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        timeout: float | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        client = await self._ensure_client()
        response = await client.post(
            path,
            json=dataclass_to_payload(payload),
            timeout=timeout if timeout is not None else self._timeout,
            **({"headers": headers} if headers else {}),
        )
        return self._handle_response(response)

    async def _delete(self, path: str) -> Any:
        client = await self._ensure_client()
        response = await client.delete(path)
        return self._handle_response(response)

    async def _ensure_client(self) -> httpx.AsyncClient:
        config = await self._resolver.resolve()
        base_url = config.base_url
        if not base_url:
            raise BrokerConnectionError("Broker runner base URL is not configured")
        if self._client is not None and self._base_url == base_url:
            return self._client
        if self._client is not None:
            await self._client.aclose()
        self._base_url = base_url
        self._client = httpx.AsyncClient(base_url=base_url, timeout=self._timeout)
        return self._client

    @staticmethod
    def _handle_response(response: httpx.Response) -> Any:
        if response.status_code < 400:
            return response.json()
        try:
            payload = response.json()
        except Exception:
            payload = {"message": response.text}
        detail = payload.get("detail", payload) if isinstance(payload, Mapping) else payload
        # Runner's domain guards use the shared error envelope. Keep its code
        # and message instead of turning a precise rejection into an outage.
        if isinstance(detail, Mapping) and isinstance(detail.get("error"), Mapping):
            detail = detail["error"]
        message = detail.get("message") if isinstance(detail, Mapping) else str(detail)
        code = detail.get("code") if isinstance(detail, Mapping) else None
        native_details = detail.get('details') if isinstance(detail, Mapping) else None
        details = {**(dict(native_details) if isinstance(native_details, Mapping) else {}),
                   "status_code": response.status_code, "payload": payload}
        if isinstance(detail, Mapping):
            for key in ("retryable", "correlation_id", "next_action", "field_errors"):
                if key in detail:
                    details[key] = detail[key]
        text = str(message or "Broker runner request failed")
        if code in {
            "dom_not_supported",
            "options_trading_not_supported",
            "unsupported_broker_capability",
        } or (isinstance(code, str) and code.endswith("_not_supported")):
            raise BrokerCapabilityError(text, code=str(code), details=details)
        # HTTP availability does not establish that a native business error
        # permits retry. Preserve the adapter's typed recovery projection.
        if code == "broker_connection_error" or response.status_code == 503 and not code:
            raise BrokerConnectionError(text, details=details)
        if isinstance(code, str) and ("order" in code or response.status_code == 400):
            raise BrokerOrderError(text, code=code, details=details)
        if isinstance(code, str):
            raise BrokerError(text, code=code, details=details)
        raise BrokerConnectionError(text, details=details)


def _filter_params(params: Mapping[str, Any] | None) -> dict[str, Any]:
    return {key: value for key, value in (params or {}).items() if value is not None}


def _datetime_payload(value: datetime | str | None) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _contract_payload(contract: Mapping[str, Any] | Any) -> dict[str, Any]:
    if isinstance(contract, Mapping):
        return {str(key): dataclass_to_payload(value) for key, value in contract.items()}
    fields = (
        "conId",
        "symbol",
        "secType",
        "exchange",
        "primaryExchange",
        "currency",
        "localSymbol",
        "tradingClass",
        "lastTradeDateOrContractMonth",
        "strike",
        "right",
        "multiplier",
        "includeExpired",
        "secIdType",
        "secId",
    )
    payload: dict[str, Any] = {}
    for field in fields:
        value = getattr(contract, field, None)
        if value not in (None, ""):
            payload[field] = dataclass_to_payload(value)
    return payload


def _contract_result(payload: Any, *, like: Any) -> Any:
    from .instrument_query import contract_result
    return contract_result(payload, like=like)
