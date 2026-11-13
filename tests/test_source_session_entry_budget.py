"""Source session ledger only; no historical runner/production claim."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime

import pytest

from ati_shared_sdk.common.filled_entry_budget import FilledEntryBudget
from ati_shared_sdk.common.market_data.cme_calendar import cme_equity_matching_sessions
from ati_shared_sdk.common.source_session_entry_budget import (
    SourceSessionEntryBudget, StrategySessionEntryLimit,
)


def clock(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def policy(start='2023-03-09T00:00:00Z', end='2023-03-15T00:00:00Z', maximum=3):
    schedule = cme_equity_matching_sessions('future.MNQ', clock(start), clock(end))
    return StrategySessionEntryLimit(
        schemaVersion='strategy-session-entry-limit.v1', maxFilledEntriesPerSession=maximum,
        timezone='America/Chicago', instrumentId='future.MNQ', calendarProfile='CME_EQUITY_GLOBEX_ETH',
        calendarVersion=schedule['calendarVersion'], calendarEvidenceHash=schedule['evidenceHash'],
        sessions=schedule['sessions'])


def test_chicago_midnight_does_not_reset_session_but_next_session_does():
    p=policy(); b=SourceSessionEntryBudget(p)
    # All three are one Chicago 17:00-to-16:00 grouping, across both UTC and
    # Chicago midnight. The next 17:00 grouping is a different source session.
    for order,stamp in [('a','2023-03-09T23:01:00Z'),('b','2023-03-10T01:00:00Z'),('c','2023-03-10T15:00:00Z')]:
        assert b.reserve(order,stamp)
        assert b.record_fill(order,stamp,1)
    assert b.counts()=={'2023-03-10':3}
    assert not b.has_capacity('2023-03-10T18:00:00Z')
    assert b.has_capacity('2023-03-12T22:01:00Z')


@pytest.mark.parametrize('start,end,before,after',[
    ('2023-03-09T00:00:00Z','2023-03-15T00:00:00Z','2023-03-09T23:00:00Z','2023-03-12T22:00:00Z'),
    ('2023-11-02T00:00:00Z','2023-11-08T00:00:00Z','2023-11-02T22:00:00Z','2023-11-05T23:00:00Z'),
])
def test_dst_uses_official_aware_boundaries(start,end,before,after):
    b=SourceSessionEntryBudget(policy(start,end,1))
    assert b.record_fill('before',before,1)
    assert b.has_capacity(after)
    assert b.record_fill('after',after,1)
    assert len(b.counts())==2


def test_historical_matching_pause_is_not_new_session_or_tradable_minute():
    p=policy('2019-06-03T00:00:00Z','2019-06-05T00:00:00Z',2); b=SourceSessionEntryBudget(p)
    assert b.record_fill('pre','2019-06-03T20:10:00Z',1)
    assert not b.has_capacity('2019-06-03T20:20:00Z')
    assert not b.reserve('during-pause','2019-06-03T20:20:00Z')
    with pytest.raises(ValueError,match='outside_matching_interval'):
        b.record_fill('during-pause','2019-06-03T20:20:00Z',1)
    assert b.record_fill('post','2019-06-03T20:35:00Z',1)
    assert b.counts()=={'2019-06-03':2}
    assert not b.has_capacity('2019-06-03T20:40:00Z')


def test_first_actual_fill_not_reservation_clock_owns_count_and_partial_is_once():
    b=SourceSessionEntryBudget(policy())
    assert b.reserve('pending','2023-03-10T21:50:00Z')
    assert b.counts()=={}
    assert b.record_fill('pending','2023-03-12T22:01:00Z',0.25)
    assert not b.record_fill('pending','2023-03-12T22:02:00Z',0.75)
    assert b.counts()=={'2023-03-13':1} and b.reserved_count()==0
    assert not b.release('pending')  # cancellation cannot erase confirmed fill


def test_cancel_zero_and_exit_do_not_count():
    b=SourceSessionEntryBudget(policy(maximum=1));t='2023-03-10T15:00:00Z'
    assert b.reserve('a',t) and not b.has_capacity(t)
    assert b.has_capacity(t,exclude_order_id='a')
    assert not b.record_fill('a',t,0)
    assert not b.record_fill('exit',t,1,entry=False)
    assert b.counts()=={}
    assert b.release('a') and not b.release('a') and b.has_capacity(t)


def test_pending_capacity_is_not_reset_without_order_resolution():
    b=SourceSessionEntryBudget(policy(maximum=1))
    assert b.reserve('old','2023-03-10T21:50:00Z')
    assert not b.has_capacity('2023-03-12T22:01:00Z')
    b.release('old')
    assert b.has_capacity('2023-03-12T22:01:00Z')


def test_source_session_and_daily_risk_remain_separate():
    source=SourceSessionEntryBudget(policy(maximum=2));daily=FilledEntryBudget(timezone_name='UTC')
    for name,t in [('a','2023-03-09T23:30:00Z'),('b','2023-03-10T01:00:00Z')]:
        source.record_fill(name,t,1);daily.record_fill(name,t,quantity=1)
    assert source.counts()=={'2023-03-10':2}
    assert daily.counts()=={'2023-03-09':1,'2023-03-10':1}
    assert not source.has_capacity('2023-03-10T02:00:00Z')
    assert daily.has_capacity('2023-03-10T02:00:00Z',limit=2)


def test_atomic_concurrent_reservation_and_partial_fills():
    b=SourceSessionEntryBudget(policy(maximum=3));t='2023-03-10T15:00:00Z'
    with ThreadPoolExecutor(max_workers=12) as pool:
        admitted=list(pool.map(lambda n:b.reserve(str(n),t),range(50)))
    assert sum(admitted)==3 and b.reserved_count()==3
    names=[str(i) for i,yes in enumerate(admitted) if yes]
    with ThreadPoolExecutor(max_workers=12) as pool:
        first=list(pool.map(lambda n:b.record_fill(n,t,0.1),names*10))
    assert sum(first)==3 and b.counts()=={'2023-03-10':3} and b.reserved_count()==0


def test_checkpoint_roundtrip_binds_contract_and_calendar_without_aliasing():
    p=policy();b=SourceSessionEntryBudget(p);t='2023-03-10T15:00:00Z'
    b.record_fill('a',t,1);b.reserve('b',t)
    snapshot=b.snapshot(); restored=SourceSessionEntryBudget.restore(snapshot,p)
    assert restored.snapshot()==snapshot and deepcopy(b).snapshot()==snapshot
    snapshot['firstFilledOrders']['forged']='2023-03-10'
    assert 'forged' not in restored.snapshot()['firstFilledOrders']
    with pytest.raises(ValueError,match='binding_changed'):
        SourceSessionEntryBudget.restore(b.snapshot(),p.model_copy(update={'maxFilledEntriesPerSession':4}))


@pytest.mark.parametrize('mutation', ['version','policy','unknown_session','overlap','bad_id','unknown_field','nondict','overreserved'])
def test_checkpoint_rejects_invalid_state(mutation):
    p=policy();b=SourceSessionEntryBudget(p);s=b.snapshot()
    if mutation=='version':s['schemaVersion']='other'
    elif mutation=='policy':s['policyHash']='0'*64
    elif mutation=='unknown_session':s['firstFilledOrders']={'a':'2099-01-01'}
    elif mutation=='overlap':s['firstFilledOrders']={'a':'2023-03-10'};s['pendingReservations']={'a':'2023-03-10'}
    elif mutation=='bad_id':s['firstFilledOrders']={'':'2023-03-10'}
    elif mutation=='unknown_field':s['new']='x'
    elif mutation=='overreserved':s['pendingReservations']={str(i):'2023-03-10' for i in range(4)}
    else:s['firstFilledOrders']=[]
    with pytest.raises(ValueError):SourceSessionEntryBudget.restore(s,p)


@pytest.mark.parametrize('stamp',[None,'bad','2023-03-10T15:00:00','2023-03-20T15:00:00Z'])
def test_missing_naive_and_out_of_scope_clocks_fail_closed(stamp):
    b=SourceSessionEntryBudget(policy())
    for operation in (lambda:b.has_capacity(stamp),lambda:b.reserve('a',stamp),lambda:b.record_fill('a',stamp,1)):
        with pytest.raises(ValueError):operation()
    assert b.counts()=={} and b.reserved_count()==0


@pytest.mark.parametrize('stamp',['2023-03-11T12:00:00Z','2023-03-10T22:00:00Z','2023-03-10T22:30:00Z'])
def test_verified_weekend_close_and_maintenance_deny_entry_not_fail_research(stamp):
    b=SourceSessionEntryBudget(policy())
    assert not b.has_capacity(stamp) and not b.reserve('a',stamp)
    with pytest.raises(ValueError,match='outside_matching_interval'):b.record_fill('a',stamp,1)
    assert b.counts()=={} and b.reserved_count()==0


@pytest.mark.parametrize('quantity',[True,-1,float('nan'),float('inf'),'1'])
def test_bad_fill_quantity_fails_without_consuming_capacity(quantity):
    b=SourceSessionEntryBudget(policy());t='2023-03-10T15:00:00Z';b.reserve('a',t)
    with pytest.raises(ValueError):b.record_fill('a',t,quantity)
    assert b.counts()=={} and b.reserved_count()==1


def test_calendar_identity_coverage_and_synthetic_boundaries_rejected():
    p=policy(); raw=p.model_dump(mode='json')
    with pytest.raises(ValueError,match='identity_changed'):
        SourceSessionEntryBudget(p.model_copy(update={'calendarEvidenceHash':'0'*64}))
    raw['sessions'][1]['matchingIntervals'][0]['endTime']='2023-03-10T21:59:00Z'
    raw['sessions'][1]['sessionClose']='2023-03-10T21:59:00Z';raw['sessions'][1]['endTime']='2023-03-10T21:59:00Z'
    with pytest.raises(ValueError):SourceSessionEntryBudget(raw)
    with pytest.raises(ValueError,match='coverage_changed'):
        SourceSessionEntryBudget(p.model_copy(update={'sessions':[p.sessions[0],*p.sessions[2:]]}))
    with pytest.raises(ValueError,match='single_instrument'):
        p.require_window(['MNQ','NQ'],'2023-03-09T00:00:00Z','2023-03-15T00:00:00Z')
    with pytest.raises(ValueError):
        p.require_window(['MNQ'],'2023-03-09T00:00:00Z','2025-12-31T00:00:00Z')


def test_policy_requires_explicit_session_semantics_and_strict_positive_quota():
    p=policy()
    for changes in ({'maxFilledEntriesPerSession':True},{'maxFilledEntriesPerSession':0},
                    {'timezone':'UTC'},{'calendarProfile':'CME_US_CASH_RTH'}):
        with pytest.raises(ValueError):StrategySessionEntryLimit.model_validate({**p.model_dump(),**changes})


def test_real_fill_is_never_discarded_to_hide_preexisting_admission_violation():
    b=SourceSessionEntryBudget(policy(maximum=1));t='2023-03-10T15:00:00Z'
    assert b.record_fill('a',t,1) and not b.has_capacity(t)
    assert b.record_fill('b',t,1) and b.counts()=={'2023-03-10':2}
    assert not b.has_capacity(t)


def test_exact_next_open_clock_is_required_and_never_inferred_from_signal():
    p=policy();created=clock('2023-03-10T15:00:00Z');expected=clock('2023-03-10T15:05:00Z')
    signal={'metadata':{'nextBarOpenContract':'exact_next_open.v1',
                        'expectedNextBarOpenEpoch':expected.timestamp()}}
    assert p.next_open_time(signal,created)==expected
    for bad in ({},{'metadata':{'nextBarOpenContract':'next'}},
                {'metadata':{'nextBarOpenContract':'exact_next_open.v1','expectedNextBarOpenEpoch':True}},
                {'metadata':{'nextBarOpenContract':'exact_next_open.v1','expectedNextBarOpenEpoch':created.timestamp()-1}}):
        with pytest.raises(ValueError):p.next_open_time(bad,created)
    with pytest.raises(ValueError):p.next_open_time(signal,created.replace(tzinfo=None))


def test_caller_lists_and_snapshot_cannot_mutate_active_calendar_or_facts():
    p=policy();b=SourceSessionEntryBudget(p);t='2023-03-10T15:00:00Z'
    p.sessions.clear()
    assert b.has_capacity(t)
    b.record_fill('a',t,1)
    snapshot=b.snapshot();snapshot['firstFilledOrders'].clear()
    assert b.counts()=={'2023-03-10':1}
    with pytest.raises(ValueError):b.record_fill('b',t,1,entry=1)
