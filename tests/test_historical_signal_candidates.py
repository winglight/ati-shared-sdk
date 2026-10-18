"""One same-bar candidate contract for vector and stateful historical consumers."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from ati_shared_sdk.common.historical_runtime.signals import HistoricalWorkflowSignalsMixin as Signals


STAMP = datetime(2026, 10, 1, 14, 30, tzinfo=UTC)
BAR = {'timestamp': STAMP}


def row(action, **extra):
    return {'timestamp': STAMP.isoformat(), 'action': action, 'producerNodeId': action,
            'routeKey': 'original-route', 'preEntryRisk': {'decision': 'allow'}, **extra}


@pytest.mark.parametrize('actions,position,expected', [
    (['BUY', 'EXIT_SHORT'], None, 'BUY'),
    (['SELL', 'EXIT_LONG'], None, 'SELL'),
    (['EXIT_SHORT', 'BUY'], None, 'BUY'),
    (['EXIT_LONG', 'SELL'], None, 'SELL'),
    (['BUY', 'EXIT_SHORT'], 'SHORT', 'EXIT_SHORT'),
    (['SELL', 'EXIT_LONG'], 'LONG', 'EXIT_LONG'),
    (['BUY', 'EXIT_SHORT'], 'LONG', None),
    (['SELL', 'EXIT_LONG'], 'SHORT', None),
    (['SELL', 'BUY', 'EXIT_LONG'], None, 'SELL'),  # Existing first eligible entry contract.
    (['HOLD', 'REVERSE', 'EXIT_LONG'], 'LONG', 'REVERSE'),
    (['EXIT_SHORT', 'REVERSE'], None, 'REVERSE'),
    (['HOLD', 'EXIT_LONG', 'EXIT_SHORT'], None, None),
    ([], None, None),
])
def test_candidate_selection_preserves_existing_position_and_order_contract(actions, position, expected):
    rows = [row(action) for action in actions]
    original = deepcopy(rows)
    batch = Signals._signal_batch_for_bar(rows, BAR)
    selected = Signals._select_backtest_signal(
        batch, position=SimpleNamespace(side=position) if position else None)
    # Single rows retain the existing representation; all-HOLD decisions remain
    # non-entry observations. The executable multi-row selector has no fallback.
    assert (selected.get('action') if selected else None) == expected
    assert rows == original
    if selected:
        assert selected['routeKey'] == 'original-route'
        assert selected['preEntryRisk'] == {'decision': 'allow'}


def test_exact_duplicates_are_removed_without_merging_different_producers():
    first = row('BUY')
    other = row('BUY', producerNodeId='another-producer')
    batch = Signals._signal_batch_for_bar([first, deepcopy(first), other, row('EXIT_SHORT')], BAR)
    assert len(batch['_backtestCandidates']) == 3
    assert [candidate['producerNodeId'] for candidate in batch['_backtestCandidates']] == ['BUY', 'another-producer', 'EXIT_SHORT']


def test_prior_or_future_rows_cannot_be_restamped_as_current_signals():
    for difference in [-1, 1]:
        assert Signals._signal_batch_for_bar(
            [row('BUY', timestamp=(STAMP + timedelta(minutes=difference)).isoformat())], BAR) is None
    rows = [row('BUY'), row('EXIT_SHORT', timestamp=(STAMP-timedelta(minutes=5)).isoformat())]
    assert Signals._signal_batch_for_bar(rows, BAR)['action'] == 'BUY'


def test_legacy_untimed_rows_keep_all_candidates_and_receive_current_bar_clock():
    batch = Signals._signal_batch_for_bar([{'action': 'BUY'}, {'action': 'EXIT_SHORT'}], BAR)
    assert [candidate['timestamp'] for candidate in batch['_backtestCandidates']] == [STAMP, STAMP]
