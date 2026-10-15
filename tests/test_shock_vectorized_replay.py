"""Exact frozen-graph parity, including mature quantiles and nonempty signals."""
import asyncio
import importlib.util
from pathlib import Path

from ati_shared_sdk.common.workflow_runtime import computation_executor as executor_module
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine

_fixture_path = Path(__file__).resolve().parents[1] / 'benchmarks/shock_fixture.py'
_spec = importlib.util.spec_from_file_location('shock_fixture', _fixture_path)
_fixture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_fixture)


def test_frozen_shock_features_and_nonempty_workflow_signals_are_exact(monkeypatch):
    rows = _fixture.bars(25000)
    payload = _fixture.workflow_payload()
    config = next(node['config'] for node in payload['nodes'] if node['nodeId'] == 'features')
    plan = ComputationCompiler().compile(config)
    workflow = StrategyStudioWorkflowDefinition.model_validate(payload)
    variables = {'symbol': 'SPY', 'timeframe': '1m', 'runtimeMode': 'backtest'}
    helper = executor_module.try_evaluate_formula_vectorized

    def run():
        result = asyncio.run(StrategyStudioWorkflowEngine().run(
            workflow, inputs={'bars': rows, 'symbol': 'SPY', 'timeframe': '1m'},
            variables=variables, trusted_internal_replay=True, compact_internal_replay=True))
        assert result.status == 'completed', result.error
        return result.output

    monkeypatch.setattr(executor_module, 'try_evaluate_formula_vectorized', lambda *args: None)
    expected_features = ComputationExecutor().execute(plan, rows, variables=variables, node_config=config).feature_rows
    expected = run()
    assert len(expected['data']['signals']) == 8
    assert any(row['shockThreshold'] is not None for row in expected_features)
    assert any(row['shockEvent'] and row['standardizedShock'] > 0 for row in expected_features)
    assert any(row['shockEvent'] and row['standardizedShock'] < 0 for row in expected_features)

    calls = []
    def tracked(*args):
        result = helper(*args)
        calls.append(result is not None)
        return result
    monkeypatch.setattr(executor_module, 'try_evaluate_formula_vectorized', tracked)
    actual_features = ComputationExecutor().execute(plan, rows, variables=variables, node_config=config).feature_rows
    assert actual_features == expected_features
    assert run() == expected
    assert len(calls) == 18 and all(calls)  # Eight formulas + one condition, twice.
