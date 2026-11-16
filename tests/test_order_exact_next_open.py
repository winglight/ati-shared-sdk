"""Explicit clock contracts reuse the canonical pending-order owner."""
from datetime import datetime
import pytest
from ati_shared_sdk.common.order_lifecycle import (create_pending_entry_order,advance_pending_entry_order,
    create_pending_exit_order,advance_pending_exit_order)

OPEN='2025-09-03T06:00:00+00:00';LATE='2025-09-03T06:05:00+00:00'


def signal(**extra):
    return {'symbol':'MES','action':'BUY','quantity':4.,'metadata':{
        'nextBarOpenContract':'exact_next_open.v1','expectedNextBarOpenEpoch':datetime.fromisoformat(OPEN).timestamp()},**extra}


def bar(stamp=OPEN):return {'timestamp':stamp,'open':100.,'high':101.,'low':99.,'close':100.5}


def test_exact_entry_never_fills_early_or_after_missing_target_bar_and_roundtrips_checkpoint():
    from ati_shared_sdk.common.order_lifecycle import PendingEntryOrder
    pending,_=create_pending_entry_order(signal(),order_spec={'defaults':{'orderType':'MKT'}},bar_index=0,timestamp='2025-09-03T05:55:00+00:00')
    pending=PendingEntryOrder.model_validate_json(pending.model_dump_json())
    pending,event=advance_pending_entry_order(pending,bar('2025-09-03T05:55:00+00:00'),bar_index=0)
    assert event is None and pending.state=='PENDING_ORDER'
    pending,event=advance_pending_entry_order(pending,bar(LATE),bar_index=1)
    assert pending.state=='EXPIRED' and event.reason=='exact_next_bar_open_unavailable'
    ontime,_=create_pending_entry_order(signal(),order_spec={'defaults':{'orderType':'MKT'}},bar_index=0,timestamp='2025-09-03T05:55:00+00:00')
    _,fill=advance_pending_entry_order(ontime,bar(),bar_index=1)
    assert fill.state=='FILLED' and fill.price==100.


def test_exact_exit_fails_closed_instead_of_backdating_or_abandoning_position():
    pending,_=create_pending_exit_order({'symbol':'MES','side':'LONG','quantity':4.},signal(action='SELL'),
        order_spec={'defaults':{'orderType':'MKT'}},bar_index=1,timestamp=OPEN,quantity=4.)
    with pytest.raises(ValueError,match='exact_next_bar_open_exit_unavailable'):
        advance_pending_exit_order(pending,bar(LATE),bar_index=2)
    assert pending.state=='PENDING_ORDER' and pending.remaining_quantity==4.
    ontime,_=create_pending_exit_order({'symbol':'MES','side':'LONG','quantity':4.},signal(action='SELL'),
        order_spec={'defaults':{'orderType':'MKT'}},bar_index=1,timestamp=OPEN,quantity=4.)
    _,event=advance_pending_exit_order(ontime,bar(),bar_index=2)
    assert event.state=='FILLED' and event.price==100.


@pytest.mark.parametrize('value',[True,float('nan'),None,'2025-09-03',-1.])
def test_explicit_bad_clock_is_rejected_before_pending_identity_is_accepted(value):
    bad=signal();bad['metadata']['expectedNextBarOpenEpoch']=value
    with pytest.raises(ValueError,match='exact_next_bar_open_clock_invalid'):
        create_pending_entry_order(bad,order_spec={'orderType':'MKT'},bar_index=0,timestamp='2025-09-03T05:55:00+00:00')


def test_legacy_market_orders_keep_first_available_bar_behavior():
    legacy=signal();legacy.pop('metadata')
    p,_=create_pending_entry_order(legacy,order_spec={'orderType':'MKT'},bar_index=0,timestamp='2025-09-03T05:55:00+00:00')
    _,event=advance_pending_entry_order(p,bar(LATE),bar_index=1)
    assert event.state=='FILLED'


@pytest.mark.parametrize('state', ['PENDING_ORDER', 'PARTIALLY_FILLED'])
def test_terminal_boundary_cannot_replace_missing_exact_exit_open(state):
    from ati_shared_sdk.common.order_lifecycle import assert_terminal_exit_open_available
    from ati_shared_sdk.common.next_open_diagnostics import NextOpenExecutionError
    pending, _ = create_pending_exit_order({'symbol':'MES','side':'LONG','quantity':4.},
        signal(action='SELL'), order_spec={}, bar_index=1, timestamp=OPEN, quantity=4.)
    pending.state = state
    before = pending.model_dump(mode='json')
    with pytest.raises(NextOpenExecutionError, match='exact_next_bar_open_exit_unavailable') as caught:
        assert_terminal_exit_open_available(pending)
    assert pending.model_dump(mode='json') == before
    details = caught.value.next_open_diagnostic['details']
    assert details['expectedOpenEpoch'] == datetime.fromisoformat(OPEN).timestamp()
    assert 'observedOpenEpoch' not in details  # Never invent the missing quote.


@pytest.mark.parametrize('mode', [None, 'next_observed_open.v1'])
def test_ordinary_terminal_policy_remains_available_without_exact_exit_contract(mode):
    from ati_shared_sdk.common.order_lifecycle import assert_terminal_exit_open_available
    row = signal(action='SELL')
    if mode is None: row.pop('metadata')
    else: row['metadata']['nextBarOpenContract'] = mode
    pending, _ = create_pending_exit_order({'symbol':'MES','side':'LONG','quantity':4.},
        row, order_spec={}, bar_index=1, timestamp=OPEN, quantity=4.)
    assert_terminal_exit_open_available(pending)
