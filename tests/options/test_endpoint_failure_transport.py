"""Discovery failures before quote heartbeat delivery retain domain semantics."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from ati_shared_sdk.common.broker.options_client import OptionsReadClientMixin
from ati_shared_sdk.common.broker.errors import BrokerConnectionError
from ati_shared_sdk.common.discovery import ServiceDiscoveryError
from ati_shared_sdk.common.options.errors import OptionDomainError


@pytest.mark.parametrize("path", ["/quotes/subscriptions/fixture/heartbeat", "/quotes/subscriptions/fixture/stop", "/snapshots"])
@pytest.mark.parametrize("error_type", [ServiceDiscoveryError, BrokerConnectionError])
def test_endpoint_failure_is_domain_503_without_sending_or_retrying(path, error_type):
    async def run():
        remote = OptionsReadClientMixin()
        remote._options_service_token = "fixture-secret"
        remote._timeout = 5
        remote._ensure_client = AsyncMock(side_effect=error_type("private endpoint detail"))
        with pytest.raises(OptionDomainError) as caught:
            await remote._options_http(path, {})
        error = caught.value
        assert error.code == "BROKER_OPTIONS_TRANSPORT_UNAVAILABLE" and error.status == 503
        wire = error.response("fixture-correlation")["error"]
        assert wire["retryable"] is False and "private" not in str(wire)
        remote._ensure_client.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize("error", [asyncio.CancelledError(), ValueError("invalid implementation")])
def test_cancellation_and_programming_errors_are_not_reclassified(error):
    async def run():
        remote = OptionsReadClientMixin()
        remote._options_service_token = "fixture"
        remote._ensure_client = AsyncMock(side_effect=error)
        with pytest.raises(type(error)) as caught:
            await remote._options_http("/quotes/subscriptions/fixture/heartbeat", {})
        assert caught.value is error
    asyncio.run(run())
