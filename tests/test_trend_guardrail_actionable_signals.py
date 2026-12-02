"""Entry guardrails must reach the actual batch consumed by Trading."""
import asyncio
from copy import deepcopy

import pytest

from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.risk.pre_entry import evaluate_pre_entry_trend_risk


@pytest.mark.parametrize(('action', 'bias', 'trend'), [
    ('BUY', 'long', 1), ('BUY', 'long', 2),
    ('SELL', 'short', -1), ('SELL', 'short', -2),
])
@pytest.mark.parametrize('alignment', ['aligned', 'primary_conflict', 'higher_conflict'])
def test_numeric_trendtracker_direction_reaches_the_runtime_batch(action, bias, trend, alignment):
    opposite_bias = {'long': 'short', 'short': 'long'}[bias]
    primary_bias = opposite_bias if alignment == 'primary_conflict' else bias
    entry = dict(action=action, side=action, trend=-trend if alignment == 'primary_conflict' else trend, symbol='MNQ',
                 timestamp='2026-12-01T15:55:00Z', price=27445.75, hma=27285.31, adx=23.49)
    decision = {'data': entry, 'runtimeSignals': [entry], 'latestSignal': entry}
    second_bias = opposite_bias if alignment == 'higher_conflict' else bias
    confirming = [{'data': {'latest': {'direction': side}}} for side in (bias, second_bias)]
    config = {'requireMtfAlignment': True, 'blockOnMissingHtf': True,
              'allowThreshold': 0.7, 'degradeThreshold': 0.5}
    expected = 'allow' if alignment == 'aligned' else 'block'

    async def run():
        engine = StrategyStudioWorkflowEngine()
        guarded = await engine.debug_node(
            node_type='risk.trend_guardrails', runtime_mode='live', config=config,
            resolved_inputs={'decision': decision, 'featuresList': confirming},
        )
        assert guarded.status == 'completed', guarded.error
        risk = guarded.output['data']['preEntryRisk']
        assert risk['diagnostics']['primaryBias'] == primary_bias
        assert risk['decision'] == expected
        batch = await engine.debug_node(
            node_type='execution.trade_signal_batch', runtime_mode='live',
            resolved_inputs={'decision': guarded.output['data']},
        )
        assert batch.status == 'completed', batch.error
        assert [signal['action'] for signal in batch.output['runtimeSignals']] == (
            [action] if alignment == 'aligned' else []
        )

    asyncio.run(run())
    public = evaluate_pre_entry_trend_risk(
        decision=decision, features={'latest': entry}, trend_features=confirming, config=config,
    )
    assert public.diagnostics['primaryBias'] == primary_bias
    assert public.decision == expected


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
