from datetime import UTC,datetime,timedelta
from types import SimpleNamespace as NS
from copy import deepcopy
import pytest
from ati_shared_sdk.common.source_scoring import SourceScoringContract,SourceScoreLedger

O=datetime(2020,1,6,15,30,tzinfo=UTC)
D=timedelta(minutes=5)

def contract():
    return SourceScoringContract(historyBindingHash='a'*64,frozenAuthorizationHash='b'*64,
        authorizedReadStart=O,authorizedReadEndExclusive=O+4*D,historyOrigin=O,
        scoreStart=O+2*D,scoreEndExclusive=O+4*D)

def position(side='LONG'):
    return NS(entry_time=O,entry_price=100.,quantity=1.,side=side,entry_order={'sourceEntryCommissionPaid':.5})

def bar(ledger,index,*,cash,mark,equity,p=None,trades=()):
    ledger.before_bar(opened=O+index*D,closed=O+(index+1)*D,cash=cash,mark=mark,position=p,point_value=2.)
    ledger.after_bar(closed=O+(index+1)*D,cash=cash,equity=equity,trades=trades)

@pytest.mark.parametrize('side,mark', [('LONG',110.),('SHORT',90.)])
def test_exact_carried_position_fee_and_gap_accounting(side,mark):
    s=SourceScoreLedger(contract());p=position(side)
    bar(s,0,cash=9999.5,mark=100.,equity=9999.5,p=p)
    bar(s,1,cash=9999.5,mark=100.,equity=10009.5,p=p)
    s.before_bar(opened=O+2*D,closed=O+3*D,cash=9999.5,mark=mark,position=p,point_value=2.)
    t=NS(entry_time=O,exit_time=O+3*D,side=side,pnl=29.,commission=1.)
    s.after_bar(closed=O+3*D,cash=10029.,equity=10029.,trades=[t])
    bar(s,3,cash=10029.,mark=115.,equity=10029.)
    r=s.report()
    assert r['baseline']['equity']==10019.5
    assert r['netPnl']==9.5 # window: 10 price PnL less exit fee, not full 29
    assert r['closedTradeAttributions'][0]['windowPnl']==9.5
    assert r['closedTradeAttributions'][0]['lifecyclePnl']==29.
    assert r['scoredBars']==2
    assert t.pnl==29.


def test_open_position_end_is_mtm_not_fabricated_realization():
    s=SourceScoreLedger(contract());p=position()
    bar(s,0,cash=9999.5,mark=100,equity=9999.5,p=p)
    bar(s,1,cash=9999.5,mark=100,equity=10009.5,p=p)
    bar(s,2,cash=9999.5,mark=110,equity=10023.5,p=p)
    bar(s,3,cash=9999.5,mark=112,equity=10029.5,p=p)
    r=s.report()
    assert r['netPnl']==10
    assert r['closedTradeAttributions']==[]
    assert r['openCarry']['entryTime']==O.isoformat()

@pytest.mark.parametrize('changes',[
    {'authorizedReadStart':O+3*D}, {'scoreEndExclusive':O+5*D},
    {'scoreStart':O-D},{'scope':'FINAL'}, {'scoreStart':O.replace(tzinfo=None)},
])
def test_reject_unauthorized_or_ambiguous_windows(changes):
    with pytest.raises(ValueError):SourceScoringContract.model_validate(contract().model_dump()|changes)


def test_missing_boundary_not_silently_rebased():
    s=SourceScoreLedger(contract())
    with pytest.raises(ValueError,match='start_bar_missing'):
        bar(s,3,cash=10000,mark=100,equity=10000)
    with pytest.raises(ValueError,match='incomplete'):
        s.report()


def test_duplicate_chunk_bar_rejected():
    s=SourceScoreLedger(contract());bar(s,0,cash=10000,mark=100,equity=10000)
    with pytest.raises(ValueError,match='repeated_or_overlapping'):
        bar(s,0,cash=10000,mark=100,equity=10000)


