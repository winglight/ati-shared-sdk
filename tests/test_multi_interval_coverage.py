from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json
import pytest
from ati_shared_sdk.common.market_data.session_coverage import SessionCoverageAccumulator
from ati_shared_sdk.common.market_data.research_coverage import slice_bar_coverage
from ati_shared_sdk.common.market_data.session_grid import session_bar_starts
from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile, exact_session_schedule

STEP = timedelta(minutes=5)
OPEN = datetime(2019, 5, 6, 22, tzinfo=UTC)
PAUSE = datetime(2019, 5, 7, 20, 15, tzinfo=UTC)
RESUME = PAUSE + timedelta(minutes=15)
CLOSE = datetime(2019, 5, 7, 21, tzinfo=UTC)


def accumulator(start=OPEN, end=CLOSE):
    return SessionCoverageAccumulator(symbol='MNQ', timeframe='5m', instrument_id='future.MNQ',
        calendar_code='CME_FUTURES', session='ETH', timezone_name='America/New_York',
        start=start, end=end, source_version='v', source_manifest='h')


def labels(acc, row):
    if acc.daily:
        return (row.query_start,)
    data = {"sessionOpen": row.opened, "sessionClose": row.closed}
    if row.matching_intervals is not None:
        data["matchingIntervals"] = [{"startTime": a, "endTime": b} for a,b in row.matching_intervals]
    return session_bar_starts(data, acc.step, start=acc.start, end=acc.end)


def proof(absent=()):
    acc = accumulator()
    grid = labels(acc, acc.sessions[0])
    acc.add_timestamps(stamp for stamp in reversed(grid) if stamp not in absent)
    return acc.finalize()


def test_actual_historical_calendar_same_session_and_exact_273_labels():
    acc = accumulator()
    assert len(acc.sessions) == 1
    assert len(labels(acc, acc.sessions[0])) == 273
    assert acc.sessions[0].label == '2019-05-07'
    assert PAUSE not in labels(acc, acc.sessions[0]) and RESUME in labels(acc, acc.sessions[0])
    assert len(acc.calendar_sessions()) == 1
    data = proof()
    assert data['coverageComplete'] and data['expectedBars'] == data['observedBars'] == 273
    assert slice_bar_coverage(data, start=OPEN, end=CLOSE) == data


def test_missing_edges_are_separate_and_cannot_traverse_pause():
    data = proof({PAUSE - STEP, RESUME})
    assert len(data['sessions'][0]['missingBarRanges']) == 2
    slice_bar_coverage(data, start=OPEN, end=CLOSE)
    forged = deepcopy(data)
    ranges = forged['sessions'][0]['missingBarRanges']
    ranges[0]['endTime'] = ranges[1]['endTime']; ranges[0]['missingBars'] = 2
    ranges.pop()
    with pytest.raises(ValueError, match='missing range'):
        slice_bar_coverage(forged, start=OPEN, end=CLOSE)


def test_pause_duplicates_count_as_offgrid_not_valid_duplicate():
    acc = accumulator()
    acc.add_timestamps(labels(acc, acc.sessions[0]))
    acc.add_timestamps([PAUSE, PAUSE, PAUSE + STEP, RESUME, PAUSE - STEP])
    data = acc.finalize()
    assert data['offGridBars'] == 3 and data['duplicateBars'] == 2
    assert data['observedBars'] == 273 and not data['coverageComplete']
    with pytest.raises(ValueError):
        slice_bar_coverage(data, start=OPEN, end=CLOSE)


@pytest.mark.parametrize('bad', [False, True])
def test_pause_only_preserves_evidence_never_complete(bad):
    acc = accumulator(PAUSE, RESUME)
    if bad: acc.add_timestamps([PAUSE, PAUSE + STEP])
    data = acc.finalize()
    assert len(data['sessions']) == 1 and data['expectedBars'] == 0
    assert data['offGridBars'] == (2 if bad else 0)
    assert not data['coverageComplete'] and acc.calendar_sessions() == []
    if not bad:
        assert slice_bar_coverage(data, start=PAUSE, end=RESUME) == data


