"""Entry guardrails must reach the actual batch consumed by Trading."""
import asyncio
from copy import deepcopy

import pytest

from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


@pytest.mark.parametrize('mode', ['live', 'paper', 'realtime', 'research', 'replay'])
@pytest.mark.parametrize('data_only', [False, True])
@pytest.mark.parametrize('include_exit', [False, True])
def test_blocked_entry_cannot_escape_through_runtime_or_latest_signal(mode, data_only, include_exit):
    entry = dict(action='BUY', side='long', symbol='MNQ', timestamp='2026-11-12T14:55:00Z', price=100)
    exit_row = {**entry, 'action': 'EXIT_SHORT', 'side': 'short'}
    history = [{**entry, 'timestamp': '2026-11-11T14:55:00Z'}]
    current = [entry, *([exit_row] if include_exit else [])]
    data = {**entry, 'signals': history, 'runtimeSignals': current, 'latestSignal': current[-1]}
    original = deepcopy(data)
    decision = data if data_only else {'type': 'decision_result', 'data': data, **data}

    async def run():
        engine = StrategyStudioWorkflowEngine()
        guarded = await engine.debug_node(node_type='risk.trend_guardrails', runtime_mode="live" if mode == "realtime" else mode, variables={"runtimeMode": mode},
            resolved_inputs={'decision': decision, 'featuresList': [
                {'data': {'latest': {'direction': 'short'}}},
                {'data': {'latest': {'direction': 'short'}}}]})
        assert guarded.status == 'completed', guarded.error
        out = guarded.output
        assert out['data']['preEntryRisk']['decision'] == 'block'
        expected = [exit_row] if include_exit else []
        assert out['runtimeSignals'] == out['data']['runtimeSignals'] == expected
        assert out['latestSignal'] == out['data']['latestSignal'] == (exit_row if include_exit else None)
        assert out['signals'] == history, 'historical observations are retained'
        # Production graph edges commonly project only $.data.
        for value in [out, out['data']]:
            batch = await engine.debug_node(node_type='execution.trade_signal_batch', runtime_mode="live" if mode == "realtime" else mode, variables={"runtimeMode": mode},
                resolved_inputs={'decision': value})
            assert batch.status == 'completed', batch.error
            assert [row['action'] for row in batch.output['runtimeSignals']] == ([exit_row['action']] if include_exit else [])
        assert data == original, 'guardrails do not mutate their upstream node'
    asyncio.run(run())
