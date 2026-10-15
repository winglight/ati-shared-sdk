"""Coherent plan subscriptions through the caller's own Market and Runner."""
import asyncio
import httpx
from redis.exceptions import ConnectionError as RedisConnectionError, TimeoutError as RedisTimeoutError

from algo_trader_broker_sdk import dataclass_to_payload
from algo_trader_broker_sdk.options import QuoteSubscription

from .errors import OptionDomainError
from .market_reads import market_scope, select_option_feed
from .quote_bindings import frozen_quote_bindings
from .underlying_market import UnderlyingSubscription


def subscription_transport_failed(error):
    """Only disconnected transport/leases may reconnect on a timer."""
    if isinstance(error, OptionDomainError):
        return error.code in {'OPTION_STREAM_GAP', 'OPTION_STREAM_LEASE_LOST', 'OPTION_STREAM_DISCONNECTED'} or error.code.endswith('_TRANSPORT_UNAVAILABLE')
    return isinstance(error, (ConnectionError, OSError, TimeoutError, httpx.TransportError, RedisConnectionError, RedisTimeoutError))


async def plan_market_changes(market, spec, pubsub, *, owner_id, purpose='PROTECTION', underlying=False):
    """Yield real native inputs, blocking while idle; no snapshot refreshes.

    The caller owns source-event coalescing, freshness checks and recovery.
    These subscriptions only carry data; execution authorization remains at
    its normal independent fresh-evidence boundary.
    """
    quotes = spot = quote_task = spot_task = None
    try:
        bindings = await frozen_quote_bindings(market, spec)
        feed = select_option_feed(await market.capabilities(spec.execution_target))
        quotes = await market.stream_quotes(spec.execution_target, QuoteSubscription(
            **dataclass_to_payload(market_scope(spec.execution_target)), bindings=bindings, feed=feed,
            purpose=purpose, max_age_ms=spec.entry_policy.max_quote_age_ms,
            max_leg_skew_ms=spec.entry_policy.max_leg_skew_ms, owner_id=owner_id, lease_seconds=15), pubsub=pubsub)
        if underlying:
            spot = await market.stream_underlying_quotes(UnderlyingSubscription(context=spec.execution_target,
                underlying=spec.legs[0].contract.underlying, owner_id=owner_id+'_spot'), pubsub=pubsub)
        while True:
            if quote_task is None:
                quote_task = asyncio.create_task(anext(quotes))
            if spot is not None and spot_task is None:
                spot_task = asyncio.create_task(anext(spot))
            done, _ = await asyncio.wait({quote_task} | ({spot_task} if spot_task is not None else set()),
                return_when=asyncio.FIRST_COMPLETED)
            if quote_task in done:
                value = quote_task.result()
                quote_task = None
                yield 'OPTION', value
            if spot_task is not None and spot_task in done:
                value = spot_task.result()
                spot_task = None
                yield 'UNDERLYING', value
    except StopAsyncIteration as exc:
        raise OptionDomainError('OPTION_STREAM_DISCONNECTED', 'Native plan subscription ended.', status=503) from exc
    finally:
        tasks = [task for task in (quote_task, spot_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(*(source.aclose() for source in (quotes, spot) if source is not None), return_exceptions=True)
