"""BBE-71: exact native dependent kernels and replay-envelope ownership."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import math
import json

import pytest

from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import compile_runtime_computation_plan
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.computation_replay import supports_computation_replay
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def config():
    return {'version': 'computation_transform.v1', 'computations': [
        {'id': alias, 'kind': 'indicator', 'implementation': {'name': name, 'version': '1.0.0'},
         'inputs': {'source': {'type': 'series', 'ref': ref}}, 'parameters': {'length': length},
         'condition': {'type': 'always'}, 'outputs': {'value': alias}}
        for alias, name, ref, length in [('wt1', 'ema', 'source.ci', 21), ('wt2', 'sma', 'feature.wt1', 4)]]}


def rows(n=108):
    start = datetime(2025, 10, 1, 14, 30, tzinfo=UTC)
    return [{'timestamp': (start + timedelta(minutes=5*i)).isoformat(), 'symbol': 'QQQ', 'timeframe': '5m',
             'ci': None if i in (12, 70) else math.sin(i*.41)*100 + i*.01,
             'is_closed': True} for i in range(n)]


def frame(data, context=0):
    return {'type': 'feature_set', 'data': {'featureRows': data, 'latest': data[-1], 'rows': len(data)},
            'meta': {'incrementalReplayContextRows': context}}


async def transform(data, state=None, context=0, cfg=None):
    variables = {'__statefulIncrementalReplay__': True, 'symbol': 'QQQ', 'timeframe': '5m'}
    if state is not None:
        variables['__nativeComputationReplayStates__'] = state
    return await StrategyStudioWorkflowEngine().debug_node(node_type='feature.computation_transform',
        config=cfg or config(), resolved_inputs={'features': frame(data, context)}, variables=variables)


@pytest.mark.parametrize('chunk', [1, 2, 7, 21, 108])
def test_native_dependency_chain_matches_every_value_including_null_and_resume(chunk):
    cfg, data = config(), rows()
    plan = compile_runtime_computation_plan(cfg)
    assert supports_computation_replay(plan)
    executor = ComputationExecutor()
    expected = executor.execute(plan, data, variables={}, node_config=cfg).feature_rows
    state, actual = {}, []
    for start in range(0, len(data), chunk):
        page = data[start:start+chunk]
        result = executor.execute(plan, page, variables={}, node_config=cfg, replay_state=state)
        actual.extend(result.feature_rows[-len(page):])
        from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import encode_replay_state, decode_replay_state
        state = decode_replay_state(json.loads(json.dumps(encode_replay_state(state))))
    assert tuple(actual) == expected
    assert state['count'] == len(data)


@pytest.mark.parametrize('function', ['ln', 'log'])
@pytest.mark.parametrize('chunk', [1, 13, 29])
def test_logarithm_windows_and_evidence_match_full_transform(function, chunk):
    from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import decode_replay_state, encode_replay_state

    cfg, data = config(), rows()
    cfg['computations'].extend({
        'id': name, 'kind': 'formula',
        'implementation': {'name': 'feature_formula', 'version': '2.0.0'},
        'inputs': {'value': {'type': 'series', 'ref': reference}},
        'parameters': {'language': 'feature_formula.v2', 'expression': expression},
        'condition': {'type': 'always'}, 'outputs': {'value': name},
    } for name, reference, expression in [
        ('range_log', 'source.ci', f'{function}(highest(input.value, 14) - lowest(input.value, 14))'),
        ('sum_log', 'source.ci', f'{function}(rolling_sum(input.value, 14))'),
        ('previous_log', 'feature.range_log', 'input.value[-1]'),
    ])
    for index, row in enumerate(data):
        row['availableAt'] = (datetime.fromisoformat(row['timestamp']) + timedelta(minutes=index % 4)).isoformat()
    plan = compile_runtime_computation_plan(cfg)
    assert supports_computation_replay(plan)
    executor = ComputationExecutor()
    expected = executor.execute(plan, data, variables={}, node_config=cfg).feature_rows
    state, actual = {}, []
    for start in range(0, len(data), chunk):
        page = data[start:start + chunk]
        result = executor.execute(plan, page, variables={}, node_config=cfg, replay_state=state)
        actual.extend(result.feature_rows[-len(page):])
        assert len(state['previous_rows']) <= 14
        if start < 60 <= start + len(page):
            state = decode_replay_state(json.loads(json.dumps(encode_replay_state(state))))
    assert tuple(actual) == expected
    assert any(row['range_log'] is not None for row in actual)
    assert any(row['formulaEvidence']['sum_log']['reason'] == 'domain_error' for row in actual)


@pytest.mark.asyncio
async def test_context_only_is_exact_noop_and_keeps_previous_output():
    data, state = rows(2), {}
    first = await transform(data[:1], state)
    assert first.status == 'completed', first.error
    saved = deepcopy(state)
    same = await transform(data[:1], state, context=1)
    assert same.status == 'completed', same.error
    assert same.output['data'] == first.output['data']
    assert same.output['meta']['incrementalReplayContextRows'] == 1
    assert state == saved
    second = await transform(data, state, context=1)
    assert second.status == 'completed', second.error
    assert second.output['meta']['incrementalReplayContextRows'] == 1
    assert second.output['data']['featureRows'][0] == first.output['data']['latest']
    assert state['debug-node']['count'] == 2


@pytest.mark.asyncio
async def test_transform_accepts_upstream_context_longer_than_its_checkpoint():
    data, state = rows(40), {}
    first = await transform(data[:30], state)
    assert first.status == 'completed', first.error
    saved = deepcopy(state)
    context_only = await transform(data[25:30], state, context=5)
    assert context_only.status == 'completed', context_only.error
    assert context_only.output['data']['latest'] == first.output['data']['latest']
    assert state == saved

    changed = deepcopy(data[25:])
    changed[4]['ci'] += 1
    rejected = await transform(changed, state, context=5)
    assert rejected.error == 'computation_replay_context_mismatch'
    assert state == saved

    resumed = await transform(data[25:], state, context=5)
    assert resumed.status == 'completed', resumed.error
    expected = await transform(data, {})
    assert resumed.output['data']['featureRows'][-10:] == expected.output['data']['featureRows'][-10:]
    assert state['debug-node']['count'] == len(data)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['unmarked', 'changed_context', 'out_of_order', 'bad_marker', 'plan_changed'])
async def test_invalid_context_and_repeated_clock_fail_without_checkpoint_mutation(case):
    data, state = rows(4), {}
    assert (await transform(data[:2], state)).status == 'completed'
    saved = deepcopy(state)
    page, marker, cfg = data[1:3], 1, config()
    if case == 'unmarked': marker = 0
    elif case == 'changed_context': page = deepcopy(page); page[0]['ci'] += 1
    elif case == 'out_of_order': page = [data[1], data[3], data[2]]
    elif case == 'bad_marker': marker = True
    else: cfg['computations'][0]['parameters']['length'] = 22
    result = await transform(page, state, context=marker, cfg=cfg)
    assert result.status == 'failed'
    assert state == saved


@pytest.mark.asyncio
async def test_missing_checkpoint_rejected_even_on_first_scoring_bar():
    result = await transform(rows(1))
    assert result.status == 'failed'
    assert result.error == 'computation_incremental_checkpoint_required'


@pytest.mark.asyncio
async def test_transform_preserves_causal_late_open_and_unknown_evidence():
    data = rows(3)
    data[0]['availableAt'] = '2025-10-01T15:30:00+00:00'
    data[1]['is_closed'] = False
    data[2]['availableAt'] = None
    result = await transform(data, {})
    assert result.status == 'completed', result.error
    actual = result.output['data']['featureRows']
    assert actual[0]['availableAt'] == data[0]['availableAt']
    assert actual[1]['is_closed'] is False
    assert actual[2]['availableAt'] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('flags', [{'closed': False}, {'isClosed': False},
    {'is_closed': False}, {'closed': False, 'is_closed': True},
    {'closed': True, 'isClosed': False}, {'closed': None}])
async def test_all_open_or_unknown_closure_spellings_remain_unclosed(flags):
    data = rows(1)
    data[0].pop('is_closed')
    data[0].update(flags)
    result = await transform(data, {})
    assert result.status == 'completed', result.error
    assert result.output['data']['latest']['is_closed'] is False


def test_failure_after_first_kernel_advance_rolls_back_and_same_page_retries():
    cfg, data = config(), rows(12)
    plan = compile_runtime_computation_plan(cfg)
    executor, state = ComputationExecutor(), {}
    executor.execute(plan, data[:5], variables={}, node_config=cfg, replay_state=state)
    saved = deepcopy(state)
    native = executor._kind_executors['indicator']
    calls = []

    def fail_second(computation, *args, **kwargs):
        calls.append(computation.computation_id)
        if len(calls) == 2:
            raise ValueError('second_kernel_failed_after_ema_advance')
        return native(computation, *args, **kwargs)

    executor._kind_executors['indicator'] = fail_second
    with pytest.raises(ValueError, match='second_kernel_failed'):
        executor.execute(plan, data[5:], variables={}, node_config=cfg, replay_state=state)
    assert calls == ['wt1', 'wt2']
    assert state == saved
    executor._kind_executors['indicator'] = native
    retried = executor.execute(plan, data[5:], variables={}, node_config=cfg, replay_state=state)
    expected = executor.execute(plan, data, variables={}, node_config=cfg)
    assert retried.feature_rows[-7:] == expected.feature_rows[-7:]
    assert state['count'] == len(data)
