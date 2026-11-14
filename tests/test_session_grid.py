from copy import deepcopy
from datetime import UTC, datetime, timedelta
import pytest
from ati_shared_sdk.common.market_data.session_grid import (
    canonical_matching_intervals, session_bar_starts, session_interval_manifest_fields,
)


def stamp(text): return datetime.fromisoformat(text.replace('Z','+00:00'))


def row():
    return {'sessionOpen':'2019-05-06T22:00:00Z','sessionClose':'2019-05-07T21:00:00Z',
        'matchingIntervals':[
            {'startTime':'2019-05-06T22:00:00Z','endTime':'2019-05-07T20:15:00Z'},
            {'startTime':'2019-05-07T20:30:00Z','endTime':'2019-05-07T21:00:00Z'}]}


def test_audited_pause_273_labels_not_276_and_no_mutation():
    r=row(); saved=deepcopy(r);grid=session_bar_starts(r,timedelta(minutes=5))
    assert len(grid)==273 and len(set(grid))==273 and r==saved
    assert stamp('2019-05-07T20:10Z') in grid
    assert stamp('2019-05-07T20:30Z') in grid
    assert not set(grid)&{stamp('2019-05-07T20:15Z')+i*timedelta(minutes=5) for i in range(3)}
    assert stamp('2019-05-07T21:00Z') not in grid


@pytest.mark.parametrize('minute',[1,3,5,15])
def test_clipping_conserves_original_grid_and_does_not_rebase(minute):
    r=row();step=timedelta(minutes=minute);grid=session_bar_starts(r,step)
    for cut in ['2019-05-07T00:00:00Z','2019-05-07T20:15:00Z','2019-05-07T20:19:32Z','2019-05-07T20:30:00Z']:
        left=session_bar_starts(r,step,end=cut);right=session_bar_starts(r,step,start=cut)
        assert left+right==grid
    assert session_bar_starts(r,step,start='2019-05-07T20:15Z',end='2019-05-07T20:30Z')==()
    assert session_bar_starts(r,step,start='2019-05-07T20:30Z',end='2019-05-07T20:30Z')==()


@pytest.mark.parametrize('step',[timedelta(minutes=7),timedelta(hours=1)])
def test_paused_partial_boundaries_fail_not_rebased(step):
    with pytest.raises(ValueError,match='align'):session_bar_starts(row(),step)


def test_continuous_legacy_ceil_partial_label_and_manifest_bytes():
    r={'sessionOpen':'2023-01-03T09:30:00-05:00','sessionClose':'2023-01-03T09:41:00-05:00'}
    expected=tuple(stamp(r['sessionOpen']).astimezone(UTC)+i*timedelta(minutes=5) for i in range(3))
    assert session_bar_starts(r,timedelta(minutes=5))==expected
    assert session_interval_manifest_fields(r)=={}
    r['matchingIntervals']=[{'startTime':r['sessionOpen'],'endTime':r['sessionClose']}]
    assert session_bar_starts(r,timedelta(minutes=5))==expected
    assert session_interval_manifest_fields(r)=={}


def test_touching_fragments_are_not_pauses_or_new_hash_identity():
    r={'sessionOpen':'2023-01-03T14:30:00Z','sessionClose':'2023-01-03T14:41:00Z',
       'matchingIntervals':[{'startTime':'2023-01-03T14:30:00Z','endTime':'2023-01-03T14:33:00Z'},
                            {'startTime':'2023-01-03T14:33:00Z','endTime':'2023-01-03T14:41:00Z'}]}
    assert len(canonical_matching_intervals(r))==1
    assert len(session_bar_starts(r,timedelta(minutes=5)))==3
    assert session_interval_manifest_fields(r)=={}


@pytest.mark.parametrize('mutation',[
    lambda r:r.update(matchingIntervals=None),lambda r:r.update(matchingIntervals=[]),
    lambda r:r['matchingIntervals'].reverse(),
    lambda r:r['matchingIntervals'][0].update(startTime='2019-05-06T22:01Z'),
    lambda r:r['matchingIntervals'][1].update(startTime='2019-05-07T20:10Z'),
    lambda r:r['matchingIntervals'][1].update(endTime='2019-05-07T20:55Z'),
    lambda r:r.update(sessionOpen='2019-05-06T22:00:00'),
    lambda r:r.update(sessionClose=r['sessionOpen']),
])
def test_invalid_evidence_is_never_continuous_fallback(mutation):
    r=row();mutation(r)
    with pytest.raises(ValueError):session_bar_starts(r,timedelta(minutes=5))