def test_phase_clipping_conserves_labels_and_can_reslice_pause():
    data = proof({PAUSE - STEP, RESUME})
    phases = [slice_bar_coverage(data, start=a, end=b) for a,b in
              [(OPEN, PAUSE), (PAUSE, RESUME), (RESUME, CLOSE)]]
    for field in ('expectedBars','observedBars','missingBars'):
        assert sum(p[field] for p in phases) == data[field]
    pause = phases[1]
    assert len(pause['sessions']) == 1 and not pause['coverageComplete']
    assert slice_bar_coverage(pause, start=PAUSE, end=RESUME) == pause
    clipped = slice_bar_coverage(data, start=PAUSE - timedelta(minutes=2), end=RESUME + timedelta(minutes=2))
    assert clipped['expectedBars'] == 1 and clipped['missingBars'] == 1


def test_2021_transition_and_continuous_output_stable():
    profile = exact_session_profile('CME_FUTURES','ETH','future.MNQ','5m')
    for day, expected in [(25, 273), (28, 276)]:
        start = datetime(2021,6,day-1,22,tzinfo=UTC); end = datetime(2021,6,day,21,tzinfo=UTC)
        rows = exact_session_schedule(profile,'future.MNQ',start,end)['sessions']
        assert len(rows) == 1 and len(session_bar_starts(rows[0], STEP)) == expected


def test_input_contract_retains_warmup_and_selects_next_open_without_pause_labels():
    from ati_shared_sdk.common.canonical_json import canonical_hash
    from ati_shared_sdk.common.market_data.input_sessions import input_session_policy, filter_prepared_source_bars
    data = proof()
    source = {key: deepcopy(data[key]) for key in ('datasetKey','symbol','timeframe','instrumentId','calendar',
        'sessionProfile','session','timezone','datasetVersion','manifestHash','window','calendarVersion',
        'calendarEvidenceHash','calendarEvidenceBounds')}
    source.update(mode='EXACT_SESSION',coverageRole='PRIMARY',coverageHash=canonical_hash(data),
        sessions=[{key: deepcopy(value) for key,value in data['sessions'][0].items()
                   if key in {'date','startTime','endTime','sessionOpen','sessionClose','matchingIntervals'}}])
    body={'schemaVersion':'research-source-input-session.v1','policy':input_session_policy('ETH'),'datasets':[source]}
    contract={**body,'contentHash':canonical_hash(body)}
    manifest={'inputSessionContractHash':contract['contentHash'],'sourceDatasetVersions':{'MNQ|5m':'v'},
              'sourceManifestHashes':{'MNQ|5m':'h'}}
    # Early bars are warmup, not constrained to a later scoring phase. The next
    # available open after the last pre-pause bar remains RESUME, same session.
    bars=[{'timestamp':stamp} for stamp in (OPEN,PAUSE-STEP,PAUSE,PAUSE+STEP,RESUME)]
    selected=filter_prepared_source_bars(contract,manifest,bars,symbol='MNQ',timeframe='5m')
    assert [b['timestamp'] for b in selected]==[OPEN,PAUSE-STEP,RESUME]
    bad=[{'timestamp':PAUSE-STEP,'end':RESUME}]
    with pytest.raises(ValueError,match='crosses'):
        filter_prepared_source_bars(contract,manifest,bad,symbol='MNQ',timeframe='5m')
    with pytest.raises(ValueError,match='off the selected'):
        filter_prepared_source_bars(contract,manifest,[{'timestamp':RESUME+timedelta(seconds=1)}],symbol='MNQ',timeframe='5m')


