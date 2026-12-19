from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import pytest

from ati_shared_sdk.common.market_data.bbe73_calendar import (
    build_bbe73_calendar_snapshot, patch_bbe73_calendar, require_bbe73_calendar_coverage, OLD, VERSION_2026,
)

@pytest.fixture(scope='module')
def snapshot(): return build_bbe73_calendar_snapshot()

@pytest.fixture
def workflow(): return json.loads((Path(__file__).parent/'bbe73_calendar_source.json').read_text())

def test_full_official_calendar_and_dst(snapshot):
    dates = snapshot['fullSessionDates']
    rows = {s['date']:s for s in snapshot['sessions']}
    assert dates[0]==snapshot['warmupStartDate'] and dates[-1]=='2025-12-31'
    assert snapshot['startDate']=='2019-05-06' and snapshot['warmupScored'] is False
    assert len([d for d in dates if d < snapshot['startDate']]) == 6
    for day in ['2019-07-03','2020-12-24','2021-11-26','2022-11-25','2023-07-03','2024-12-24','2025-07-03']:
        assert day in rows and day not in dates
    for day in ['2022-06-20','2025-01-09','2025-12-25']:
        assert day not in rows
    assert '2021-12-31' in dates
    assert rows['2025-03-07']['sessionOpen'].endswith('14:30:00+00:00')
    assert rows['2025-03-10']['sessionOpen'].endswith('13:30:00+00:00')
    assert not any(d.startswith('2026') for d in rows)
    assert not snapshot['coverageValidated'] and not snapshot['warmupValidated'] and not snapshot['executionReady']
    assert snapshot == build_bbe73_calendar_snapshot()

@pytest.mark.parametrize('lower,upper',[('2019-05-05','2025-12-31'),('2019-05-06','2026-01-01'),('2025-12-31','2025-01-01')])
def test_reject_unverified_bounds(lower,upper):
    with pytest.raises(ValueError): build_bbe73_calendar_snapshot(lower,upper)

def test_exact_patch_preserves_every_other_field(workflow,snapshot):
    original=deepcopy(workflow)
    patched=patch_bbe73_calendar(workflow,snapshot)
    assert workflow==original
    rth=next(n['config'] for n in patched['nodes'] if n['nodeId']=='rth')
    orig=next(n['config'] for n in original['nodes'] if n['nodeId']=='rth')
    assert rth['exports']['fullSessionKnown']=='marketLocalDate in parameters.fullSessionDates'
    # Revert only declared patch paths; the entire remainder must be identical.
    rth['exports']['fullSessionKnown']=orig['exports']['fullSessionKnown']
    rth['parameters']=orig['parameters']
    for tid,key in [('openFullSession','when'),('newDayReset','set')]:
        next(t for t in rth['machines'][0]['transitions'] if t['id']==tid)[key]=next(t for t in orig['machines'][0]['transitions'] if t['id']==tid)[key]
    patched['metadata']=original['metadata']
    assert patched==original
    # Full session permits 15:55 opening; early sessions are excluded, never shifted to another exit time.
    for row in snapshot['sessions']:
        if row['fullSession']:
            assert (datetime.fromisoformat(row['sessionClose'])-datetime.fromisoformat(row['sessionOpen'])).total_seconds()==23400

@pytest.mark.parametrize('field',['fullSessionDates','snapshotHash','sources','implementation'])
def test_reject_tampered_snapshot(workflow,snapshot,field):
    bad=deepcopy(snapshot);bad[field]=[] if isinstance(bad[field],list) else 'tampered'
    with pytest.raises(ValueError,match='snapshot_mismatch'): patch_bbe73_calendar(workflow,bad)

def test_reject_changed_source_predicate(workflow,snapshot):
    rth=next(n['config'] for n in workflow['nodes'] if n['nodeId']=='rth')
    rth['exports']['fullSessionKnown']=OLD+' or True'
    with pytest.raises(ValueError,match='source_predicate'):patch_bbe73_calendar(workflow,snapshot)

def test_calendar_implementation_disagreement_fails(monkeypatch):
    import ati_shared_sdk.common.market_data.bbe73_calendar as target
    monkeypatch.setattr(target,'exact_session_schedule',lambda *a:{'sessions':[]})
    with pytest.raises(ValueError,match='official_schedule_mismatch'):build_bbe73_calendar_snapshot()