def test_checkpoint_round_trip_preserves_open_carry_and_boundary_baseline():
    s=SourceScoreLedger(contract());p=position()
    bar(s,0,cash=9999.5,mark=100,equity=9999.5,p=p)
    bar(s,1,cash=9999.5,mark=100,equity=10009.5,p=p)
    bar(s,2,cash=9999.5,mark=110,equity=10023.5,p=p)
    restored=SourceScoreLedger.restore(s.snapshot(),contract())
    for ledger in (s,restored):bar(ledger,3,cash=9999.5,mark=112,equity=10029.5,p=p)
    assert restored.report()==s.report()


@pytest.mark.parametrize('key,value', [('contractHash','f'*64),('scoredBars',True),('peak',float('nan')),('lastClose',O.isoformat())])
def test_checkpoint_corruption_fails(key,value):
    s=SourceScoreLedger(contract());bar(s,0,cash=10000,mark=100,equity=10000)
    payload=s.snapshot();payload[key]=value
    with pytest.raises(ValueError):SourceScoreLedger.restore(payload,contract())


def test_mismatched_close_or_midbar_checkpoint_fails():
    s=SourceScoreLedger(contract())
    s.before_bar(opened=O,closed=O+D,cash=10000,mark=100,position=None,point_value=2)
    with pytest.raises(ValueError,match='inside_bar'):s.snapshot()
    with pytest.raises(ValueError,match='missing_open'):s.after_bar(closed=O+2*D,cash=10000,equity=10000,trades=[])


@pytest.mark.parametrize('field,value',[('scope','FINAL'),('frozenAuthorizationHash','bad'),('accountingBasis','other')])
def test_model_copy_cannot_bypass_typed_contract(field,value):
    with pytest.raises(ValueError):SourceScoreLedger(contract().model_copy(update={field:value}))


def test_prefix_close_at_score_open_keeps_paid_fee_across_checkpoint():
    s=SourceScoreLedger(contract());p=position();p.entry_time=O+2*D
    bar(s,0,cash=10000,mark=100,equity=10000)
    bar(s,1,cash=9999.5,mark=100,equity=9999.5,p=p)
    bar(s,2,cash=9999.5,mark=100,equity=10001.5,p=p)
    resumed=SourceScoreLedger.restore(s.snapshot(),contract())
    assert resumed.carry['preWindowPnl']==-.5


def test_certified_weekend_baseline_retains_friday_mark_and_monday_gap(monkeypatch):
    import test_source_score_calendar as fixture_module
    from ati_shared_sdk.common.canonical_json import canonical_hash
    monkeypatch.setattr(fixture_module,'END',datetime(2019,5,13,21,tzinfo=UTC))
    start=datetime(2019,5,11,0,tzinfo=UTC);end=datetime(2019,5,13,21,tzinfo=UTC)
    c,h,packet,labels=fixture_module.fixture(start,end)
    c=c.model_copy(update={'sourceCalendarHash':canonical_hash(packet)})
    ledger=SourceScoreLedger(c,calendar=packet,history_binding=h)
    p=position();p.entry_time=fixture_module.START
    for opened in labels:
        price=100 if opened<start else 110
        ledger.before_bar(opened=opened,closed=opened+D,cash=9999.5,mark=price,position=p,point_value=2.)
        ledger.after_bar(closed=opened+D,cash=9999.5,equity=9999.5+(price-100)*2,mark=price,trades=[])
    result=ledger.report()
    assert result['baseline']['equity']==9999.5
    assert result['baseline']['markObservedAt']=='2019-05-10T21:00:00+00:00'
    assert result['netPnl']==20 # Monday gap belongs to the window
    assert result['sourceSessionEvidence']['status']=='COMPLETE'
    clone=SourceScoreLedger.restore(ledger.snapshot(),c,calendar=packet,history_binding=h)
    assert clone.report()==result


def test_history_origin_is_not_an_extra_score_window_admission_boundary():
    original=contract().model_dump()
    actual=SourceScoringContract.model_validate(original|{'authorizedReadStart':O+D})
    assert actual.historyOrigin==O and actual.authorizedReadStart==O+D
    assert actual.scoreStart==original['scoreStart'] and actual.scoreEndExclusive==original['scoreEndExclusive']
