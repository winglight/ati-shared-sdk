"""Independent real-calendar edge tests; never rebase a weekend to Monday open."""
from datetime import UTC,datetime,timedelta
from types import SimpleNamespace as NS
import pytest
from ati_shared_sdk.common.canonical_json import canonical_hash
from ati_shared_sdk.common.source_scoring import SourceScoreLedger
import test_source_score_calendar as fixtures

STEP=timedelta(minutes=5)
MONDAY=datetime(2019,5,13,21,tzinfo=UTC)
FRIDAY=datetime(2019,5,10,21,tzinfo=UTC)
SATURDAY=datetime(2019,5,11,tzinfo=UTC)
SUNDAY=datetime(2019,5,12,12,tzinfo=UTC)


def setup(monkeypatch,start,end):
    monkeypatch.setattr(fixtures,'END',MONDAY)
    c,h,p,labels=fixtures.fixture(start,end)
    c=c.model_copy(update={'sourceCalendarHash':canonical_hash(p)})
    return SourceScoreLedger(c,calendar=p,history_binding=h),h,p,[t for t in labels if t<end]


def consume(ledger,labels,*,price=100,skip=None):
    p=NS(side='LONG',quantity=1.,entry_price=100.,entry_time=fixtures.START,entry_order={'sourceEntryCommissionPaid':.5})
    for opened in labels:
        if skip and skip(opened):continue
        ledger.before_bar(opened=opened,closed=opened+STEP,cash=9999.5,mark=price,position=p,point_value=2.)
        ledger.after_bar(closed=opened+STEP,cash=9999.5,equity=9999.5+(price-100)*2,trades=[],mark=price)


def test_score_end_sunday_uses_last_real_close_and_roundtrips(monkeypatch):
    s,h,p,labels=setup(monkeypatch,fixtures.START,SUNDAY)
    consume(s,labels,price=105)
    r=s.report()
    assert r['ending']['timestamp']==SUNDAY.isoformat()
    assert r['ending']['markObservedAt']==FRIDAY.isoformat()
    assert r['sourceSessionEvidence']['lastObservedAt']==FRIDAY.isoformat()
    assert r['closedTradeAttributions']==[]
    copied=SourceScoreLedger.restore(s.snapshot(),s.contract,calendar=p,history_binding=h)
    assert copied.report()==r


def test_all_weekend_window_has_zero_events_not_synthetic_returns(monkeypatch):
    s,h,p,labels=setup(monkeypatch,SATURDAY,SUNDAY)
    consume(s,labels,price=105)
    r=s.report()
    assert r['baseline']['markObservedAt']==FRIDAY.isoformat()
    assert r['baseline']['equity']==r['ending']['equity']==10009.5
    assert r['netPnl']==r['windowCommission']==r['scoredBars']==0
    assert r['closedTradeAttributions']==r['dataDayEquity']==r['equityCurve']==[]
    assert r['sourceSessionEvidence']['sessionReturnObservations']==[]
    assert SourceScoreLedger.restore(s.snapshot(),s.contract,calendar=p,history_binding=h).report()==r


@pytest.mark.parametrize('hole',[lambda t:t==fixtures.START+STEP,lambda t:t<datetime(2019,5,7,21,tzinfo=UTC),lambda t:t==FRIDAY-STEP])
def test_weekend_does_not_hide_prefix_holes(monkeypatch,hole):
    s,h,p,labels=setup(monkeypatch,SATURDAY,SUNDAY)
    consume(s,labels,skip=hole)
    with pytest.raises(ValueError,match='prefix_or_score_history_missing|gap_contains_trading'):s.report()


def test_wrong_packet_hash_rejected_before_replay(monkeypatch):
    s,h,p,labels=setup(monkeypatch,SATURDAY,SUNDAY)
    p['datasetKey']='NQ|5m'
    with pytest.raises(ValueError,match='calendar_binding_mismatch'):
        SourceScoreLedger(s.contract,calendar=p,history_binding=h)
