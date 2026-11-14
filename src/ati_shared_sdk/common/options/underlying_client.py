"""Use the existing Runner owner lease listener for underlying reference quotes."""
from pydantic import ValidationError

from ..broker.option_stream_client import OptionRemoteQuotes, close_quote_resources
from .errors import OptionDomainError, require
from .underlying_market import (UnderlyingQuote, UnderlyingSubscription, UnderlyingLease,
    UnderlyingControl, UnderlyingHistoryQuery, UnderlyingHistoryPage, validate_history)


class UnderlyingRemoteQuotes(OptionRemoteQuotes):
    stream_type = 'option_underlying_quotes'

    async def _control(self, operation):
        return await control(self.client, self.lease, operation)

    def _decode_update(self, payload):
        quote = parsed(UnderlyingQuote, payload)
        require(quote.context == self.lease.context and quote.underlying == self.lease.underlying,
                'UNDERLYING_STREAM_INVALID', 'Stock quote differs from the requested scope or underlying.')
        return quote


def parsed(model, payload):
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise OptionDomainError('UNDERLYING_RESPONSE_INVALID', 'Invalid typed underlying response.', status=502) from exc


async def control(client, lease, operation):
    query = UnderlyingControl(context=lease.context, underlying=lease.underlying,
        owner_id=lease.owner_id, subscription_id=lease.subscription_id)
    response = await client.http('/underlying/subscriptions/' + lease.subscription_id + '/' + operation,
        query.model_dump(mode='json'))
    if operation == 'heartbeat':
        require(response == {'accepted': True, 'subscription_id': lease.subscription_id},
                'UNDERLYING_LEASE_LOST', 'Stock quote lease was not renewed.')
    return response


async def history(client, query):
    require(type(query) is UnderlyingHistoryQuery, 'UNDERLYING_REQUEST_INVALID', 'Use a typed stock chart query.')
    raw = await client.http('/underlying/history', query.model_dump(mode='json'))
    return validate_history(query, parsed(UnderlyingHistoryPage, raw))


async def open_quotes(client, query, pubsub):
    require(type(query) is UnderlyingSubscription and pubsub is not None,
            'UNDERLYING_STREAM_UNAVAILABLE', 'Stock quotes require a typed request and Redis transport.')
    raw = await client.http('/underlying/subscriptions', query.model_dump(mode='json'), expected_status=201)
    lease = parsed(UnderlyingLease, raw)
    require(all(lease.model_dump()[name] == value for name, value in query.model_dump().items()),
            'UNDERLYING_STREAM_INVALID', 'Stock quote lease differs from its requested scope or owner.')
    listener = None
    try:
        listener = await pubsub.listen(lease.stream_ref)
        await control(client, lease, 'heartbeat')
        return UnderlyingRemoteQuotes(client, query, lease, listener)
    except BaseException:
        await close_quote_resources(listener, lambda: control(client, lease, 'stop'))
        raise


class RunnerTransport:
    def __init__(self, client): self.client = client

    async def http(self, path, payload, *, expected_status=200):
        return await self.client._options_http(path, payload, expected_status=expected_status)


class MarketTransport:
    def __init__(self, client, context): self.client, self.context = client, context

    async def http(self, path, payload, *, expected_status=200):
        from .underlying_market import UnderlyingScope
        query_type = UnderlyingScope if path == '/underlying/snapshot' else (
            UnderlyingHistoryQuery if path == '/underlying/history' else (
                UnderlyingSubscription if path == '/underlying/subscriptions' else UnderlyingControl))
        query = query_type.model_validate(payload)
        require(query.context == self.context, 'EXECUTION_TARGET_CHANGED', 'Stock market request context changed.')
        return await self.client._response('/internal/options/v1' + path, self.context,
            query.model_dump(mode='json'), expected_status=expected_status)


async def snapshot(client, query):
    from .underlying_market import UnderlyingScope, UnderlyingSnapshot
    require(type(query) is UnderlyingScope, 'UNDERLYING_REQUEST_INVALID', 'Use a typed scoped underlying query.')
    result = parsed(UnderlyingSnapshot, await client.http('/underlying/snapshot', query.model_dump(mode='json')))
    require(result.context == query.context and result.underlying == query.underlying,
            'UNDERLYING_RESPONSE_INVALID', 'Underlying snapshot differs from the requested scope.')
    return result


async def research_reference(client, query):
    from .underlying_reference import UnderlyingResearchQuery, UnderlyingResearchReference
    require(type(query) is UnderlyingResearchQuery, 'UNDERLYING_REQUEST_INVALID', 'Use an explicit research reference query.')
    result = parsed(UnderlyingResearchReference,
        await client.http('/underlying/research-reference', query.model_dump(mode='json')))
    require(result.query == query, 'UNDERLYING_RESPONSE_INVALID', 'Underlying reference differs from its research query.')
    return result
