from datetime import datetime, timedelta, timezone
from ati_shared_sdk.common.screener_report_replay import select_candidate_events, payload_hash, ScanEvidenceError
import pytest
OPEN=datetime(2026,10,23,13,30,tzinfo=timezone.utc)
CLOSE=OPEN+timedelta(hours=6,minutes=30)
def event(cycle, symbol, *, status='PENDING_FIELDS', available=None, rank=1, visible=True, eid=None):
    at=OPEN+timedelta(minutes=cycle*5)
    value=dict(eventId=eid or cycle*100+rank,cycleId=f'cycle-{cycle}',cycleAt=at.isoformat(),availableAt=(available or at+timedelta(seconds=5)).isoformat(),instrumentId=symbol,symbol=symbol,rank=rank,summaryVisible=visible,status=status,fields={},contract={'symbol':symbol})
    return {**value,'contentHash':payload_hash(value)}
def select(events):
    return select_candidate_events(events=events,session_open=OPEN,session_close=CLOSE).selections

def test_primary_candidates_count_without_repeated_watching_and_keep_three_daily_slots():
    events=[event(c,s,rank=i) for c in range(6) for i,s in enumerate(['A','B','C','D'],1)]
    selected=select(events)
    assert [x.symbol for x in selected]==['A','B','C']
    assert all(x.appearances==4 and x.selected_at==OPEN+timedelta(minutes=20) for x in selected)
    assert select(events[:16])==selected

def test_status_updates_and_retries_never_inflate_distinct_cycle_appearances():
    one=event(0,'A')
    updates=[one,one,event(0,'A',eid=500,status='WATCHING',available=OPEN+timedelta(minutes=1))]
    assert not select(updates)
    selected=select(updates+[event(1,'A'),event(2,'A')])
    assert len(selected)==1 and selected[0].appearances==3

def test_later_filtering_never_leaks_back_and_current_filtered_does_not_resurrect_prior_list():
    base=[event(c,'A') for c in range(5)]
    later=event(4,'A',eid=999,status='FILTERED',available=OPEN+timedelta(minutes=21))
    assert select(base+[later])[0].selected_at==OPEN+timedelta(minutes=20)
    before=event(3,'A',eid=999,status='FILTERED',available=OPEN+timedelta(minutes=19,seconds=59))
    # Filter the current fourth scan before the checkpoint; no stale prior list.
    assert not select(base[:4]+[before])

def test_hidden_candidates_and_two_appearances_are_not_selected():
    assert not select([event(c,'A',visible=False) for c in range(5)])
    assert not select([event(c,'A') for c in range(2)])

def test_future_completion_waits_for_next_checkpoint_and_payload_integrity_is_checked():
    events=[event(0,'A'),event(1,'A'),event(2,'A',available=OPEN+timedelta(minutes=20,seconds=1))]
    assert select(events)[0].selected_at==OPEN+timedelta(minutes=40)
    with pytest.raises(ScanEvidenceError,match='HASH_MISMATCH'):
        select([{**events[0],'rank':2}])


def test_an_empty_scan_clears_the_current_list_before_selection():
    events=[event(c,'A') for c in range(3)]
    empty=event(3,'empty-scan',visible=False,status='COMPLETE_EMPTY')
    assert not select(events+[empty])
