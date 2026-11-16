"""Native single/multiple-lot terminal handling; supplied synthetic signals."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from ati_shared_sdk.common.historical_runtime.runner import HistoricalReplayRunner
from test_prepared_historical_replay import fixture


@pytest.mark.parametrize('capacity', [None, 2])
@pytest.mark.parametrize('flatten', [False, True])
@pytest.mark.parametrize('split', [False, True])
@pytest.mark.parametrize('session_boundary', [False, True])
def test_terminal_exact_pending_exit_fails_before_any_synthetic_settlement(capacity, flatten, split, session_boundary):
    args = fixture('reverse')
    args['workflow']['workflowConfig'].update(stateful=False, evaluationMode='vectorized')
    start = datetime.fromisoformat('2025-01-13T20:40:00+00:00')
    rows = [dict(timestamp=start+timedelta(minutes=5*i), symbol='QQQ', timeframe='5m',
                 open=100., high=101., low=99., close=100., volume=100., is_closed=True)
            for i in range(3)]
    signals = [dict(symbol='QQQ', timestamp=rows[i]['timestamp'], action=action,
        intent='OPEN' if action == 'BUY' else 'EXIT', quantity=1,
        metadata={'nextBarOpenContract':'exact_next_open.v1',
                  'expectedNextBarOpenEpoch':(rows[i]['timestamp']+timedelta(minutes=5)).timestamp()})
        for i,action in ([(0,'BUY'), (1,'BUY'), (2,'EXIT_LONG')] if capacity else [(0,'BUY'), (2,'EXIT_LONG')])]
    execution = {**args['execution'], 'flattenAtEnd':flatten}
    if capacity:
        execution['entryCapacitySpec'] = dict(schemaVersion='historical-entry-capacity.v1',
            maxConcurrentEntries=capacity, perEntryQuantity=1, directionPolicy='single_direction',
            oppositeSignalPolicy='close_only_when_enabled')
    runner = HistoricalReplayRunner(run_id='terminal-exit-fixture', workflow=args['workflow'],
        execution=execution, start=start, end=start+timedelta(minutes=15), signals=signals)
    if session_boundary:
        # Isolate the already-authorized session owner's boundary notification;
        # the kernel still owns every signal, pending order and trade operation.
        runner.request.execution.researchSessionWindows = []
        runner._historical_policies = replace(runner._historical_policies,
            session_equity_factory=lambda **kwargs: SimpleNamespace(
                observe_bar=lambda *a, **kw: None,
                is_final_session_close=lambda bar: bar['timestamp'] == rows[-1]['timestamp']))
    batches = [rows[:2], rows[2:]] if split else [rows]
    with pytest.raises(ValueError, match='exact_next_bar_open_exit_unavailable'):
        asyncio.run(runner.run(batches, total_bars=len(rows)))
    assert runner.state.trades == []
