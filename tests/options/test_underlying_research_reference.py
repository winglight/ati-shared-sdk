"""Retained source context is distinct from the currently authorized read."""
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.underlying_market import UnderlyingSnapshot, protective_underlying_price
from ati_shared_sdk.common.options.underlying_reference import (UnderlyingResearchQuery,
    UnderlyingResearchReference, complete_reference)
from ati_shared_sdk.common.options.underlying_client import research_reference


def target(generation=2, **changes):
    return ExecutionTarget(account_id='synthetic-account', broker='IBKR', environment='PAPER',
        profile_id='synthetic-profile', expected_generation=generation).model_copy(update=changes)


def quote(**changes):
    value=UnderlyingSnapshot(context=target(1), underlying='QQQ', bid='600', ask='600.1', last=None,
        as_of='2026-11-13T21:59:00Z', observed_at='2026-11-13T21:59:01Z',
        source='IBKR:native_stock_market',feed='IBKR_LIVE',price_quality='CURRENT',
        quote_time_basis='PROVIDER_SNAPSHOT',bid_size='1',ask_size='2')
    return UnderlyingSnapshot.model_validate({**value.model_dump(mode='json'),**changes})


def reference(observation=None, **query_changes):
    return UnderlyingResearchReference.from_observation(
        UnderlyingResearchQuery(context=target(**query_changes),underlying='QQQ'),
        observation or quote(), 'NATIVE_SNAPSHOT', '2026-11-13T22:00:00Z')


def test_generation_and_all_original_clocks_are_preserved_not_rebound():
    old=quote();value=reference(old)
    assert value.query.context.expected_generation==2
    assert value.observation.context.expected_generation==1 and value.observation==old
    assert value.observation.price_quality=='CURRENT' and value.observation_age_ms==60000
    assert value.quote_basis=='LAST_KNOWN_RESEARCH_OBSERVATION' and value.execution_authority is False
    assert value.observation_hash==digest(old.model_dump(mode='json'))
    assert UnderlyingResearchReference.model_validate(value.model_dump(mode='json'))==value


@pytest.mark.parametrize('changes',[dict(account_id='another'),dict(profile_id='another'),
    dict(environment='LIVE'),dict(broker='ALPACA')])
def test_cross_identity_and_future_observation_generation_are_rejected(changes):
    with pytest.raises(ValueError,match='UNDERLYING_REFERENCE_SCOPE_MISMATCH'):
        reference(**changes)


def test_observation_cannot_claim_a_generation_newer_than_current_query():
    with pytest.raises(ValueError,match='UNDERLYING_REFERENCE_SCOPE_MISMATCH'):
        reference(quote(context=target(3)))


@pytest.mark.parametrize('changes',[dict(bid=None),dict(ask=None),dict(bid='0'),dict(ask='599'),
    dict(bid_size=None),dict(ask_size='0'),dict(feed='UNKNOWN'),
    dict(price_quality='FROZEN'),dict(price_quality='UNKNOWN')])
def test_partial_or_receipt_only_frozen_source_is_not_reference(changes):
    assert not complete_reference(quote(**changes))
    with pytest.raises(ValueError,match='UNDERLYING_QUOTE_MISSING'):
        reference(quote(**changes))


@pytest.mark.parametrize('change',[dict(observation_hash='0'*64),dict(observation_age_ms=0),
    dict(source_kind='HISTORICAL_BID_ASK')])
def test_reference_hash_age_and_source_kind_are_checked(change):
    with pytest.raises(ValueError):
        UnderlyingResearchReference.model_validate({**reference().model_dump(mode='json'),**change})


def test_protection_explicitly_rejects_reference_even_captured_current():
    with pytest.raises(OptionDomainError,match='UNDERLYING_REFERENCE_RESEARCH_ONLY'):
        protective_underlying_price(reference(),N(),N(),None)


@pytest.mark.asyncio
async def test_client_returns_wrapper_and_requires_exact_query_not_an_implicit_snapshot():
    value=reference();client=N(http=AsyncMock(return_value=value.model_dump(mode='json')))
    assert await research_reference(client,value.query)==value
    assert client.http.await_args.args[0]=='/underlying/research-reference'
    changed=UnderlyingResearchQuery(context=target(3),underlying='QQQ')
    with pytest.raises(OptionDomainError,match='UNDERLYING_RESPONSE_INVALID'):
        await research_reference(client,changed)