@pytest.mark.parametrize('calendar,session,instrument,symbol,timeframe,start,end', [
    ('CME_FUTURES','ETH','future.MNQ','MNQ','5m',datetime(2021,6,27,22,tzinfo=UTC),datetime(2021,6,28,21,tzinfo=UTC)),
    ('US_EQUITIES','RTH','equity.SPY','SPY','5m',datetime(2025,3,10,13,30,tzinfo=UTC),datetime(2025,3,10,20,tzinfo=UTC)),
    ('US_EQUITIES','RTH','equity.SPY','SPY','1d',datetime(2025,3,10,0,tzinfo=UTC),datetime(2025,3,11,0,tzinfo=UTC)),
])
def test_continuous_bytes_hash_equal_previous_implementation(calendar,session,instrument,symbol,timeframe,start,end):
    from _original_session_coverage import SessionCoverageAccumulator as Original
    from ati_shared_sdk.common.canonical_json import canonical_hash
    args=dict(symbol=symbol,timeframe=timeframe,instrument_id=instrument,calendar_code=calendar,session=session,
              timezone_name='America/New_York',start=start,end=end,source_version='v',source_manifest='h')
    old,new=Original(**args),SessionCoverageAccumulator(**args)
    grid=[stamp for row in new.sessions for stamp in labels(new, row)]
    batch=grid[:-1]+grid[:1]+[start+timedelta(seconds=1)]
    old.add_timestamps(batch);new.add_timestamps(batch)
    assert json.dumps(old.finalize()) == json.dumps(new.finalize())
    assert canonical_hash(old.finalize()) == canonical_hash(new.finalize())
    assert old.calendar_sessions() == new.calendar_sessions()


def test_pause_envelope_opt_in_does_not_change_matching_query_or_evidence_bounds():
    from ati_shared_sdk.common.market_data.cme_calendar import cme_equity_matching_sessions
    assert cme_equity_matching_sessions('future.MNQ', PAUSE, RESUME)['sessions'] == []
    result = cme_equity_matching_sessions('future.MNQ', PAUSE, RESUME, include_envelope_overlap=True)
    full = cme_equity_matching_sessions('future.MNQ', OPEN, CLOSE)
    assert result == full
    assert result['sessions'][0]['date'] == '2019-05-07'
    with pytest.raises(ValueError, match='evidence bounds'):
        cme_equity_matching_sessions('future.MNQ', datetime(2024,1,2,tzinfo=UTC),
            datetime(2024,1,3,tzinfo=UTC), include_envelope_overlap=True)


def test_long_minute_window_retains_only_compact_segments_and_one_byte_per_slot():
    import sys
    acc = SessionCoverageAccumulator(symbol='MNQ', timeframe='1m', instrument_id='future.MNQ',
        calendar_code='CME_FUTURES', session='ETH', timezone_name='America/New_York',
        start=datetime(2019,5,6,tzinfo=UTC), end=datetime(2024,1,1,tzinfo=UTC),
        source_version='v', source_manifest='h')
    slots = sum(len(row.observed) for row in acc.sessions)
    assert slots > 1_000_000
    assert all(not hasattr(row,'labels') and not hasattr(row,'positions') for row in acc.sessions)
    assert all(len(row.grid.segments) <= 2 and row.grid.count == len(row.observed) for row in acc.sessions)
    assert all(isinstance(row.observed, bytearray) for row in acc.sessions)
    # Count retained objects recursively (not transient finalize sets). Each
    # session stores at most two grid segments rather than one datetime/dict key
    # per minute. Bytearray payload dominates the entire retained accumulator.
    visited = set()
    def retained(value):
        if id(value) in visited: return 0
        visited.add(id(value))
        total = sys.getsizeof(value)
        if isinstance(value, dict):
            total += sum(retained(k)+retained(v) for k,v in value.items())
        elif isinstance(value, (tuple,list,set)):
            total += sum(retained(v) for v in value)
        elif hasattr(value,'__slots__'):
            total += sum(retained(getattr(value,k)) for k in value.__slots__)
        elif hasattr(value,'__dict__'):
            total += retained(value.__dict__)
        return total
    assert retained(acc) < slots * 3
