"""Real shared graph, causal forward prefixes and full-session parity."""
import copy
import pytest
from datetime import datetime, timedelta
from ati_shared_sdk.common.historical_runtime import prepared
from test_prepared_historical_replay import fixture, run


def prefix(args, count):
    args=copy.deepcopy(args); args['bars']=args['bars'][:count]
    end=datetime.fromisoformat(args['bars'][-1]['timestamp'])+timedelta(minutes=5)
    return prepared.run_forward_prefix(**args,expected_manifest=prepared.prepared_manifest(**args),observed_through=end.isoformat())


def test_prefix_does_not_liquidate_at_each_observation_and_recovers_exactly():
    args=fixture('reverse')
    early=prefix(args,3)
    assert not early['windowComplete']
    assert not early['positionFlat']
    assert early['netPnl'] is None
    assert not any(t['exitReason']=='end_of_backtest' for t in early['trades'])
    later=prefix(args,12)
    assert later==prefix(args,12) # restart from the identical durable journal
    assert later['processedBars']==12
    full=prefix(args,78); historical=run(args)
    for key in ('trades','endingCash','equityCurve','roundCount','accountRiskTransitions','netRealizedPnl'):
        assert full[key]==historical[key]
    assert full['positionFlat'] and full['windowComplete']


def test_forward_gap_and_future_or_revised_warmup_are_not_zero_profit():
    args=fixture(); args['bars'].pop(2)
    with pytest.raises(ValueError,match='incomplete_scored_window'): prefix(args,5)
    args=fixture(); args['warmup_bars'][-1]['timestamp']=args['selected_at']
    with pytest.raises(ValueError,match='warmup_leaks'): prefix(args,5)


def test_frozen_account_limit_and_quantity_are_applied_by_shared_risk():
    args=fixture('reverse'); args['execution']['hardLimits']={'allowShort':False,'maxPositionFraction':0.001}
    args['execution']['researchQuantity']={'mode':'FIXED','fixed':args['execution']['defaultQuantity']}
    assert prepared.capability(args['workflow'],args['execution'])['available']
    output=run(args)
    assert all(t['side']=='LONG' for t in output['trades'])
    args['execution']['researchQuantity']['fixed']=99
    assert not prepared.capability(args['workflow'],args['execution'])['available']
