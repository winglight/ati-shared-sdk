"""Real 23-node definition, synthetic bars; not a production throughput claim."""
import json

import pytest

from test_ordered_mtf_signal_pages import fixture, Observer, VARIABLES, OPTIONS
from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import FeatureCheckpointReplay
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine, _extract_signal_rows
from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import computation_plan_scope
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler


@pytest.mark.asyncio
async def test_wide_graph_pages_reuse_plans_and_preserve_full_rows_signals_and_restart(monkeypatch):
    workflow, rows, daily = fixture(1500)
    inputs = {'bars': {'bars': rows}, 'daily_bars': {'bars': daily}}
    original = await StrategyStudioWorkflowEngine().run(
        workflow, inputs=inputs, variables=VARIABLES, trusted_internal_replay=True)
    assert original.status == 'completed', original.error
    expected_rows = next(n.output['data']['featureRows'] for n in original.node_runs if n.node_id == 'targets')
    expected_signals = _extract_signal_rows(original.output)
    assert expected_signals
    compile_method = ComputationCompiler.compile
    calls = 0
    def observed(self, config):
        nonlocal calls
        calls += 1
        return compile_method(self, config)
    monkeypatch.setattr(ComputationCompiler, 'compile', observed)
    owner = FeatureCheckpointReplay(workflow, 'synthetic-working-set')
    states, signals, observer = {}, [], Observer()
    with computation_plan_scope():
        for start, end in [(0, 500), (500, 1000), (1000, 1500)]:
            result = await owner.run_signal_pages(observer, workflow, inputs=inputs,
                variables=VARIABLES, primary_bars=rows[start:end],
                source_identity='synthetic-working-set', page_size=137,
                computation_replay_states=states, **OPTIONS)
            assert result.status == 'completed', result.error
            signals.extend(_extract_signal_rows(result.output))
            saved = json.loads(json.dumps(owner.export_state(states)))
            owner = FeatureCheckpointReplay(workflow, 'synthetic-working-set')
            states = owner.restore_state(saved)
    assert observer.rows == expected_rows
    assert signals == expected_signals
    # Bound compilation by graph working set, rather than page/bar count. This
    # catches LRU churn without depending on a particular configured capacity.
    assert calls < len(workflow.nodes) * 2, calls
