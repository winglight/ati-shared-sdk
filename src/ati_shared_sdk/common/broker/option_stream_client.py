"""Typed quote streams using the existing Runner/Redis owner lease transport."""

import asyncio
from contextlib import suppress
import anyio

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import OptionQuoteLease, OptionQuoteLeaseControl, OptionQuoteUpdate, QuoteSubscription, option_from_payload
from .options_validation import scope_of
from ..options.errors import OptionDomainError, require

CLOSE_TIMEOUT_SECONDS = 3


async def close_quote_resources(listener, stop):
    """Release this exact owner lease even if listener cleanup fails or stalls."""
    with anyio.CancelScope(shield=True):
        if listener is not None:
            with anyio.move_on_after(CLOSE_TIMEOUT_SECONDS):
                with suppress(Exception, asyncio.CancelledError):
                    await listener.aclose()
        with anyio.move_on_after(CLOSE_TIMEOUT_SECONDS):
            with suppress(Exception, asyncio.CancelledError):
                await stop()


async def settle_read(pending):
    if not pending.done():
        pending.cancel()
    with anyio.CancelScope(shield=True):
        with anyio.move_on_after(CLOSE_TIMEOUT_SECONDS):
            await asyncio.gather(pending, return_exceptions=True)


class OptionRemoteQuotes:
    stream_type = "option_quotes"
    def __init__(self, client, request, lease, listener):
        self.client, self.request, self.lease, self.listener = client, request, lease, listener
        self.closed, self.sequence = False, 0
        self._heartbeat = asyncio.create_task(self._renew())

    def __aiter__(self):
        return self

    async def _control(self, operation):
        return await control(self.client, self.lease, operation)

    async def _renew(self):
        while not self.closed:
            await asyncio.sleep(max(0.1, self.request.lease_seconds / 3))
            await self._control("heartbeat")

    async def __anext__(self):
        if self.closed: raise StopAsyncIteration
        pending = asyncio.create_task(anext(self.listener))
        try:
            done, _ = await asyncio.wait({pending, self._heartbeat}, return_when=asyncio.FIRST_COMPLETED)
            if self._heartbeat in done:
                self._heartbeat.result()
                raise OptionDomainError("OPTION_STREAM_LEASE_LOST", "Quote lease renewal stopped.")
            message = pending.result()
            require(type(message) is dict and message.get("stream_id") == self.lease.subscription_id
                and message.get("stream_type") == self.stream_type and type(message.get("sequence")) is int
                and message["sequence"] == self.sequence + 1, "OPTION_STREAM_GAP", "Quote stream sequence or identity changed.")
            self.sequence = message["sequence"]
            if message.get("event_kind") == "status":
                payload = message.get("payload", {})
                if payload.get("status") == "CANCELLED": raise StopAsyncIteration
                # A native subscription rejection is not a missing packet. In
                # particular, connection limits and entitlements must not enter
                # the automatic transport-reconnect path.
                error = payload.get("error", {})
                if isinstance(error, dict) and isinstance(error.get("code"), str):
                    transient = (payload.get("status") == "RETRYING"
                        or error["code"] == "broker_connection_error"
                        or isinstance(error.get("details"), dict)
                        and error["details"].get("recovery") == "RECONNECT_STREAM")
                    code = "OPTION_STREAM_DISCONNECTED" if transient else error["code"]
                    raise OptionDomainError(code, error.get("message") or "Native quote subscription was rejected.", status=503)
                raise OptionDomainError("OPTION_STREAM_INVALID", "Native quote stream ended without a typed reason.")
            require(message.get("event_kind") == "data", "OPTION_STREAM_INVALID", "Unsupported quote stream event.")
            return self._decode_update(message["payload"])
        except BaseException:
            with anyio.CancelScope(shield=True):
                await settle_read(pending)
                await self.aclose()
            raise
        finally:
            await settle_read(pending)

    async def aclose(self):
        if self.closed: return
        self.closed = True
        self._heartbeat.cancel()
        with anyio.CancelScope(shield=True):
            await settle_read(self._heartbeat)
            await close_quote_resources(self.listener, lambda: self._control("stop"))

    def _decode_update(self, payload):
        update = option_from_payload(OptionQuoteUpdate, payload)
        require(update.scope == self.lease.scope and update.quote.canonical_id in {binding.canonical_id for binding in self.request.bindings}
            and update.quote.feed == self.request.feed and update.quote.entitlement_scope == self.lease.scope.account,
            "OPTION_STREAM_INVALID", "Quote differs from its requested scope, feed or contract.")
        return update.quote


async def control(client, lease, operation):
    request = OptionQuoteLeaseControl(**dataclass_to_payload(lease.scope), subscription_id=lease.subscription_id, owner_id=lease.owner_id)
    response = await client._options_http("/quotes/subscriptions/" + lease.subscription_id + "/" + operation, dataclass_to_payload(request))
    if operation == "heartbeat":
        require(response == {"accepted": True, "subscription_id": lease.subscription_id}, "OPTION_STREAM_LEASE_LOST", "Quote lease was not renewed.")
    return response


async def open_quotes(client, request):
    request = option_from_payload(QuoteSubscription, dataclass_to_payload(request))
    require(client._pubsub is not None, "OPTION_STREAM_UNAVAILABLE", "Quote subscriptions require the existing Redis pub/sub transport.")
    body = await client._options_http("/quotes/subscriptions", dataclass_to_payload(request), expected_status=201)
    lease = option_from_payload(OptionQuoteLease, body)
    require(lease.scope == scope_of(request) and lease.owner_id == request.owner_id, "OPTION_STREAM_INVALID", "Quote lease changed its owner or scope.")
    listener = None
    try:
        listener = await client._pubsub.listen(lease.stream_ref)
        await control(client, lease, "heartbeat")
        return OptionRemoteQuotes(client, request, lease, listener)
    except BaseException:
        await close_quote_resources(listener, lambda: control(client, lease, "stop"))
        raise
