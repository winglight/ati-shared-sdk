"""Native option bars over the existing exact-owner Runner pub/sub lease."""
from datetime import datetime, timezone

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import option_from_payload, timestamp
from algo_trader_broker_sdk.options_bars import (OptionBarSubscription, OptionBarUpdate,
    OptionBarLease, OptionBarLeaseControl, bar_scope, validate_bar_update)
from .option_stream_client import OptionRemoteQuotes, close_quote_resources
from ..options.errors import require


async def control_bars(client, lease, operation):
    request = OptionBarLeaseControl(**dataclass_to_payload(lease.scope),
        subscription_id=lease.subscription_id, owner_id=lease.owner_id)
    response = await client._options_http('/bars/subscriptions/' + lease.subscription_id + '/' + operation,
        dataclass_to_payload(request))
    if operation == 'heartbeat':
        require(response == {'accepted': True, 'subscription_id': lease.subscription_id},
                'OPTION_STREAM_LEASE_LOST', 'Native bar lease was not renewed.')
    return response


class OptionRemoteBars(OptionRemoteQuotes):
    """Reuse only envelope sequencing/lifecycle; bar control and DTOs are distinct."""
    stream_type = 'option_bars'

    async def _control(self, operation):
        return await control_bars(self.client, self.lease, operation)

    def _decode_update(self, payload):
        update = option_from_payload(OptionBarUpdate, payload)
        validate_bar_update(self.request, update)
        require(update.scope == self.lease.scope, 'OPTION_STREAM_INVALID', 'Native bar lease scope differs.')
        return update


async def open_bars(client, request):
    request = option_from_payload(OptionBarSubscription, dataclass_to_payload(request))
    require(client._pubsub is not None, 'OPTION_STREAM_UNAVAILABLE', 'Native bars require the existing pub/sub transport.')
    body = await client._options_http('/bars/subscriptions', dataclass_to_payload(request), expected_status=201)
    lease = option_from_payload(OptionBarLease, body)
    require(lease.scope == bar_scope(request) and lease.owner_id == request.owner_id,
            'OPTION_STREAM_INVALID', 'Native bar lease changed owner or scope.')
    listener = None
    try:
        require(timestamp(lease.lease_expires_at) > datetime.now(timezone.utc),
                'OPTION_STREAM_LEASE_LOST', 'Native bar lease already expired.')
        listener = await client._pubsub.listen(lease.stream_ref)
        await control_bars(client, lease, 'heartbeat')
        return OptionRemoteBars(client, request, lease, listener)
    except BaseException:
        await close_quote_resources(listener, lambda: control_bars(client, lease, 'stop'))
        raise
