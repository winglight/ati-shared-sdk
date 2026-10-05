from algo_trader_broker_sdk import options as broker_options
from ati_shared_sdk.common.broker import options as shared_options


def test_broker_transport_is_reexported_without_a_second_definition():
    for name in ("OptionScope", "OptionExecutionRequest", "BrokerOptionBinding", "OptionMarketSnapshot", "OptionReconciliation"):
        assert getattr(shared_options, name) is getattr(broker_options, name)
