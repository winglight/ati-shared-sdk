"""Native single/multiple-lot terminal handling; supplied synthetic signals."""
import asyncio
import json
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


@pytest.mark.parametrize('enabled', [False, True])
@pytest.mark.parametrize('split', [False, True])
@pytest.mark.parametrize('exit_expires', [False, True])
def test_same_open_reentry_has_separate_fills_and_fees(enabled, split, exit_expires):
    args = fixture('reverse')
    args['workflow']['workflowConfig'].update(stateful=False, evaluationMode='vectorized')
    start = datetime.fromisoformat('2025-01-13T16:00:00+00:00')
    rows = [dict(timestamp=start + timedelta(minutes=5 * index), symbol='QQQ', timeframe='5m',
                 open=100. + index, high=101. + index, low=99. + index, close=100. + index,
                 volume=100., is_closed=True) for index in range(6)]
    signals = [dict(symbol='QQQ', timestamp=rows[index]['timestamp'], action=action,
                    intent=intent, quantity=1, orderType='MKT',
                    **({'maxAgeBars': 1} if exit_expires and index == 2 and intent == 'EXIT' else {}))
               for index, action, intent in ((0, 'BUY', 'OPEN'), (2, 'EXIT_LONG', 'EXIT'),
                                             (2, 'BUY', 'OPEN'), (4, 'EXIT_LONG', 'EXIT'))]
    execution = {**args['execution'], 'fillModel': {'type': 'next_bar_open', 'sameOpenReentry': enabled}}
    runner = HistoricalReplayRunner(run_id='same-open-fixture', workflow=args['workflow'], execution=execution,
                                    start=start, end=start + timedelta(minutes=30), signals=signals)
    asyncio.run(runner.run([rows[:3], rows[3:]] if split else [rows], total_bars=len(rows)))
    trades = runner.state.trades
    if exit_expires:
        trade, = trades
        assert trade.exit_time == rows[5]['timestamp']
        return
    assert len(trades) == (2 if enabled else 1)
    assert trades[0].exit_time == rows[3]['timestamp']
    if enabled:
        assert trades[1].entry_time == trades[0].exit_time
        assert trades[1].entry_price == trades[0].exit_price == rows[3]['open']
        assert trades[1].pnl == pytest.approx(trades[0].pnl)
        assert trades[0].pnl < 2  # Each round trip charges its own commission.


@pytest.mark.parametrize('dual_touch', [False, True])
def test_minute_replay_builds_2r_from_observed_open_and_favors_stop(dual_touch):
    args = fixture()
    workflow = json.loads(json.dumps(args['workflow']).replace('QQQ', 'NQ').replace('5m', '1m'))
    workflow['workflowConfig'].update(stateful=False, evaluationMode='vectorized')
    workflow['runtimeSpecs']['eeSpec']['rules'] = [
        {'ruleId': 'stop', 'layer': 'risk', 'semantic': 'hard_stop.reference_price', 'enabled': True,
         'triggerParams': {'mode': 'reference_price', 'reference': 'stop', 'offsetTicks': 1, 'tickSize': .25}},
        {'ruleId': 'target', 'layer': 'profit', 'semantic': 'take_profit.rr', 'enabled': True,
         'triggerParams': {'rr': 2}},
    ]
    start = datetime.fromisoformat('2025-01-13T15:04:00+00:00')
    rows = [dict(timestamp=start + timedelta(minutes=index), symbol='NQ', timeframe='1m',
                 open=opened, high=high, low=low, close=closed, volume=100., is_closed=True)
            for index, (opened, high, low, closed) in enumerate([
                (100., 101., 100., 101.), (102., 106.25, 100., 104.),
                (104., 107., 99. if dual_touch else 101., 105.),
            ])]
    signal = {'symbol': 'NQ', 'timestamp': start, 'action': 'BUY', 'intent': 'OPEN', 'quantity': 1,
              'orderType': 'MKT', 'referenceLevels': {'stop': 100.}, 'metadata': {
                  'nextBarOpenContract': 'exact_next_open.v1',
                  'expectedNextBarOpenEpoch': rows[1]['timestamp'].timestamp(),
              }}
    runner = HistoricalReplayRunner(run_id='minute-protection-fixture', workflow=workflow,
                                    execution=args['execution'], start=start,
                                    end=start + timedelta(minutes=3), signals=[signal])
    asyncio.run(runner.run([rows[:2], rows[2:]], total_bars=len(rows)))
    trade, = runner.state.trades
    assert trade.entry_time == rows[1]['timestamp']
    assert trade.entry_price == 102.
    assert trade.exit_price == (99.75 if dual_touch else 106.5)


@pytest.mark.parametrize("missing_exit_minute", [False, True])
@pytest.mark.parametrize("split", [False, True])
def test_cash_session_hold_uses_calendar_and_charges_both_same_open_fills(missing_exit_minute, split):
    args = fixture()
    workflow = json.loads(json.dumps(args["workflow"]).replace("QQQ", "MNQ").replace("5m", "1m"))
    workflow["workflowConfig"].update(stateful=False, evaluationMode="vectorized")
    workflow["runtimeSpecs"]["eeSpec"]["rules"] = [
        {"ruleId": "source-cash-session-hold", "layer": "state", "semantic": "source_execution.next_cash_close.v1",
         "enabled": True, "triggerParams": {}}]
    friday = datetime.fromisoformat("2024-11-29T18:00:00+00:00")
    monday = datetime.fromisoformat("2024-12-02T21:00:00+00:00")
    tuesday = datetime.fromisoformat("2024-12-03T21:00:00+00:00")
    minute = timedelta(minutes=1)
    prices = [(friday - minute, 100), (friday, 100), (friday + minute, 80)]
    if not missing_exit_minute:
        prices.extend([(monday - minute, 105), (monday, 106)])
    prices.extend([(monday + minute, 107), (tuesday - minute, 110), (tuesday, 111)])
    rows = [dict(timestamp=stamp, symbol="MNQ", timeframe="1m",
                 open=price, high=price + 1, low=price - 1, close=price, volume=100., is_closed=True)
            for stamp, price in prices]
    signals = [dict(symbol="MNQ", timestamp=stamp - minute, action="BUY", intent="OPEN", quantity=1, orderType="MKT")
               for stamp in ([friday] if missing_exit_minute else [friday, monday])]
    execution = {**args["execution"], "flattenAtEnd": False,
        "cashSessionHold": "next_cash_close_next_open.v1",
        "fillModel": {"type": "next_bar_open", "sameOpenReentry": True}}
    runner = HistoricalReplayRunner(run_id="cash-session-hold", workflow=workflow, execution=execution,
        start=friday - minute, end=tuesday + minute, signals=signals)
    asyncio.run(runner.run([rows[:4], rows[4:]] if split else [rows], total_bars=len(rows)))
    trades = runner.state.trades
    assert len(trades) == (1 if missing_exit_minute else 2)
    assert trades[0].entry_time == friday
    assert trades[0].exit_time == (monday + minute if missing_exit_minute else monday)
    assert trades[0].exit_reason == "next_cash_session_close"
    assert trades[0].commission > 0
    if not missing_exit_minute:
        assert trades[1].entry_time == trades[0].exit_time
        assert trades[1].entry_price == trades[0].exit_price == 106
        assert trades[1].exit_time == tuesday
        assert trades[1].commission == trades[0].commission
