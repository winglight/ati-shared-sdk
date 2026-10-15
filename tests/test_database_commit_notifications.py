import pytest

from ati_shared_sdk.database.engine import AsyncSession


class Transaction:
    def __init__(self, *, fail=False):
        self.operations = []
        self.fail = fail

    async def commit(self):
        self.operations.append('commit')
        if self.fail:
            raise RuntimeError('database refused commit')

    async def rollback(self):
        self.operations.append('rollback')

    async def close(self):
        self.operations.append('close')


@pytest.mark.asyncio
async def test_notifications_follow_commit_and_do_not_repeat_on_explicit_commit():
    transaction = Transaction()
    async with AsyncSession(transaction) as session:
        session.after_commit(lambda: transaction.operations.append('notification'))
        assert transaction.operations == []
        await session.commit()
    assert transaction.operations == ['commit', 'notification', 'close']


@pytest.mark.asyncio
async def test_failed_commit_never_publishes_and_always_releases_connection():
    transaction = Transaction(fail=True)
    with pytest.raises(RuntimeError, match='refused'):
        async with AsyncSession(transaction) as session:
            session.after_commit(lambda: transaction.operations.append('notification'))
    assert transaction.operations == ['commit', 'close']


@pytest.mark.asyncio
async def test_rollback_never_publishes():
    transaction = Transaction()
    with pytest.raises(ValueError):
        async with AsyncSession(transaction) as session:
            session.after_commit(lambda: transaction.operations.append('notification'))
            raise ValueError('rejected effect')
    assert transaction.operations == ['rollback', 'close']


@pytest.mark.asyncio
async def test_async_notification_failure_does_not_relabel_committed_effect():
    transaction = Transaction()
    async def notify():
        assert transaction.operations == ['commit']
        raise RuntimeError('transport disconnected')
    async with AsyncSession(transaction) as session:
        session.after_commit(notify)
    assert transaction.operations == ['commit', 'close']
