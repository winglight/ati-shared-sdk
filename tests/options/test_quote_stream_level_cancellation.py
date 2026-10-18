"""Both native quote lease clients release under repeated AnyIO cancellation."""
import asyncio
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import anyio
import pytest

from ati_shared_sdk.common.broker import option_stream_client as streams
from ati_shared_sdk.common.options.underlying_client import UnderlyingRemoteQuotes


class Listener:
    def __init__(self, close_error=None):
        self.reading = asyncio.Event()
        self.closed = False
        self.close_error = close_error

    def __aiter__(self):
        return self

    async def __anext__(self):
        self.reading.set()
        await asyncio.Event().wait()

    async def aclose(self):
        await anyio.lowlevel.checkpoint()
        self.closed = True
        if self.close_error:
            raise self.close_error


@pytest.mark.asyncio
@pytest.mark.parametrize('client_type', [streams.OptionRemoteQuotes, UnderlyingRemoteQuotes])
async def test_explicit_close_in_cancelled_scope_stops_heartbeat_and_exact_lease(client_type):
    listener = Listener()
    source = client_type(N(), N(lease_seconds=15), N(subscription_id='owned-lease'), listener)
    stop = AsyncMock()
    source._control = stop
    with anyio.CancelScope() as scope:
        scope.cancel()
        await source.aclose()
        assert source.closed and source._heartbeat.done()
        assert listener.closed
        stop.assert_awaited_once_with('stop')
    await source.aclose()
    stop.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('client_type', [streams.OptionRemoteQuotes, UnderlyingRemoteQuotes])
async def test_anyio_task_group_level_cancel_during_read_releases_owned_resources(client_type):
    listener = Listener()
    source = client_type(N(), N(lease_seconds=15), N(subscription_id='owned-lease'), listener)
    source._control = AsyncMock()
    async with anyio.create_task_group() as group:
        group.start_soon(anext, source)
        await listener.reading.wait()
        group.cancel_scope.cancel()
    assert source.closed and source._heartbeat.done()
    assert listener.closed
    source._control.assert_awaited_once_with('stop')


@pytest.mark.asyncio
@pytest.mark.parametrize('error', [RuntimeError('listener close failed'), asyncio.CancelledError()])
async def test_listener_close_failure_never_skips_native_stop(error):
    listener = Listener(close_error=error)
    source = streams.OptionRemoteQuotes(N(), N(lease_seconds=15), N(subscription_id='owned-lease'), listener)
    source._control = AsyncMock()
    await source.aclose()
    assert source._heartbeat.done()
    source._control.assert_awaited_once_with('stop')


@pytest.mark.asyncio
async def test_stalled_listener_close_is_bounded_and_still_attempts_lease_stop(monkeypatch):
    monkeypatch.setattr(streams, 'CLOSE_TIMEOUT_SECONDS', 0.01)
    async def close():
        await asyncio.Event().wait()
    listener = N(aclose=AsyncMock(side_effect=close))
    source = streams.OptionRemoteQuotes(N(), N(lease_seconds=15), N(subscription_id='owned-lease'), listener)
    source._control = AsyncMock()
    with anyio.fail_after(0.5):
        await source.aclose()
    assert source._heartbeat.done()
    source._control.assert_awaited_once_with('stop')
