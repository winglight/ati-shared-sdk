"""Keep the subscription endpoint's native identity when normalizing responses."""
import pytest

from ati_shared_sdk.common.market_data.api import (
    MarketDataServiceClient, MarketDataSubscriptionResponse,
)


@pytest.mark.parametrize("nested", [False, True])
def test_symbol_metadata_is_native_identity_not_the_subscription_symbol(nested):
    identity = {
        "symbol": "VIX", "secType": "FUT", "exchange": "CFE", "currency": "USD",
        "localSymbol": "VXX6", "conId": 857096518, "tradingClass": "VX",
        "lastTradeDateOrContractMonth": "20261118", "multiplier": "1000",
    }
    response = dict(status="attached", subscription_id="VX", symbol="VX", sec_type="FUT",
                    exchange="CFE", symbol_metadata=identity)
    if nested:
        response = {"subscription": response}
    client = object.__new__(MarketDataServiceClient)
    normalized = client._normalize_subscription_response(response, request={"symbol": "VX"})
    state = MarketDataSubscriptionResponse.model_validate(normalized).symbol_state
    assert normalized["symbol"] == "VX"
    assert state.symbol == "VIX"
    assert state.exchange == "CFE"
    assert state.contract_id == 857096518
    assert state.tradingClass == "VX"
    assert state.lastTradeDateOrContractMonth == "20261118"

