from datetime import UTC, datetime, timedelta, timezone, tzinfo
from types import SimpleNamespace
from zoneinfo import ZoneInfo
import json
import random
import tracemalloc

import pytest

from ati_shared_sdk.common.monte_carlo import engine
from ati_shared_sdk.common.monte_carlo.schemas import MonteCarloAnalysisConfig, MonteCarloInputSet
from ati_shared_sdk.common.historical_runtime.event_rows import ReplayEventRows
import monte_carlo_intraday_reference as reference


@pytest.fixture(autouse=True)
def disk(tmp_path, monkeypatch):
    monkeypatch.setattr('ati_shared_sdk.common.historical_runtime.event_rows._event_temp_root', lambda: str(tmp_path))
    monkeypatch.setattr('ati_shared_sdk.common.prop_path_rows._event_temp_root', lambda: str(tmp_path))
    return tmp_path


def trades(count, seed=71):
    rng = random.Random(seed)
    start = datetime(2025, 11, 1, tzinfo=UTC)
    result = [SimpleNamespace(trade_id=str(i), entry_time=None,
                              exit_time=start + timedelta(minutes=i // 2),
                              pnl=rng.choice([-120.25, -7.5, 0.0, 17.75, 90.0])) for i in range(count)]
    rng.shuffle(result)
    return result


@pytest.mark.parametrize('count', [0, 1, 256, 257, 1000])
def test_complete_intraday_candidates_match_frozen_original(count, disk):
    source = SimpleNamespace(trades=trades(count))
    assert engine._intraday_stop_rules(source) == reference._intraday_stop_rules(source)
    assert not list(disk.iterdir())


@pytest.mark.parametrize('rule,value', [('maxDailyLossAmount', 100), ('maxConsecutiveLosses', 2), ('maxTradesPerDay', 3)])
def test_stable_sort_original_sum_order_and_dst_fold_match_original(rule, value, disk):
    source = trades(600)
    zone = ZoneInfo('America/New_York')
    # Python's same-tz fold ordering must not be replaced with UTC ordering.
    source[0].exit_time = datetime(2025, 11, 2, 1, 30, tzinfo=zone, fold=1)
    source[1].exit_time = datetime(2025, 11, 2, 1, 30, tzinfo=zone, fold=0)
    source[2].exit_time = datetime(2025, 11, 2, 6, 30, tzinfo=timezone(timedelta(hours=1)))
    source[3].exit_time = datetime(2025, 11, 2, 5, 30)  # Original naive -> UTC.
    source[4].exit_time = None
    source[5].pnl, source[6].pnl, source[7].pnl = 1e16, 1.0, -1e16
    rows = []
    for trade in source:
        stamp = trade.exit_time or trade.entry_time
        if stamp is None:
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        rows.append({'tradeId': trade.trade_id, 'timestamp': stamp,
                     'day': stamp.astimezone(zone).date().isoformat(), 'pnl': trade.pnl})
    assert engine._evaluate_intraday_stop_rule(rows, rule, value) == reference._evaluate_intraday_stop_rule(rows, rule, value)
    assert engine._intraday_stop_rules(SimpleNamespace(trades=source)) == reference._intraday_stop_rules(SimpleNamespace(trades=source))
    assert not list(disk.iterdir())


def test_seeded_complete_monte_carlo_report_matches_original(monkeypatch, disk):
    rows = trades(300)
    source = MonteCarloInputSet(sourceType='backtest', sourceRunId='memory-fixture',
        trades=[{'tradeId': t.trade_id, 'pnl': t.pnl, 'exitTime': t.exit_time} for t in rows])
    kwargs = dict(analysis_id='local-fixture', input_set=source,
                  config=MonteCarloAnalysisConfig(iterationCount=100, seed=19),
                  generated_at=datetime(2026, 1, 1, tzinfo=UTC))
    before = source.model_dump(mode='json')
    actual = engine.run_monte_carlo(**kwargs).model_dump(mode='json')
    monkeypatch.setattr(engine, '_intraday_stop_rules', reference._intraday_stop_rules)
    expected = engine.run_monte_carlo(**kwargs).model_dump(mode='json')
    assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)
    assert source.model_dump(mode='json') == before
    assert not list(disk.iterdir())


def test_large_derived_trade_history_has_bounded_auxiliary_memory(disk):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    # Exercise public JSON timestamps (pydantic_core.TzInfo), not only native UTC.
    source = MonteCarloInputSet(sourceType='backtest', sourceRunId='local-memory',
        trades=[{'tradeId': str(i), 'exitTime': (start + timedelta(seconds=i)).isoformat(),
                 'pnl': float(i % 7 - 4)} for i in range(60000)])
    expected = reference._intraday_stop_rules(source)
    tracemalloc.start()
    try:
        actual = engine._intraday_stop_rules(source)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert actual == expected
    assert peak < 8_000_000, peak  # Previous implementation: 16,122,752 bytes.
    assert not list(disk.iterdir())


def test_unpickleable_custom_timezone_preserves_original_fallback(disk):
    class LocalZone(tzinfo):
        def utcoffset(self, dt):
            return timedelta(hours=2)
        def dst(self, dt):
            return timedelta(0)
    source = trades(600)
    source[300].exit_time = datetime(2026, 1, 1, tzinfo=LocalZone())
    assert engine._intraday_stop_rules(SimpleNamespace(trades=source)) == reference._intraday_stop_rules(SimpleNamespace(trades=source))
    assert not list(disk.iterdir())


def test_missing_timestamps_and_nonfinite_pnls_retain_original_results(disk):
    source = trades(600)
    for trade in source:
        trade.exit_time = None
    assert engine._intraday_stop_rules(SimpleNamespace(trades=source)) == reference._intraday_stop_rules(SimpleNamespace(trades=source))
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    rows = [{'tradeId': str(i), 'timestamp': stamp, 'day': '2026-01-01',
             'pnl': [float('inf'), float('-inf'), float('nan'), 0.0, -2.0][i % 5]} for i in range(600)]
    actual = engine._evaluate_intraday_stop_rule(rows, 'maxTradesPerDay', 3)
    expected = reference._evaluate_intraday_stop_rule(rows, 'maxTradesPerDay', 3)
    assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)
    assert not list(disk.iterdir())


@pytest.mark.parametrize('phase', ['append', 'evaluate'])
@pytest.mark.parametrize('error_type', [OSError, KeyboardInterrupt])
def test_partial_disk_rows_are_cleaned_on_failure_or_interruption(monkeypatch, disk, phase, error_type):
    if phase == 'append':
        original = ReplayEventRows.append
        def fail(self, row):
            if len(self) == 270:
                raise error_type('injected local failure')
            return original(self, row)
        monkeypatch.setattr(ReplayEventRows, 'append', fail)
    else:
        def fail(*args):
            raise error_type('injected local failure')
        monkeypatch.setattr(engine, '_evaluate_intraday_stop_rule_with_rows', fail)
    with pytest.raises(error_type, match='injected local failure'):
        engine._intraday_stop_rules(SimpleNamespace(trades=trades(600)))
    assert not list(disk.iterdir())
