from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.session_risk import normalize_no_overnight_params, no_overnight_rule_params, SessionPolicyError
from ati_shared_sdk.common.risk_runtime import no_overnight_positions_state
from ati_shared_sdk.common.historical_runtime import session_policy


PARAMS = {'noEntryBeforeCloseMinutes': 30, 'forceCloseBeforeCloseMinutes': 15,
          'fixedSession': {'timezone': 'America/New_York', 'open': '09:30', 'close': '16:00', 'weekdays': [0,1,2,3,4]}}


def state(stamp, entry=None):
    return no_overnight_positions_state(stamp, PARAMS, session_windows=None,
        position_entry=entry, symbol='MNQ')


@pytest.mark.parametrize('day,cutoff', [('2026-10-29','19:45'), ('2026-11-02','20:45')])
def test_fixed_clock_uses_local_time_across_dst_without_calendar(day, cutoff):
    result = state(f'{day}T{cutoff}:00Z', f'{day}T15:00:00Z')
    assert result['evaluated'] and result['forceCloseDue'] and result['entryBlocked']
    assert result['metrics']['calendarSource'] == 'user_fixed_session_clock'
    before = state(f'{day}T{cutoff}:00Z')
    assert before['evaluated']


def test_cutoff_boundaries_and_original_entry_day_survive_restart():
    assert not state('2026-10-29T19:29:59Z')['entryBlocked']
    assert state('2026-10-29T19:30:00Z')['entryBlocked']
    assert not state('2026-10-29T19:44:59Z', '2026-10-29T14:00:00Z')['forceCloseDue']
    assert state('2026-10-30T14:00:00Z', '2026-10-29T14:00:00Z')['forceCloseDue']
    assert state('2026-10-31T14:00:00Z')['entryBlocked']


def test_fixed_mode_does_not_require_early_close_evidence():
    # The explicitly selected clock stays 16:00 NY, including early-close dates.
    result = state('2026-11-27T19:00:00Z')
    assert result['evaluated'] and not result['entryBlocked']
    assert result['metrics']['sessionClose'] == '2026-11-27T21:00:00+00:00'


def test_historical_entry_and_liquidation_share_fixed_clock_without_windows():
    execution = SimpleNamespace(hardLimits={})
    session_policy.configure(execution, {'rules': {'position': [
        {'type': 'no_overnight_positions', 'params': PARAMS}]}}, default_symbol='MNQ')
    assert session_policy.entry_time(execution, '2026-10-29T19:25:00Z', '5m') is not None
    assert session_policy.entry_time(execution, '2026-10-29T19:30:00Z', '5m') is None
    fill = session_policy.liquidation(execution,
        {'timestamp': '2026-10-29T19:40:00Z', 'open': 25000, 'high': 25005, 'low': 24995, 'close': 25001},
        '5m', '2026-10-29T14:00:00Z')
    assert fill['timestamp'] == datetime(2026,10,29,19,45,tzinfo=timezone.utc)
    assert fill['price'] == 25001


def test_conflicting_modes_and_invalid_clocks_fail_closed():
    with pytest.raises(SessionPolicyError):
        normalize_no_overnight_params({**PARAMS, 'fixedSession': {**PARAMS['fixedSession'], 'timezone': 'invalid-zone'}})
    with pytest.raises(SessionPolicyError):
        no_overnight_rule_params({'rules': [
            {'type': 'no_overnight_positions', 'params': PARAMS},
            {'type': 'no_overnight_positions', 'params': {'noEntryBeforeCloseMinutes':30, 'forceCloseBeforeCloseMinutes':15}}]})


@pytest.mark.parametrize('label,ready', [
    ('2026-10-28T00:00:00Z', '2026-10-29T13:30:00+00:00'),
    ('2026-10-30T00:00:00Z', '2026-11-02T14:30:00+00:00'),
    ('2026-03-06T00:00:00Z', '2026-03-09T13:30:00+00:00')])
def test_daily_context_is_adopted_at_next_fixed_open_across_weekends_and_dst(label, ready):
    from ati_shared_sdk.common.fixed_session import FixedSessionClock
    clock = FixedSessionClock(PARAMS['fixedSession'])
    assert clock.daily_context_ready_at(label).isoformat() == ready
    with pytest.raises(ValueError, match='date label'):
        clock.daily_context_ready_at('2026-10-29T13:30:00Z')
