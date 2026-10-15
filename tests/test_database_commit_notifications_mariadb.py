"""Verify notification ordering against a real, explicitly isolated SQL DB."""
import os
from urllib.parse import urlparse
from uuid import uuid4

import pytest

from ati_shared_sdk.database import DatabaseSettings, create_async_engine


@pytest.mark.asyncio
@pytest.mark.parametrize('rollback', [False, True])
async def test_outer_transaction_notifications_observe_only_committed_rows(rollback):
    url = os.getenv('ATI_OPTIONS_TEST_DB_URL')
    if not url:
        pytest.skip('ATI_OPTIONS_TEST_DB_URL required; no runtime DB fallback')
    assert urlparse(url).path.lstrip('/').startswith('ati_options_test')
    engine = create_async_engine(DatabaseSettings(url))
    sessions, identity, observed = engine.session_factory(), uuid4().hex, []
    try:
        async with sessions() as session:
            await session.execute('CREATE TABLE IF NOT EXISTS test_commit_notification (id VARCHAR(64) PRIMARY KEY, value INT NOT NULL) ENGINE=InnoDB')
        async def notify():
            async with sessions() as reader:
                result = (await reader.execute('SELECT value FROM test_commit_notification WHERE id=:id', {'id': identity})).mappings().first()
                observed.append(result['value'] if result else None)
        async def transaction():
            async with engine.begin() as session:
                await session.execute('INSERT INTO test_commit_notification VALUES (:id,123)', {'id': identity})
                session.after_commit(notify)
                await session.commit()
                assert observed == []
                if rollback:
                    raise ValueError('abort outer effect')
        if rollback:
            with pytest.raises(ValueError):
                await transaction()
            assert observed == []
        else:
            await transaction()
            assert observed == [123]
        async with sessions() as reader:
            result = (await reader.execute('SELECT value FROM test_commit_notification WHERE id=:id', {'id': identity})).mappings().first()
            assert (result is None) == rollback
    finally:
        async with sessions() as session:
            await session.execute('DELETE FROM test_commit_notification WHERE id=:id', {'id': identity})
        await engine.dispose()
