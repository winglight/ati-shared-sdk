from datetime import datetime, timezone

import pytest

from ati_shared_sdk.common.prop_evaluation import historical_position_equity_observation


@pytest.mark.parametrize('side,stop,open_,low,high,expected', [
    ('LONG', 29960, 30000, 29800, 30010, 8920),
    ('SHORT', 30040, 30000, 29990, 30200, 8920),
    ('LONG', 29960, 29800, 29700, 29810, 8600),
    ('SHORT', 30040, 30200, 30190, 30300, 8600),
])
def test_existing_mnq_stop_bounds_exposure_but_never_hides_open_gap(side, stop, open_, low, high, expected):
    _, adverse = historical_position_equity_observation(cash=9000, entry_price=30000,
        side=side, quantity=1, point_value=2, protective_stop=stop, symbol='MNQ',
        bar={'open': open_, 'low': low, 'high': high, 'close': open_})
    assert adverse == expected


def test_unprotected_position_still_observes_entire_adverse_range():
    _, adverse = historical_position_equity_observation(cash=9000, entry_price=30000,
        side='LONG', quantity=1, point_value=2,
        bar={'open': 30000, 'low': 29800, 'high': 30010, 'close': 30000})
    assert adverse == 8600


@pytest.mark.parametrize('side,stop,open_,low,high', [
    ('LONG', 29900, 30000, 29950, 30010),
    ('SHORT', 30100, 30000, 29990, 30050),
])
def test_account_limit_before_wider_stop_is_still_observable(side, stop, open_, low, high):
    _, adverse = historical_position_equity_observation(cash=9000, entry_price=30000,
        side=side, quantity=1, point_value=2, protective_stop=stop, symbol='MNQ',
        bar={'open': open_, 'low': low, 'high': high, 'close': open_})
    assert adverse == 8900


def test_real_shared_replay_executes_nearer_stop_before_daily_limit(monkeypatch):
    from test_prepared_historical_replay import fixture, run
    from ati_shared_sdk.common.historical_runtime import prepared

    args = fixture()
    args['execution'].update(initialCash=9000, defaultQuantity=1, commissionPerContract=0,
        hardLimits={'maxDailyLossFraction': .02},
        slippageModel={'type': 'fixed_ticks', 'ticks': 0, 'tickSize': .01})
    args['workflow']['runtimeSpecs']['eeSpec']['rules'] = [{
        'ruleId': 'stop', 'layer': 'risk', 'semantic': 'hard_stop.fixed_points',
        'enabled': True, 'triggerParams': {'mode': 'fixed_points', 'value': 80}}]
    for row in args['warmup_bars'] + args['bars']:
        row.update(open=1000, high=1010, low=990, close=1000)
    args['bars'][2].update(low=700)
    first = datetime.fromisoformat(args['bars'][0]['timestamp'])
    def signals(self, workflow, bars, request, market, **kwargs):
        return [{'action': 'BUY', 'intent': 'OPEN', 'symbol': 'QQQ', 'quantity': 1,
                 'timestamp': bar['timestamp']} if bar['timestamp'] == first else None for bar in bars]
    monkeypatch.setattr(prepared._PreparedOwner, '_try_compute_fast_signals', signals)
    result = run(args)
    assert len(result['trades']) == 1
    assert result['trades'][0]['exitReason'] == 'stop_loss'
    assert result['trades'][0]['pnl'] == -80
    assert not result['accountRiskTransitions']
