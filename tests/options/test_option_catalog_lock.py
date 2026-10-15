import asyncio
import os
from uuid import uuid4
import pytest
from unittest.mock import AsyncMock, Mock
from redis.exceptions import LockNotOwnedError, ConnectionError
from ati_shared_sdk.common.broker.option_catalog_lock import option_catalog_lock
from ati_shared_sdk.common.options.errors import OptionDomainError


@pytest.mark.parametrize('failure', ['busy', 'connection', 'lost', 'body'])
def test_catalog_contention_and_connection_failure_keep_the_domain_error_envelope(monkeypatch, failure):
    monkeypatch.setenv('REDIS_URL', 'redis://unused-for-unit-test')
    lock = Mock(acquire=AsyncMock(return_value=failure != 'busy'), release=AsyncMock())
    if failure == 'connection':
        lock.acquire.side_effect = ConnectionError('unavailable')
    if failure in {'lost', 'body'}:
        lock.release.side_effect = LockNotOwnedError('expired')
    client = Mock(lock=Mock(return_value=lock), aclose=AsyncMock())
    monkeypatch.setattr('redis.asyncio.Redis.from_url', lambda url: client)
    async def scenario():
        with pytest.raises(OptionDomainError) as caught:
            async with option_catalog_lock('account', 'paper', 1):
                assert failure not in {'busy', 'connection'}
                if failure == 'body':
                    raise OptionDomainError('QUOTE_UNAVAILABLE', 'No fresh quote.', status=503)
        assert caught.value.status == 503
        assert caught.value.code == {'busy': 'OPTION_CATALOG_BUSY', 'connection': 'OPTION_CATALOG_UNAVAILABLE',
            'lost': 'OPTION_CATALOG_UNAVAILABLE', 'body': 'QUOTE_UNAVAILABLE'}[failure]
        client.aclose.assert_awaited_once()
        assert lock.release.await_count == int(failure in {'lost', 'body'})
    asyncio.run(scenario())


def test_account_read_cannot_replace_binding_during_a_quote_read():
    if not os.getenv('REDIS_URL'):
        pytest.skip('An isolated Redis lock namespace is required')
    async def scenario():
        target='catalog-regression-'+uuid4().hex
        entered=asyncio.Event(); release=asyncio.Event(); sequence=[]
        async def quote():
            async with option_catalog_lock(target,'paper',1):
                sequence.append('qualify'); entered.set()
                await release.wait(); sequence.append('quote')
        async def account():
            await entered.wait()
            async with option_catalog_lock(target,'paper',1):
                sequence.append('account')
        a=asyncio.create_task(quote());b=asyncio.create_task(account())
        try:
            await asyncio.wait_for(entered.wait(),5)
            release.set();await asyncio.wait_for(asyncio.gather(a,b),5)
        finally:
            for task in (a,b):
                if not task.done(): task.cancel()
            await asyncio.gather(a,b,return_exceptions=True)
        assert sequence == ['qualify','quote','account']
    asyncio.run(scenario())
