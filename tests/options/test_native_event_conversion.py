from dataclasses import replace

from algo_trader_broker_sdk.options import OptionScope
from algo_trader_broker_sdk.options_events import OptionExecutionRevision, OptionNativeExecution, OptionNativeFee, OptionNativeInterpretation, OptionNativeLeg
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
    revised = replace(value, session_key="IBKR_PERM_ID", executions=(replace(value.executions[0],
        execution_id="0001.abc.01.02", revision=OptionExecutionRevision("IB_EXECUTION_ID", "0001.abc.01.01", 2, provider_id="IBKR", order_namespace="IBKR_PERM_ID", native_execution_id="0001.abc.01.02")),),
        fees=(OptionNativeFee("child", "0001.abc.01.02", "0.6", "USD", value.effective_at,
              OptionExecutionRevision("IB_EXECUTION_ID", "0001.abc.01.01", 2, provider_id="IBKR", order_namespace="IBKR_PERM_ID", native_execution_id="0001.abc.01.02")),))
    corrected = native_event_facts(revised).facts
    assert [(fact.broker_execution_id, fact.revision) for fact in corrected if fact.kind in {"EXECUTION", "FEE"}] == [
        ("0001.abc.01.01", 2), ("0001.abc.01.01", 2)]
    assert next(fact for fact in corrected if fact.kind == "FEE").status == "PROVISIONAL"


def test_single_order_links_once_and_child_only_execution_uses_native_correlation():
    value = observation()
    single = replace(value, order_id="child")
    assert [fact.kind for fact in native_event_facts(single).facts] == ["LINK", "EXECUTION", "STATUS"]
    child = native_event_facts(replace(single, client_order_ref=None, status=None))
    assert [fact.kind for fact in child.facts] == ["EXECUTION"]
    assert child.facts[0].correlation.client_order_ref is None


def test_another_adapter_can_attest_revisions_without_native_id_parsing_in_transport():
    value=observation()
    revision=OptionExecutionRevision("provider.revision.feed","opaque/original",3,
        provider_id="provider-v3",order_namespace="provider.orders",native_execution_id="opaque/correction/three")
    revised=replace(value,session_key="provider.orders",executions=(replace(value.executions[0],
        execution_id="opaque/correction/three",revision=revision),))
    fill=next(f for f in native_event_facts(revised).facts if f.kind=="EXECUTION")
    assert fill.broker_execution_id=="opaque/original" and fill.revision==3
    assert revised.executions[0].execution_id=="opaque/correction/three"
