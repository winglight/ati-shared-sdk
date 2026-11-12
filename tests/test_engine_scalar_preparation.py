"""Prepared plans are private, bounded, configuration-aware engine acceleration."""
import copy
from datetime import UTC, datetime, timedelta

import pytest
from ati_shared_sdk.common.strategy_semantics import prepared_state_machine as prepared
from ati_shared_sdk.common.workflow_runtime import workflow_engine as runtime


def config(value=1):
    return {'version': 'feature_state_machine.v1', 'partitionBy': ['symbol'],
        'windows': {'positive': f'close > {value}'}, 'machines': [],
        'exports': {'value': 'positive'}}


async def execute(engine, config_value, *, bar=0):
    row = dict(symbol='TEST', timeframe='5m', timestamp=(datetime(2025, 1, 2, tzinfo=UTC)
        + timedelta(minutes=bar * 5)).isoformat(), open=2., high=3., low=1., close=2., volume=100.)
    result = await engine.debug_node(node_type='feature.state_machine', config=config_value,
        resolved_inputs={'features': {'type': 'feature_set', 'data': {'featureRows': [row]}}})
    assert result.status == 'completed', result.error
    return result.output['data']['latest']


@pytest.mark.asyncio
async def test_same_config_reuses_owned_plan_and_changed_config_is_observed(monkeypatch):
    engine = runtime.StrategyStudioWorkflowEngine()
    calls = []
    original = prepared._prepare_state_machine
    def capture(program):
        result = original(program)
        calls.append(result)
        return result
    monkeypatch.setattr(prepared, '_prepare_state_machine', capture)
    source = config()
    assert (await execute(engine, source))['value'] is True
    assert (await execute(engine, copy.deepcopy(source), bar=1))['value'] is True
    assert len(calls) == 1
    source['windows']['positive'] = 'close > 3'
    assert (await execute(engine, source, bar=2))['value'] is False
    assert len(calls) == 2
    assert calls[0].program.config['windows']['positive'] == 'close > 1'


@pytest.mark.asyncio
async def test_additional_prepared_cache_is_bounded_and_eviction_is_semantics_free():
    engine = runtime.StrategyStudioWorkflowEngine()
    for i in range(40):
        assert (await execute(engine, config(i)))['value'] is (i < 2)
        assert len(engine._prepared_state_machine_cache) <= 32
    assert (await execute(engine, config(0)))['value'] is True


@pytest.mark.asyncio
async def test_custom_engine_scan_receives_original_call_protocol(monkeypatch):
    engine = runtime.StrategyStudioWorkflowEngine()
    original = runtime.scan_state_machine
    calls = []
    def custom(rows, program, *, checkpoints):
        calls.append(program)
        return original(rows, program, checkpoints=checkpoints)
    monkeypatch.setattr(runtime, 'scan_state_machine', custom)
    assert (await execute(engine, config()))['value'] is True
    assert len(calls) == 1
    assert not engine._prepared_state_machine_cache


@pytest.mark.asyncio
async def test_custom_compiler_keeps_its_mutable_program_protocol(monkeypatch):
    engine = runtime.StrategyStudioWorkflowEngine()
    program = runtime.compile_state_machine_config(config())
    monkeypatch.setattr(runtime, 'compile_state_machine_config', lambda _: program)
    assert (await execute(engine, config()))['value'] is True
    assert not engine._prepared_state_machine_cache
    program.windows.outputs['positive'].tree.body.comparators[0].value = 3
    assert (await execute(engine, config(), bar=1))['value'] is False
