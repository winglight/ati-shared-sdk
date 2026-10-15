import asyncio
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.service_client_retry import await_service_readiness


@pytest.mark.asyncio
async def test_degraded_readiness_is_observed_once_per_actual_request_without_scheduled_probe():
    refresh,probe = AsyncMock(),AsyncMock(side_effect=[False,True])
    args = dict(ready_until=0,refresh_base_url=refresh,probe_ready=probe,readiness_max_wait=60,
        readiness_retry_backoff=.01,readiness_cache_ttl=5,unavailable_error_factory=lambda:RuntimeError('degraded'))
    with pytest.raises(RuntimeError,match='degraded'):
        await asyncio.wait_for(await_service_readiness(**args),.1)
    await asyncio.sleep(.03)
    assert probe.await_count == refresh.await_count == 1
    assert await await_service_readiness(**args) > 0
    assert probe.await_count == 2
