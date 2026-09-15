from ati_shared_sdk.common.risk_ee_spec import (
    build_strategy_signal_exit_engine_spec,
    require_executable_exit_engine_spec,
)


def test_strategy_signal_exit_spec_is_close_only_and_executable() -> None:
    spec = build_strategy_signal_exit_engine_spec(
        workflow_id="wf-signal",
        symbols=[" mnq "],
        timeframe="5m",
    )
    payload = spec.model_dump(mode="json", by_alias=True, exclude_none=True)
    state_rules = payload["strategyEESpec"]["layers"]["state"]
    assert payload["schemaVersion"] == "ee.v2"
    assert payload["strategyEESpec"]["layers"]["risk"] == []
    assert payload["strategyEESpec"]["layers"]["profit"] == []
    assert state_rules[0]["ruleId"] == "reverse_signal.reduce_then_close"
    assert state_rules[0]["params"] == {
        "mode": "close_immediately",
        "policy": "close_only",
        "ownershipScope": "any_route",
    }
    assert require_executable_exit_engine_spec(spec, context="test") == spec
