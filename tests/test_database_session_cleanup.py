"""The real session wrapper must finish cleanup before a transaction retry."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.database.engine import AsyncSession


def raw_session(events, *, commit_error=None, rollback_error=None, close_error=None):
    async def commit():
        events.append('commit')
        if commit_error is not None:
            raise commit_error
    async def rollback():
        events.append('rollback')
        if rollback_error is not None:
            raise rollback_error
    async def close():
        events.append('close')
        if close_error is not None:
            raise close_error
    return AsyncMock(commit=commit, rollback=rollback, close=close)


@pytest.mark.asyncio
@pytest.mark.parametrize('code', [1205, 1213, 2006])
async def test_commit_failure_rolls_back_and_closes_without_replacing_error(code):
    events = []
    original = RuntimeError(code, 'injected commit failure')
    with pytest.raises(RuntimeError) as caught:
        async with AsyncSession(raw_session(events, commit_error=original)):
            pass
    assert caught.value is original
    assert events == ['commit', 'rollback', 'close']


@pytest.mark.asyncio
@pytest.mark.parametrize('commit_fails', [False, True])
async def test_cleanup_failures_preserve_original_transaction_error(commit_fails):
    events = []
    original = RuntimeError(1213, 'original transaction failure')
    raw = raw_session(events, commit_error=original if commit_fails else None,
                      rollback_error=ValueError('rollback failed'), close_error=OSError('close failed'))
    with pytest.raises(RuntimeError) as caught:
        async with AsyncSession(raw):
            if not commit_fails:
                raise original
    assert caught.value is original
    assert events == (['commit'] if commit_fails else []) + ['rollback', 'close']


@pytest.mark.asyncio
async def test_body_cancellation_rolls_back_closes_and_propagates():
    events = []
    original = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError) as caught:
        async with AsyncSession(raw_session(events)):
            raise original
    assert caught.value is original
    assert events == ['rollback', 'close']


@pytest.mark.asyncio
@pytest.mark.parametrize('explicit', [False, True])
async def test_successful_commit_occurs_once_then_session_closes(explicit):
    events = []
    async with AsyncSession(raw_session(events)) as session:
        if explicit:
            await session.commit()
    assert events == ['commit', 'close']


@pytest.mark.asyncio
async def test_close_failure_after_success_remains_visible():
    events = []
    with pytest.raises(OSError, match='close failed'):
        async with AsyncSession(raw_session(events, close_error=OSError('close failed'))):
            pass
    assert events == ['commit', 'close']


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel_during', ['rollback', 'close'])
async def test_new_cancellation_during_cleanup_overrides_sql_retry(cancel_during):
    events = []
    entered = asyncio.Event()
    raw = raw_session(events, commit_error=RuntimeError(1213, 'deadlock'))
    async def blocked_cleanup():
        events.append(cancel_during)
        entered.set()
        await asyncio.Event().wait()
    setattr(raw, cancel_during, blocked_cleanup)

    async def operation():
        async with AsyncSession(raw):
            pass
    task = asyncio.create_task(operation())
    await asyncio.wait_for(entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert events == ['commit', 'rollback', 'close']
