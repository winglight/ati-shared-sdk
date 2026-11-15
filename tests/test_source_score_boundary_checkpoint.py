from copy import deepcopy
from datetime import timedelta
import pytest
from test_source_score_observed import owner, T
from ati_shared_sdk.common.source_score_calendar import SourceScoreCalendar


def restore(c, state):
    return SourceScoreCalendar.restore(state,c.contract,c.packet,expected_calendar_hash=c.hash,history_binding=c.history)

@pytest.mark.parametrize('gap',[False,True])
def test_historical_baseline_not_current_frontier(gap):
    start=T+timedelta(minutes=10)
    c=owner(start=start)
    c.observe(opened=T,closed=T+timedelta(minutes=5),equity=10000)
    first=start+timedelta(days=3) if gap else start
    oldclose=c.last_close
    if gap:c.assert_closed_gap(oldclose,first)
    c.observe(opened=first,closed=first+timedelta(minutes=5),equity=10001)
    c.observe(opened=first+timedelta(minutes=5),closed=first+timedelta(minutes=10),equity=10002)
    observed=oldclose if gap else start
    resumed=restore(c,c.snapshot())
    resumed.validate_score_baseline(observed)
    with pytest.raises(ValueError,match='frontier'):
        resumed.assert_closed_gap(observed,start)
    with pytest.raises(ValueError,match='boundary_mismatch'):
        resumed.validate_score_baseline(observed-timedelta(minutes=1))

@pytest.mark.parametrize('fault',['missing','future','reversed','unknown','outside'])
def test_boundary_checkpoint_tampering_rejected(fault):
    c=owner(start=T+timedelta(minutes=10))
    c.observe(opened=T,closed=T+timedelta(minutes=5),equity=10000)
    c.observe(opened=T+timedelta(minutes=10),closed=T+timedelta(minutes=15),equity=10001)
    state=deepcopy(c.snapshot())
    if fault=='missing':state['scoreBoundary']=None
    if fault=='future':state['scoreBoundary']['firstScoredOpen']=(T+timedelta(days=1)).isoformat()
    if fault=='reversed':state['scoreBoundary']['previousClose']=(T+timedelta(minutes=12)).isoformat()
    if fault=='unknown':state['scoreBoundary']['extra']=True
    if fault=='outside':state['scoreBoundary']['firstScoredOpen']=(T-timedelta(days=1)).isoformat()
    with pytest.raises(ValueError,match='checkpoint_boundary'):restore(c,state)
