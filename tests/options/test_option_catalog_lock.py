import asyncio
import os
from uuid import uuid4
import pytest
from ati_shared_sdk.common.broker.option_catalog_lock import option_catalog_lock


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
        await entered.wait();release.set();await asyncio.gather(a,b)
        assert sequence == ['qualify','quote','account']
    asyncio.run(scenario())
