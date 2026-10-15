import pytest

from ati_shared_sdk.common.workflow_runtime.row_merge import compile_row_merge_config, merge_row_aligned_features
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.strategy_semantics.signal_rule_engine_dsl import evaluate_signal_rule_engine_feature_sets_vectorized


@pytest.mark.parametrize('timeframe', ['5m', 'bar_5m'])
@pytest.mark.parametrize('trigger', ['1m', '5m'])
def test_merge_transform_keeps_primary_clock_on_another_timeframe_trigger(timeframe, trigger):
    base = {'symbol': 'MNQ', 'timestamp': '2026-10-15T14:00:00+00:00',
            'end': '2026-10-15T14:05:00+00:00', 'timeframe': timeframe,
            'is_closed': True, 'availableAt': '2026-10-15T14:05:00+00:00',
            'eventTime': '2026-10-15T14:00:00+00:00', 'close': 100.0}
    plan = compile_row_merge_config({
        'version': 'row_merge.v1', 'primaryInputAlias': 'base',
        'inputs': [{'inputAlias': 'base', 'select': [{'field': 'close'}]},
                   {'inputAlias': 'profile', 'select': [{'field': 'poc'}]}],
    })
    merged = merge_row_aligned_features({'base': [base], 'profile': [
        {'symbol': 'MNQ', 'timestamp': base['timestamp'], 'poc': 99.0},
    ]}, plan=plan)
    assert merged[0]['end'] == base['end']
    assert merged[0]['timeframe'] == timeframe
    assert merged[0]['availableAt'] == base['availableAt']
    config = {'version': 'computation_transform.v1', 'computations': [{
        'id': 'ready', 'kind': 'formula',
        'implementation': {'name': 'feature_formula', 'version': '2.0.0'},
        'inputs': {'price': {'type': 'series', 'ref': 'source.close'}},
        'parameters': {'expression': 'input.price > 0', 'language': 'feature_formula.v2'},
        'condition': {'type': 'always'}, 'outputs': {'value': 'ready'},
    }]}
    transformed = ComputationExecutor().execute(ComputationCompiler().compile(config), merged,
        variables={'symbol': 'MNQ', 'timeframe': trigger}, node_config=config).feature_rows
    assert transformed[0]['end'] == base['end']
    assert transformed[0]['timeframe'] == timeframe
    signal_config = {'version': 'signal_rule_engine.dsl.v3', 'direction': 'long_only',
        'anchorInput': 'base', 'alignment': {'mode': 'exact', 'onMissing': 'unknown'},
        'unknownPolicy': 'no_signal', 'featureSetCombine': {'entry': 'all', 'exit': 'any'},
        'featureSets': [{'inputAlias': 'base', 'inputAliases': ['base', 'context'],
            'entryCombine': 'all', 'exitCombine': 'any', 'exitRules': [],
            'entryRules': [{'id': 'ready', 'side': 'long',
                'left': {'type': 'feature', 'ref': 'ready'}, 'operator': 'eq',
                'right': {'type': 'constant', 'value': True}}]}]}
    result = evaluate_signal_rule_engine_feature_sets_vectorized(
        {'base': [base], 'context': transformed}, [base], signal_config,
        symbol='MNQ', timeframe=trigger)
    assert len(result.signals) == 1
