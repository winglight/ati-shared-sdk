from datetime import datetime
import pytest
from ati_shared_sdk.common.next_open_schedule import StrategyNextOpenSchedule
from ati_shared_sdk.common.next_open_diagnostics import NextOpenExecutionError, next_open_details
from ati_shared_sdk.common.order_lifecycle import create_pending_exit_order, advance_pending_exit_order


def epoch(stamp):
    return datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()


def schedule():
    return StrategyNextOpenSchedule.model_validate(dict(schemaVersion='strategy-next-open-schedule.v1',
        scheduleId='fixture-schedule', startTime='2025-01-01T00:00:00Z', endTime='2025-01-03T00:00:00Z',
        symbols=['MNQ'], closures=[dict(symbol='MNQ', startTime='2025-01-01T22:00:00Z',
        endTime='2025-01-01T23:00:00Z', evidenceRef='fixture:regular-closure')]))


def signal(expected):
    return dict(symbol='MNQ', action='SELL', metadata=dict(nextBarOpenContract='exact_next_open.v1',
        expectedNextBarOpenEpoch=epoch(expected)), account='DO_NOT_EXPOSE', secret='DO_NOT_EXPOSE')


def test_missing_exit_preserves_strict_failure_and_exact_facts():
    pending, _ = create_pending_exit_order(dict(symbol='MNQ', side='LONG', quantity=1),
        signal('2025-01-01T22:00:00Z'), order_spec={}, bar_index=1,
        timestamp='2025-01-01T21:45:00Z', next_open_schedule=schedule())
    with pytest.raises(ValueError, match='^exact_next_bar_open_exit_unavailable$') as caught:
        advance_pending_exit_order(pending, dict(timestamp='2025-01-01T23:15:00Z', open=20000), bar_index=2)
    assert pending.filled_quantity == 0 and pending.state == 'PENDING_ORDER'
    d = caught.value.next_open_diagnostic['details']
    assert d['expectedOpenEpoch'] == epoch('2025-01-01T23:00:00Z')
    assert d['observedOpenEpoch'] == epoch('2025-01-01T23:15:00Z')
    assert d['originalExpectedEpoch'] == epoch('2025-01-01T22:00:00Z')
    assert d['scheduleHash'] == schedule().digest
    assert d['orderId'] == pending.order_id
    assert d['signalCreatedAt'] == '2025-01-01T21:45:00Z'
    assert 'DO_NOT_EXPOSE' not in str(d)


def test_closure_failure_records_only_observed_facts_no_invented_fill():
    with pytest.raises(NextOpenExecutionError, match='^next-open clock is inside scheduled closure$') as caught:
        schedule().bind(signal('2025-01-01T22:30:00Z'), created_at='2025-01-01T22:15:00Z', symbol='MNQ')
    d = caught.value.next_open_diagnostic['details']
    assert d['closureStart'] == '2025-01-01T22:00:00Z'
    assert d['closureEnd'] == '2025-01-01T23:00:00Z'
    assert d['expectedOpenEpoch'] == epoch('2025-01-01T22:30:00Z')
    assert 'observedOpenEpoch' not in d and 'resolvedExpectedEpoch' not in d and 'orderId' not in d
    assert 'DO_NOT_EXPOSE' not in str(d)


def test_exact_boundary_fill_unchanged():
    pending, _ = create_pending_exit_order(dict(symbol='MNQ', side='LONG', quantity=1),
        signal('2025-01-01T22:00:00Z'), order_spec={}, bar_index=1,
        timestamp='2025-01-01T21:45:00Z', next_open_schedule=schedule())
    _, early = advance_pending_exit_order(pending, dict(timestamp='2025-01-01T22:30:00Z', open=20000), bar_index=2)
    assert early is None
    _, fill = advance_pending_exit_order(pending, dict(timestamp='2025-01-01T23:00:00Z', open=20001), bar_index=3)
    assert fill.price == 20001 and pending.filled_quantity == 1


@pytest.mark.parametrize('value', [None, [], 'secret', {'expectedOpenEpoch':float('nan'), 'observedOpenEpoch':True,
    'barTime':'not-a-time', 'orderId':'external-account-123', 'evidenceRef':'https://x?token=secret',
    'scheduleHash':'bad', 'account':'secret', 'balance':999}])
def test_invalid_or_unlisted_fields_drop(value):
    assert next_open_details(value) == {}