@pytest.mark.parametrize('step',[None,0,True,timedelta(0),timedelta(minutes=-1)])
def test_invalid_step(step):
    with pytest.raises(ValueError):session_bar_starts(row(),step)


def test_exact_pause_manifest_timezone_normalization():
    r=row();r['matchingIntervals'][0]['startTime']='2019-05-06T17:00:00-05:00'
    assert session_interval_manifest_fields(r)=={'matchingIntervals':row()['matchingIntervals']}
    with pytest.raises(ValueError):session_bar_starts(r,timedelta(minutes=5),start='2019-05-08T00:00Z',end='2019-05-06T00:00Z')


def test_compact_grid_index_matches_labels_and_has_no_per_bar_state():
    from dataclasses import fields, FrozenInstanceError
    from ati_shared_sdk.common.market_data.session_grid import session_bar_grid
    grid=session_bar_grid(row(),timedelta(minutes=1))
    labels=session_bar_starts(row(),timedelta(minutes=1))
    assert grid.count==len(labels)==1365
    assert len(grid.segments)==2
    assert {f.name for f in fields(grid)}=={'step','segments','count'}
    assert not hasattr(grid,'__dict__')
    assert tuple(grid.iter_labels())==labels
    assert [grid.index_of(label) for label in labels]==list(range(len(labels)))
    assert grid.index_of('2019-05-07T20:15Z') is None
    assert grid.index_of('2019-05-07T20:29Z') is None
    assert grid.index_of('2019-05-07T21:00Z') is None
    assert grid.index_of('2019-05-07T20:30:01Z') is None
    with pytest.raises(FrozenInstanceError):grid.count=0


def test_compact_clipped_offsets_and_empty_pause_grid():
    from ati_shared_sdk.common.market_data.session_grid import session_bar_grid
    grid=session_bar_grid(row(),timedelta(minutes=5),start='2019-05-07T20:09:32Z',end='2019-05-07T20:46Z')
    assert grid.count==5 and [seg[2] for seg in grid.segments]==[0,1]
    assert [grid.index_of(x) for x in grid.iter_labels()]==list(range(5))
    assert grid.index_of('2019-05-07T20:05Z') is None
    empty=session_bar_grid(row(),timedelta(minutes=5),start='2019-05-07T20:15Z',end='2019-05-07T20:30Z')
    assert empty.count==0 and empty.segments==() and tuple(empty.iter_labels())==()
    assert empty.index_of('2019-05-07T20:20Z') is None


def test_large_continuous_grid_stays_constant_space():
    from ati_shared_sdk.common.market_data.session_grid import session_bar_grid
    grid=session_bar_grid({'sessionOpen':'2000-01-01T00:00Z','sessionClose':'2025-01-01T00:00Z'},timedelta(minutes=1))
    assert grid.count>13_000_000 and len(grid.segments)==1
    assert grid.index_of('2000-01-01T00:00Z')==0
    assert grid.index_of('2024-12-31T23:59Z')==grid.count-1


@pytest.mark.parametrize('minutes', [1, 5, 15])
def test_compact_intersection_keeps_original_labels_and_reindexes_offsets(minutes):
    from ati_shared_sdk.common.market_data.session_grid import session_bar_grid
    grid = session_bar_grid(row(), timedelta(minutes=minutes))
    lower, upper = stamp('2019-05-07T20:09:32Z'), stamp('2019-05-07T20:46Z')
    expected = tuple(x for x in grid.iter_labels() if lower <= x < upper)
    clipped = grid.clipped(start=lower, end=upper)
    assert tuple(clipped.iter_labels()) == expected
    assert clipped.count == len(expected)
    assert [clipped.index_of(x) for x in expected] == list(range(len(expected)))
    assert grid.clipped(start=lower, end=lower).count == 0
    with pytest.raises(ValueError, match='reversed'):
        grid.clipped(start=upper, end=lower)
