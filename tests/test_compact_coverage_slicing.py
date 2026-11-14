"""Compact source proofs retain exact label-set semantics without building bars."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import random
from unittest.mock import patch

import pytest

from ati_shared_sdk.common.historical_runtime.bar_coverage import (
    evaluate_bar_coverage, missing_bar_ranges, sum_bar_coverage,
)
from ati_shared_sdk.common.market_data.research_coverage import slice_bar_coverage
from ati_shared_sdk.common.market_data.session_grid import SessionBarGrid, session_bar_grid


def text(value):
    return value.isoformat().replace('+00:00', 'Z')


def proof(*, step=timedelta(minutes=1), paused=False, daily=False):
    opened = datetime(2025, 3, 10, 13, 30, tzinfo=UTC)
    closed = opened + timedelta(minutes=390 if paused else 391)
    session = {'sessionOpen': text(opened), 'sessionClose': text(closed)}
    if paused:
        session['matchingIntervals'] = [
            {'startTime': text(opened), 'endTime': text(opened + timedelta(hours=2))},
            {'startTime': text(opened + timedelta(hours=3)), 'endTime': text(closed)},
        ]
    lower = opened.replace(hour=0, minute=0) if daily else opened
    labels = {lower} if daily else set(session_bar_grid(session, step).iter_labels())
    expected = {x for x in labels if lower <= x < closed}
    absent = set(sorted(expected)[::19])
    counts = evaluate_bar_coverage(expected_bars=len(expected), observed_bars=len(expected - absent))
    row = {**session, 'date': opened.date().isoformat(), 'startTime': text(lower), 'endTime': text(closed),
        **counts, 'missingBarRanges': missing_bar_ranges(expected, expected - absent, step=step, session_close=closed)}
    evidence = {**counts, 'datasetKey': 'MNQ|' + ('1d' if daily else f'{int(step.total_seconds() // 60)}m'),
        'symbol': 'MNQ', 'timeframe': '1d' if daily else f'{int(step.total_seconds() // 60)}m',
        'instrumentId': 'future.MNQ', 'session': 'RTH', 'window': {'startTime': text(lower), 'endTime': text(closed)},
        'sessions': [row]}
    return evidence, expected, absent, step, lower, closed


@pytest.mark.parametrize('paused,daily,minutes', [(False, False, 1), (False, False, 5), (True, False, 5), (False, True, 1440)])
def test_exact_set_oracle_for_subbar_windows_missing_ranges_and_pauses(paused, daily, minutes):
    evidence, expected, absent, step, lower, closed = proof(step=timedelta(minutes=minutes), paused=paused, daily=daily)
    original = deepcopy(evidence)
    randomizer = random.Random(776)
    width = int((closed - lower).total_seconds())
    for _ in range(80):
        left, right = sorted(randomizer.sample(range(width + 1), 2))
        start, end = lower + timedelta(seconds=left), lower + timedelta(seconds=right)
        labels = {x for x in expected if start <= x < end}
        lost = labels & absent
        counts = evaluate_bar_coverage(expected_bars=len(labels), observed_bars=len(labels - lost))
        expected_rows = [{**evidence['sessions'][0], **counts,
            'missingBarRanges': missing_bar_ranges(labels, labels - lost, step=step, session_close=closed)}] if labels else []
        for item in expected_rows:
            item.pop('matchingIntervals', None)  # Existing non-ETH projection wire contract.
        result = slice_bar_coverage(evidence, start=start, end=end)
        assert result == {**evidence, **sum_bar_coverage(expected_rows),
            'window': {'startTime': text(start), 'endTime': text(end)}, 'sessions': expected_rows}
    assert evidence == original


def test_long_history_does_not_enumerate_per_bar_labels():
    evidence, _, _, _, lower, closed = proof()
    template = evidence['sessions'][0]
    rows = []
    for day in range(4000):
        shift = timedelta(days=day)
        row = {**template, 'date': (lower + shift).date().isoformat(),
            **{key: text(datetime.fromisoformat(template[key].replace('Z', '+00:00')) + shift)
               for key in ('startTime', 'endTime', 'sessionOpen', 'sessionClose')},
            'missingBarRanges': [{**r, 'startTime': text(datetime.fromisoformat(r['startTime'].replace('Z', '+00:00')) + shift),
                                 'endTime': text(datetime.fromisoformat(r['endTime'].replace('Z', '+00:00')) + shift)}
                                for r in template['missingBarRanges']]}
        rows.append(row)
    end = closed + timedelta(days=3999)
    evidence = {**evidence, **sum_bar_coverage(rows), 'sessions': rows,
        'window': {'startTime': text(lower), 'endTime': text(end)}}
    with patch.object(SessionBarGrid, 'iter_labels', side_effect=AssertionError('per-bar materialization')):
        result = slice_bar_coverage(evidence, start=lower, end=end)
        assert result == evidence


def test_compact_clip_rejects_gap_ranges_which_cross_a_pause():
    evidence, _, _, step, lower, closed = proof(step=timedelta(minutes=5), paused=True)
    row = evidence['sessions'][0]
    opened = datetime.fromisoformat(row['sessionOpen'].replace('Z', '+00:00'))
    gap_start, gap_end = opened + timedelta(minutes=115), opened + timedelta(minutes=185)
    row.update(evaluate_bar_coverage(expected_bars=row['expectedBars'], observed_bars=row['expectedBars'] - 2),
        missingBarRanges=[{'startTime': text(gap_start), 'endTime': text(gap_end), 'missingBars': 2}])
    evidence.update(sum_bar_coverage([row]))
    with pytest.raises(ValueError, match='missing range'):
        slice_bar_coverage(evidence, start=lower, end=closed)
