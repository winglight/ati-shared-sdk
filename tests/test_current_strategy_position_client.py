import asyncio
from unittest.mock import AsyncMock

import pytest
from ati_shared_sdk.common.orders_api import OrderServiceClient, OrderServiceResponseError


def test_current_position_read_is_get_only():
    client = object.__new__(OrderServiceClient)
    payload = {"schemaVersion":"strategy-positions.v1","ledgerRevision":"r1","positions":[]}
    client._request = AsyncMock(return_value=payload)
    assert asyncio.run(client.get_current_strategy_positions("QQQ")) == payload
    client._request.assert_awaited_once_with("GET", "/orders/strategy-positions", params={"symbol":"QQQ"})


@pytest.mark.parametrize("payload", [None, {}, {"positions":[]},
    {"schemaVersion":"strategy-positions.v1","ledgerRevision":"r1","positions":None}])
def test_invalid_response_is_unavailable_not_empty(payload):
    client = object.__new__(OrderServiceClient)
    client._request = AsyncMock(return_value=payload)
    with pytest.raises(OrderServiceResponseError):
        asyncio.run(client.get_current_strategy_positions("QQQ"))
