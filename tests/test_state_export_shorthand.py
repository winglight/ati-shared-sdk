from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from ati_shared_sdk.common.strategy_semantics.state_machine import (
    StateMachineError, compile_state_machine_config, scan_state_machine,
)


def config():
    return {'version': 'feature_state_machine.v1', 'partitionBy': ['symbol'], 'orderBy': 'timestamp',
        'evaluation': {'trigger': 'bar_close', 'transitionPolicy': 'first_match',
                       'assignments': 'simultaneous', 'nullConditionPolicy': 'false'},
        'machines': [{'id': 'session-cycle', 'initialState': 'READY',
            'variables': {'sequence': {'type': 'number', 'initial': 0},
                          'checkpointActive': {'type': 'boolean', 'initial': False},
                          'sessionContext': {'type': 'number', 'initial': None}},
            'transitions': [{'id': 'advance', 'from': 'READY', 'to': 'READY', 'when': 'close > open',
                'set': {'sequence': 'sequence + 1', 'checkpointActive': True, 'sessionContext': 'close'}}]}],
        'exports': {'context': 'sessionContext', 'sequenceCount': 'sequence',
                    'active': 'checkpointActive', 'eligible': 'checkpointActive and sequence >= 2'}}


def rows():
    origin = datetime(2026, 10, 1, 13, 30, tzinfo=timezone.utc)
    return [{'symbol': symbol, 'timestamp': (origin + timedelta(minutes=5*i)).isoformat(),
             'open': 100, 'high': 106, 'low': 99, 'close': 101 + i, 'volume': 10,
             'timeframe': '5m'} for symbol in ['MES', 'MNQ'] for i in range(4)]


def test_shorthand_equals_qualified_exports_and_checkpoint_continuation_without_mutation():
    bare = config()
    before = deepcopy(bare)
    qualified = deepcopy(bare)
    qualified['exports'] = {key: expression.replace('sessionContext', "machine['session-cycle'].variables.sessionContext")
        .replace('checkpointActive', "machine['session-cycle'].variables.checkpointActive")
        .replace('sequence', "machine['session-cycle'].variables.sequence")
        for key, expression in bare['exports'].items()}
    compiled = compile_state_machine_config(bare, available_features={'open', 'close'})
    full = scan_state_machine(rows(), compiled)
    reference = scan_state_machine(rows(), qualified)
    assert full.feature_rows == reference.feature_rows
    assert full.transition_trace == reference.transition_trace
    data = rows()
    first = scan_state_machine([r for r in data if r['close'] < 103], compiled)
    second = scan_state_machine([r for r in data if r['close'] >= 103], compiled, checkpoints=first.checkpoints)
    assert sorted(first.feature_rows + second.feature_rows, key=lambda r: (r['symbol'], r['timestamp'])) == full.feature_rows
    assert second.checkpoints == full.checkpoints
    assert bare == before and compiled.config == before
    assert full.feature_rows[-1]['sequenceCount'] == 4
    assert full.feature_rows[-1]['eligible'] is True


@pytest.mark.parametrize('collision', ['machine', 'upstream', 'window', 'parameter', 'reserved'])
def test_ambiguous_bare_exports_require_explicit_scope(collision):
    value = config()
    available = {'open', 'close'}
    if collision == 'machine':
        other = deepcopy(value['machines'][0]); other['id'] = 'other'
        value['machines'].append(other)
    elif collision == 'upstream':
        available.add('sequence')
    elif collision == 'window':
        value['windows'] = {'sequence': 'close'}
    elif collision == 'parameter':
        value['parameters'] = {'sequence': 1}
    else:
        value['machines'][0]['variables']['barIndex'] = {'initial': 0}
        value['exports'] = {'value': 'barIndex'}
    with pytest.raises(StateMachineError) as caught:
        compile_state_machine_config(value, available_features=available)
    assert caught.value.code in {'state_machine_export_reference_invalid', 'state_machine_parameter_reference_invalid'}


@pytest.mark.asyncio
async def test_state_exports_feed_timestamp_indicator_through_real_feature_nodes():
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
    engine = StrategyStudioWorkflowEngine()
    bars = [r for r in rows() if r['symbol'] == 'MES']
    bars += [{**r, 'timestamp': (datetime.fromisoformat(r['timestamp']) + timedelta(days=1)).isoformat()} for r in bars]
    adapter = await engine.debug_node(node_type='feature.indicator_pack',
        config={'version': 'indicator_pack.v3', 'computations': []}, resolved_inputs={'bars': bars},
        variables={'symbol': 'MES', 'timeframe': '5m'})
    assert adapter.status == 'completed', adapter.error
    state = await engine.debug_node(node_type='feature.state_machine', config=config(),
        resolved_inputs={'features': adapter.output}, variables={'symbol': 'MES', 'timeframe': '5m'})
    assert state.status == 'completed', state.error
    noise = {'version': 'computation_transform.v1', 'computations': [{
        'id': 'noise', 'kind': 'indicator', 'implementation': {'name': 'intraday_noise_area', 'version': '1.0.0'},
        'inputs': {name: {'type': 'series', 'ref': 'source.' + name} for name in ['open', 'close', 'timestamp']},
        'parameters': {'sessions': 1, 'minimumPeriods': 1, 'volatilityMultiplier': 1,
                       'sessionTimezone': 'America/New_York', 'sessionOpenTime': '09:30',
                       'sessionCloseTime': '16:00', 'bucketMinutes': 5},
        'condition': {'type': 'always'},
        'outputs': {'upper': 'upperBand', 'lower': 'lowerBand', 'averageMove': 'averageMove',
                    'sessionOpen': 'sessionOpen', 'previousClose': 'previousClose'},
    }]}
    result = await engine.debug_node(node_type='feature.computation_transform', config=noise,
        resolved_inputs={'features': state.output}, variables={'symbol': 'MES', 'timeframe': '5m'})
    assert result.status == 'completed', result.error
    before, after = state.output['data']['featureRows'], result.output['data']['featureRows']
    instant = lambda value: datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    assert [instant(r['timestamp']) for r in after] == [instant(r['timestamp']) for r in before]
    assert [r['time'] for r in after] == [r['time'] for r in before]
    assert [r['active'] for r in after] == [r['active'] for r in before]
    assert after[-1]['upperBand'] is not None


def test_precompiled_shorthand_cannot_shadow_runtime_fields():
    value = config()
    program = compile_state_machine_config(value)
    with pytest.raises(StateMachineError, match='Ambiguous export variable'):
        scan_state_machine([{**rows()[0], 'sequence': 99}], program)
    value['exports'] = {'count': "machine['session-cycle'].variables.sequence"}
    result = scan_state_machine([{**rows()[0], 'sequence': 99}], value)
    assert result.feature_rows[0]['count'] == 1
