"""Typed Local market reads and existing Runner quote lease forwarding."""

from algo_trader_broker_sdk import dataclass_to_payload, BrokerContractError
from algo_trader_broker_sdk.options import (
    OptionScope, OptionContractQuery, ContractPage, QualificationRequest, QualificationBatch,
    OptionHistoryRequest, OptionHistoryPage, option_from_payload,
    SnapshotRequest, OptionMarketSnapshot,
)
from algo_trader_broker_sdk.options_capabilities import OptionCapabilities
from ..broker.options_validation import scope_of, validate_read_response
from .account_evidence import EvidenceModel, account_key
from .errors import OptionDomainError, require
from .models import ExecutionTarget


def select_option_feed(capabilities, requested=None, *, history=False):
    """The adapter owns feed names and the default for its environment."""
    values = capabilities if isinstance(capabilities, dict) else dataclass_to_payload(capabilities)
    feeds = values.get("history_feeds" if history else "feeds", [])
    selected = requested or values.get("default_history_feed" if history else "default_feed")
    if selected is None and len(feeds) == 1:
        selected = feeds[0]
    require(selected is not None, "OPTION_FEED_REQUIRED", "Adapter must declare a default feed or the caller must choose one explicitly.")
    require(selected in feeds, "DATA_ENTITLEMENT_DENIED", "The adapter does not advertise the selected feed.")
    return selected


class OptionMarketRead(EvidenceModel):
    context: ExecutionTarget
    payload: dict

    def parse(self, request_type):
        try:
            request = option_from_payload(request_type, self.payload)
        except BrokerContractError as exc:
            raise OptionDomainError("MARKET_REQUEST_INVALID", "A typed option market payload is required.") from exc
        require(scope_of(request) == market_scope(self.context), "EXECUTION_TARGET_CHANGED",
                "Market payload differs from its full execution context.")
        return request


def market_scope(target):
    return OptionScope(protocol_version="options/1.0", execution_target=account_key(target),
        profile_id=target.profile_id, expected_generation=target.expected_generation,
        account=target.account_id, environment=target.environment.lower())


class OptionMarketReadsClient:
    async def _market_read(self, path, context, request, request_type, response_type):
        require(type(request) is request_type, "MARKET_REQUEST_INVALID", "Use the operation's exact typed request.")
        body = OptionMarketRead(context=context, payload=dataclass_to_payload(request))
        request = body.parse(request_type)
        raw = await self._response("/internal/options/v1" + path, context, body.model_dump(mode="json"))
        try:
            result = option_from_payload(response_type, raw)
            validate_read_response(request, result)
        except BrokerContractError as exc:
            raise OptionDomainError("MARKET_RESPONSE_INVALID", "Invalid typed market response.", status=502) from exc
        return result

    async def capabilities(self, context):
        return await self._market_read("/capabilities", context, market_scope(context), OptionScope, OptionCapabilities)

    async def contracts(self, context, request):
        return await self._market_read("/contracts/query", context, request, OptionContractQuery, ContractPage)

    async def resolve(self, context, request):
        return await self._market_read("/contracts/resolve", context, request, QualificationRequest, QualificationBatch)

    async def raw_snapshot(self, context, request):
        return await self._market_read("/quotes/raw-snapshot", context, request, SnapshotRequest, OptionMarketSnapshot)

    async def history(self, context, request):
        return await self._market_read("/history", context, request, OptionHistoryRequest, OptionHistoryPage)

    async def stream_quotes(self, context, request, *, pubsub):
        from ..broker.option_stream_client import open_quotes
        return await open_quotes(_MarketQuoteTransport(self, context, pubsub), request)

    async def bar_stream_capability(self, context):
        from algo_trader_broker_sdk.options_bars import OptionBarStreamCapability
        result = await self._market_read('/bars/capability', context, market_scope(context),
            OptionScope, OptionBarStreamCapability)
        require(result.scope == market_scope(context), 'MARKET_RESPONSE_INVALID', 'Native bar capability changed scope.')
        return result

    async def stream_bars(self, context, request, *, pubsub):
        from ..broker.option_bar_stream_client import open_bars
        return await open_bars(_MarketBarTransport(self, context, pubsub), request)

    async def underlying_snapshot(self, query):
        from .underlying_client import snapshot, MarketTransport
        return await snapshot(MarketTransport(self, query.context), query)

    async def underlying_history(self, query):
        from .underlying_client import history, MarketTransport
        return await history(MarketTransport(self, query.context), query)

    async def stream_underlying_quotes(self, query, *, pubsub):
        from .underlying_client import open_quotes, MarketTransport
        return await open_quotes(MarketTransport(self, query.context), query, pubsub)


class _MarketQuoteTransport:
    """Reuse the existing listener, envelope validation, heartbeat and stop."""
    def __init__(self, client, context, pubsub):
        self.client, self.context, self._pubsub = client, context, pubsub

    async def _options_http(self, path, payload, *, expected_status=200):
        from algo_trader_broker_sdk.options import QuoteSubscription, OptionQuoteLeaseControl
        body = OptionMarketRead(context=self.context, payload=payload)
        body.parse(QuoteSubscription if path == "/quotes/subscriptions" else OptionQuoteLeaseControl)
        return await self.client._response("/internal/options/v1" + path, self.context,
            body.model_dump(mode="json"), expected_status=expected_status)


class _MarketBarTransport(_MarketQuoteTransport):
    async def _options_http(self, path, payload, *, expected_status=200):
        from algo_trader_broker_sdk.options_bars import OptionBarSubscription, OptionBarLeaseControl
        body = OptionMarketRead(context=self.context, payload=payload)
        body.parse(OptionBarSubscription if path == '/bars/subscriptions' else OptionBarLeaseControl)
        return await self.client._response('/internal/options/v1' + path, self.context,
            body.model_dump(mode='json'), expected_status=expected_status)
