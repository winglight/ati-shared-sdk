"""Required state-chain inputs survive context projection; unused columns do not."""
from types import SimpleNamespace as NS
from copy import deepcopy
import pytest
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.strategy_semantics.asof_join import causal_asof_join
from ati_shared_sdk.common.strategy_semantics.signal_rule_engine_dsl import evaluate_signal_rule_engine_feature_sets_vectorized


def graph(alias='main'):
    rules = {'version': 'signal_rule_engine.dsl.v3', 'direction': 'long_only', 'anchorInput': alias,
        'featureSets': [{'inputAlias': alias, 'entryRules': [{'id': 'green', 'side': 'long', 'operator': 'is_true',
            'left': {'type': 'feature', 'ref': 'greenSignal'}}], 'exitRules': [{'id': 'ce', 'side': 'long', 'operator': 'is_true',
            'left': {'type': 'feature', 'ref': 'chandelierSellSignal'}}]}]}
    join = NS(node_id='join', type='feature.asof_join', enabled=True, config={'version': 'feature_asof_join.v1', 'outputFeatures': ['ctx_15m_filter'],
        'prefixByTimeframe': True, 'prefixLeading': 'ctx_', 'prefixSeparator': '_', 'direction': 'backward',
        'leftTime': 'end', 'rightTime': 'end', 'requireClosed': True})
    state = NS(node_id='state', type='feature.state_machine', enabled=True, config={})
    decision = NS(node_id='decision', type='decision.signal_rule_engine', enabled=True, config=rules)
    edges = [NS(from_node_id='state', to_node_id='join', to_input_key='primary', to_input_alias=None, from_path='$', when=None),
        NS(from_node_id='join', to_node_id='decision', to_input_key='features', to_input_alias=alias, from_path='$', when=None)]
    return join, NS(nodes=[state,join,decision], edges=edges), decision


def test_green_and_chandelier_exit_are_preserved_and_run_on_native_signal_engine():
    join, workflow, decision = graph()
    required = StrategyStudioWorkflowEngine._cascaded_asof_primary_fields(join, workflow)
    assert required == {'greenSignal','chandelierSellSignal'}
    primary = [{'symbol': 'TEST', 'timeframe': '5m', 'timestamp': t, 'end': t, 'close': 100,
        'greenSignal': green, 'chandelierSellSignal': sell, 'unusedPrimary': 'not requested'}
        for t,green,sell in [('2026-01-02T14:40:00Z',True,False),('2026-01-02T14:45:00Z',False,True)]]
    context = [[{'symbol': 'TEST', 'timeframe': '15m', 'end': '2026-01-02T14:30:00Z', 'filter': True}]]
    original = deepcopy(primary)
    joined = causal_asof_join(primary, context, config=join.config, required_primary_fields=required)
    assert all('unusedPrimary' not in row and row['ctx_15m_filter'] is True for row in joined)
    result = evaluate_signal_rule_engine_feature_sets_vectorized({'main': joined}, primary, decision.config, symbol='TEST', timeframe='5m')
    assert [signal['action'] for signal in result.signals] == ['BUY', 'EXIT_LONG']
    assert primary == original


@pytest.mark.parametrize('unsafe', ['other_alias','conditional','projected_path'])
def test_unwired_or_conditional_consumers_do_not_grant_feature_preservation(unsafe):
    join, workflow, _ = graph()
    if unsafe == 'other_alias': workflow.edges[-1].to_input_alias = 'other'
    if unsafe == 'conditional': workflow.edges[-1].when = 'condition'
    if unsafe == 'projected_path': workflow.edges[-1].from_path = '$.data.latest'
    assert not StrategyStudioWorkflowEngine._cascaded_asof_primary_fields(join, workflow)
