from ati_shared_sdk.common.risk_ee_spec import (
    build_strategy_signal_exit_engine_spec,
    require_executable_exit_engine_spec,
)
import pytest
from ati_shared_sdk.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition
from ati_shared_sdk.common.historical_runtime.replay import evaluate_exit_batch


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


@pytest.mark.parametrize('side,signal,expected', [
    ('long', 'SELL', 'EXIT_POSITION'), ('short', 'BUY', 'EXIT_POSITION'),
    ('long', 'EXIT_LONG', 'EXIT_POSITION'), ('short', 'EXIT_SHORT', 'EXIT_POSITION'),
    ('long', 'BUY', 'NO_ACTION'), ('short', 'SELL', 'NO_ACTION'),
])
def test_strategy_signal_consumer_needs_opposing_output_not_dsl_exit_rules(side, signal, expected):
    # Existing strategy_signal scenarios need only the actual strategy output.
    # No workflow/decision.exitRules or no-overnight Risk policy is an input.
    spec = build_strategy_signal_exit_engine_spec(workflow_id='strategy-signal',
        symbols=['MNQ'], timeframe='1h')
    context = EEContext(position=EEPosition(symbol='MNQ', side=side,
                                           quantity=1, entryPrice=20000))
    decision, _, selected = evaluate_exit_batch(spec, context,
        EEMarketSnapshot(price=20010, timeframe='1h', isBarClose=True),
        [{'symbol': 'MNQ', 'action': signal}])
    assert decision.action.type == expected
    if expected == 'EXIT_POSITION':
        assert selected['action'] == signal
        assert decision.explanation['policy'] == 'close_only'
        assert decision.source.rule_id == 'reverse_signal.reduce_then_close'
    else:
        assert selected is None
