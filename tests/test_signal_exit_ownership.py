from copy import deepcopy
import json
from pathlib import Path

import pytest
from ati_shared_sdk.common.signal_exit_ownership import (
    validate_signal_exit_ownership, with_close_only_signal_exit_owner,
)
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_exit


def source():
    return json.loads((Path(__file__).parent / 'bbe73_calendar_source.json').read_text())


def test_existing_bbe73_exit_is_emitted_but_has_no_execution_owner():
    original = source()
    before = deepcopy(original)
    with pytest.raises(ValueError, match='signal_exit_owner_missing'):
        validate_signal_exit_ownership(original)
    repaired = with_close_only_signal_exit_owner(original, rule_id='bbe73.timed-exit-owner')
    validate_signal_exit_ownership(repaired)
    compiled = compile_strategy_v3_exit(repaired['runtimeSpecs']['eeSpec'], timeframe='5m')
    rule = compiled.strategy_ee_spec.layers.state[0]
    assert rule.params == {'ownershipScope': 'any_route', 'policy': 'close_only'}
    assert original == before
    repaired['runtimeSpecs']['eeSpec']['rules'].pop()
    assert repaired == before  # Every graph, clock, risk, source and stop field survives.


@pytest.mark.parametrize('fault', ['disabled', 'ignored', 'profit_layer', 'other_semantic'])
def test_nonconsuming_rule_does_not_satisfy_exit_intent(fault):
    value = with_close_only_signal_exit_owner(source(), rule_id='exit')
    rule = value['runtimeSpecs']['eeSpec']['rules'][-1]
    if fault == 'disabled': rule['enabled'] = False
    if fault == 'ignored': rule['triggerParams']['policy'] = 'ignore'
    if fault == 'profit_layer': rule['layer'] = 'profit'
    if fault == 'other_semantic': rule['semantic'] = 'time_stop.max_holding'
    with pytest.raises(ValueError, match='signal_exit_owner_missing'):
        validate_signal_exit_ownership(value)


@pytest.mark.parametrize('kind', ['disabled_node', 'disconnected', 'disabled_rule', 'no_exit', 'legacy'])
def test_only_active_strategy_v3_exits_require_an_owner(kind):
    value = source()
    node = next(n for n in value['nodes'] if n['type'] == 'decision.signal_rule_engine')
    if kind == 'disabled_node': node['enabled'] = False
    if kind == 'disconnected': value['edges'] = [e for e in value['edges'] if e['fromNodeId'] != node['nodeId']]
    if kind == 'disabled_rule':
        for group in [node['config'], *node['config'].get('featureSets', [])]:
            for rule in group.get('exitRules', []): rule['enabled'] = False
    if kind == 'no_exit':
        for group in [node['config'], *node['config'].get('featureSets', [])]: group['exitRules'] = []
    if kind == 'legacy': value['specLayeringMode'] = 'legacy_v2'
    validate_signal_exit_ownership(value)


def test_explicit_patch_does_not_overwrite_an_existing_owner():
    value = with_close_only_signal_exit_owner(source(), rule_id='exit')
    with pytest.raises(ValueError, match='existing_owner'):
        with_close_only_signal_exit_owner(value, rule_id='another')


@pytest.mark.parametrize('policy,scope', [('reduce_only', 'any_route'),
                                        ('close_only', 'entry_route_only')])
def test_explicit_partial_and_route_scoped_consumers_remain_authoritative(policy, scope):
    value = with_close_only_signal_exit_owner(source(), rule_id='exit')
    value['runtimeSpecs']['eeSpec']['rules'][-1]['triggerParams'] = {
        'policy': policy, 'ownershipScope': scope}
    before = deepcopy(value)
    validate_signal_exit_ownership(value)
    assert value == before