def test_real_graph_compiles_and_excludes_early_and_closed_dates(workflow,snapshot):
    from ati_shared_sdk.common.strategy_semantics.state_machine import compile_state_machine_config, scan_state_machine
    patched=patch_bbe73_calendar(workflow,snapshot)
    config=next(n['config'] for n in patched['nodes'] if n['nodeId']=='rth')
    program=compile_state_machine_config(config)
    for stamp,expected in [('2019-05-06T13:30:00Z',True),('2025-07-03T13:30:00Z',False),('2025-01-09T14:30:00Z',False),('2025-12-31T14:30:00Z',True)]:
        row={'symbol':'SPY','timeframe':'5m','timestamp':stamp,'open':100.,'high':101.,'low':99.,'close':100.,'volume':1.,'is_closed':True}
        result=scan_state_machine([row],program)
        assert result.feature_rows[0]['fullSessionKnown'] is expected

def test_prefix_skips_holiday_and_early_close():
    snapshot=build_bbe73_calendar_snapshot('2025-07-07','2025-07-08')
    prefix=[d for d in snapshot['fullSessionDates'] if d < '2025-07-07']
    assert len(prefix)==6
    assert '2025-07-03' not in prefix and '2025-07-04' not in prefix
    assert snapshot['startDate']=='2025-07-07'


def test_versioned_2026_calendar_covers_original_window_with_public_schedule_only(workflow):
    snapshot = build_bbe73_calendar_snapshot('2025-01-01', '2026-12-31', version=VERSION_2026)
    patched = patch_bbe73_calendar(workflow, snapshot)
    days = {row['date']: row for row in snapshot['sessions']}
    assert '2026-07-03' not in days
    assert days['2026-11-27']['fullSession'] is False
    assert days['2026-12-24']['fullSession'] is False
    assert days['2026-03-06']['sessionOpen'].endswith('14:30:00+00:00')
    assert days['2026-03-09']['sessionOpen'].endswith('13:30:00+00:00')
    start, end = map(datetime.fromisoformat, ('2026-01-01T00:00:00+00:00', '2026-11-12T04:59:59+00:00'))
    config = next(n['config'] for n in workflow['nodes'] if n['nodeId'] == 'rth')
    with pytest.raises(ValueError, match='uncovered session on 2026-01-02'):
        require_bbe73_calendar_coverage(config, None, start, end)
    config = next(n['config'] for n in patched['nodes'] if n['nodeId'] == 'rth')
    require_bbe73_calendar_coverage(config, snapshot, start, end)
    config['parameters']['fullSessionDates'].remove('2026-01-02')
    with pytest.raises(ValueError, match='could not be verified'):
        require_bbe73_calendar_coverage(config, snapshot, start, end)


def test_legacy_partial_gap_only_blocks_uncovered_full_sessions(workflow):
    config = next(n['config'] for n in workflow['nodes'] if n['nodeId'] == 'rth')
    start, end = map(datetime.fromisoformat, ('2025-12-31T13:00:00+00:00', '2026-01-02T05:00:00+00:00'))
    require_bbe73_calendar_coverage(config, None, start, end)
    with pytest.raises(ValueError, match='uncovered session on 2026-01-02'):
        require_bbe73_calendar_coverage(config, None, start, datetime.fromisoformat('2026-01-02T20:00:00+00:00'))


@pytest.mark.parametrize('transition_id', ['openFullSession', 'newDayReset'])
def test_calendar_guard_rejects_mixed_legacy_and_versioned_predicates(workflow, transition_id):
    snapshot = build_bbe73_calendar_snapshot('2026-01-01', '2026-02-01', version=VERSION_2026)
    patched = patch_bbe73_calendar(workflow, snapshot)
    config = next(node['config'] for node in patched['nodes'] if node['nodeId'] == 'rth')
    legacy = next(node['config'] for node in workflow['nodes'] if node['nodeId'] == 'rth')
    transitions = config['machines'][0]['transitions']
    original = next(transition for transition in legacy['machines'][0]['transitions']
                    if transition['id'] == transition_id)
    index = next(index for index, transition in enumerate(transitions) if transition['id'] == transition_id)
    transitions[index] = original
    start = datetime.fromisoformat('2026-01-05T14:30:00+00:00')
    end = datetime.fromisoformat('2026-01-05T21:00:00+00:00')
    with pytest.raises(ValueError, match='could not be verified'):
        require_bbe73_calendar_coverage(config, snapshot, start, end)
