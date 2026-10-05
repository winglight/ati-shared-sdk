from dataclasses import replace

from algo_trader_broker_sdk.options import OptionScope
from algo_trader_broker_sdk.options_events import OptionNativeExecution, OptionNativeInterpretation, OptionNativeLeg
from ati_shared_sdk.common.broker.options_events import native_event_facts


def observation():
    scope = OptionScope("options/1.0", "a" * 64, "profile", 1, "account", "paper")
    return OptionNativeInterpretation(scope, "parent", "atiopt_parent", "native-account-order-uuid", "FILLED", "2026-10-05T14:00:00Z",
        (OptionNativeLeg("child", "opt_" + "b" * 64, "BUY", 100),),
        (OptionNativeExecution("child", "full::id", 2, "1.123456789012", "2026-10-05T14:00:00Z"),))


def test_conversion_preserves_native_identity_and_never_generates_parent_cash_or_fees():
    value = observation()
    batch = native_event_facts(value)
    assert [fact.kind for fact in batch.facts] == ["LINK", "LEG_LINK", "EXECUTION", "STATUS"]
    execution = batch.facts[2]
    assert execution.broker_execution_id == "full::id" and execution.contracts == 2 and execution.price == "1.123456789012"
    assert execution.correlation.broker_order_id == "child" and execution.leg_id is None
    assert native_event_facts(replace(value, scope=replace(value.scope, profile_id="other", expected_generation=9))) == batch


def test_single_order_links_once_and_child_only_execution_uses_native_correlation():
    value = observation()
    single = replace(value, order_id="child")
    assert [fact.kind for fact in native_event_facts(single).facts] == ["LINK", "EXECUTION", "STATUS"]
    child = native_event_facts(replace(single, client_order_ref=None, status=None))
    assert [fact.kind for fact in child.facts] == ["EXECUTION"]
    assert child.facts[0].correlation.client_order_ref is None
