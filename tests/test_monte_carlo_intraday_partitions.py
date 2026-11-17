from datetime import UTC, datetime, timedelta

import pytest

from ati_shared_sdk.common.monte_carlo import engine, intraday_rows
import monte_carlo_intraday_reference as reference


@pytest.fixture
def rows():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    # Stable ties are distinct source identities and cannot collapse in a join.
    return [dict(timestamp=start + timedelta(seconds=i // 3), day='2026-01-01',
                 tradeId=str(i), pnl=float(i % 7 - 4)) for i in reversed(range(600))]


@pytest.fixture(autouse=True)
def disk(tmp_path, monkeypatch):
    monkeypatch.setattr('ati_shared_sdk.common.prop_path_rows._event_temp_root', lambda: str(tmp_path))
    return tmp_path


@pytest.mark.parametrize('error_type', [OSError, KeyboardInterrupt])
def test_partial_partition_is_discarded_and_same_source_can_be_reused(rows, disk, monkeypatch, error_type):
    original = intraday_rows._DiskPartition.keep
    calls = 0
    error = error_type('local partition write interrupted')
    def fail_after_insert(self, ordinal, row):
        nonlocal calls
        original(self, ordinal, row)
        calls += 1
        if calls == 120:
            raise error
    with engine._intraday_replay(rows) as prepared:
        monkeypatch.setattr(intraday_rows._DiskPartition, 'keep', fail_after_insert)
        with pytest.raises(error_type) as exc:
            engine._evaluate_intraday_stop_rule(rows, 'maxTradesPerDay', 3, prepared=prepared)
        assert exc.value is error
        monkeypatch.setattr(intraday_rows._DiskPartition, 'keep', original)
        for rule, value in [('maxTradesPerDay', 3), ('maxConsecutiveLosses', 2), ('maxDailyLossAmount', 12)]:
            assert engine._evaluate_intraday_stop_rule(rows, rule, value, prepared=prepared) == reference._evaluate_intraday_stop_rule(rows, rule, value)
    assert not list(disk.iterdir())


def test_missing_selected_row_fails_instead_of_returning_partial_totals(rows, disk):
    with engine._intraday_replay(rows) as (ordered, _, _):
        with intraday_rows.intraday_partitions(ordered) as (indexed, allowed, blocked):
            selected = []
            for ordinal, row in indexed:
                allowed.keep(ordinal, row)
                selected.append(ordinal)
            ordered.db.execute('DELETE FROM rows WHERE n=?', (selected[50],))
            with pytest.raises(ValueError, match='intraday_partition_row_missing'):
                sum(item['pnl'] for item in allowed)
    assert not list(disk.iterdir())


def test_missing_source_row_fails_instead_of_silently_replaying_shorter_history(rows, disk):
    with engine._intraday_replay(rows) as (ordered, _, _):
        ordered.db.execute('DELETE FROM rows WHERE n=50')
        with intraday_rows.intraday_partitions(ordered) as (indexed, _, _):
            with pytest.raises(ValueError, match='intraday_source_row_missing'):
                list(indexed)
    assert not list(disk.iterdir())
