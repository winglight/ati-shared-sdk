import pytest

from ati_shared_sdk.common.broker.contract_builder import ContractDefaults, ContractParams, infer_security_type
from ati_shared_sdk.common.broker.instrument_factory import BrokerContractFactory


@pytest.mark.parametrize("symbol", ["USDCNH", "EURUSD", "USDJPY", "GBPUSD", "AUDUSD"])
def test_known_fiat_pair_uses_forex_coordinates(symbol):
    factory = BrokerContractFactory(ContractDefaults(
        stock_exchange="SMART", stock_currency="USD", forex_exchange="IDEALPRO", forex_currency="USD"))
    result = factory.build(ContractParams(symbol=symbol))
    assert result.sec_type == "CASH"
    assert result.exchange == "IDEALPRO"
    assert result.currency == symbol[3:]
    assert result.contract.symbol == symbol[:3]
    assert result.contract.currency == symbol[3:]
    assert result.contract.secType == "CASH"


@pytest.mark.parametrize("symbol,expected", [("BTCUSD", "CRYPTO"), ("ETHUSDT", "CRYPTO"),
    ("ABCXYZ", "STK"), ("TSLA", "STK"), ("MNQ", "FUT")])
def test_currency_inference_preserves_other_assets(symbol, expected):
    assert infer_security_type(symbol, None, {}) == expected


def test_explicit_non_stock_asset_type_wins_over_pair_inference():
    assert infer_security_type("EURUSD", "CFD", {}) == "CFD"
    assert infer_security_type("EURUSD", None, {"sec_type": "CRYPTO_SPOT"}) == "CRYPTO_SPOT"
