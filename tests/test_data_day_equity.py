from datetime import datetime, timezone
from types import SimpleNamespace
import pytest
from ati_shared_sdk.common.historical_runtime.data_day_equity import ObservedDataDayEquity


def recorder(**kwargs):
    return ObservedDataDayEquity(start='2026-03-06T00:00:00Z',
        end='2026-03-12T23:59:59Z', initial_cash=1000, **kwargs)


def bar(stamp):
    return {'timestamp': stamp}


def test_actual_dates_include_zero_trade_days_without_calendar_gaps():
    evidence = recorder()
    evidence.observe_bar(bar('2026-03-06T15:00:00Z'), equity=1000)
    evidence.observe_bar(bar('2026-03-06T16:00:00Z'), equity=1001)
    evidence.observe_bar(bar('2026-03-10T15:00:00Z'), equity=1001)
    rows, contract = evidence.finalize()
    assert [r['date'] for r in rows] == ['2026-03-06', '2026-03-10']
    assert [r['pnl'] for r in rows] == [1, 0]
    assert [r['observedBarCount'] for r in rows] == [2, 1]
    assert contract['sessionCount'] == 2
    assert contract['status'] == 'OBSERVED'


def test_local_midnight_and_dst_not_host_or_utc_dates():
    evidence = recorder()
    for stamp in ['2026-03-07T04:59:00Z', '2026-03-07T05:00:00Z',
                  '2026-03-09T03:59:00Z', '2026-03-09T04:00:00Z']:
        evidence.observe_bar(bar(stamp), equity=1000)
    rows, contract = evidence.finalize()
    assert [r['date'] for r in rows] == ['2026-03-06', '2026-03-07', '2026-03-08', '2026-03-09']
    assert contract['timezone'] == 'America/New_York'


def test_explicit_timezone_and_inclusive_native_bounds():
    evidence = recorder(timezone_name='Asia/Shanghai')
    evidence.observe_bar(bar('2026-03-05T23:59:59Z'), equity=999)
    evidence.observe_bar(bar('2026-03-06T00:00:00Z'), equity=1000)
    evidence.observe_bar(bar('2026-03-12T23:59:59Z'), equity=1001)
    evidence.observe_bar(bar('2026-03-13T00:00:00Z'), equity=9999)
    rows, _ = evidence.finalize()
    assert [r['date'] for r in rows] == ['2026-03-06', '2026-03-13']
    assert [r['equity'] for r in rows] == [1000, 1001]


def test_request_execution_start_excludes_warmup(monkeypatch):
    from ati_shared_sdk.common.market_data import history_execution
    monkeypatch.setattr(history_execution, 'execution_start', lambda _: datetime(2026, 3, 10, tzinfo=timezone.utc))
    request = SimpleNamespace(end_time='2026-03-12T00:00:00Z', execution=SimpleNamespace(initial_cash=1000))
    evidence = ObservedDataDayEquity.for_request(request)
    evidence.observe_bar(bar('2026-03-06T15:00:00Z'), equity=9999)
    evidence.observe_bar(bar('2026-03-10T15:00:00Z'), equity=1000)
    rows, _ = evidence.finalize()
    assert len(rows) == 1 and rows[0]['date'] == '2026-03-10'


def test_terminal_costs_replace_last_observation_without_extra_day_or_bar():
    evidence = recorder()
    last = bar('2026-03-06T15:00:00Z')
    evidence.observe_bar(last, equity=1005)
    evidence.settle_terminal(last, cash=1003)
    rows, contract = evidence.finalize()
    assert rows == [{'date': '2026-03-06', 'equity': 1003, 'pnl': 3, 'observedBarCount': 1}]
    assert contract['observedBarCount'] == 1
    with pytest.raises(ValueError, match='observed input bar'):
        evidence.settle_terminal(bar('2026-03-07T15:00:00Z'), cash=1003)


def test_empty_input_has_no_synthetic_dates():
    rows, contract = recorder().finalize()
    assert rows == []
    assert contract['status'] == 'EMPTY'
    assert contract['sessionCount'] == contract['observedBarCount'] == 0


def test_legacy_naive_time_remains_utc_not_host_local():
    evidence = recorder()
    evidence.observe_bar(bar('2026-03-07T04:59:00'), equity=1000)
    rows, _ = evidence.finalize()
    assert rows[0]['date'] == '2026-03-06'


def test_invalid_time_rejected():
    with pytest.raises(ValueError):
        recorder().observe_bar(bar('bad'), equity=1000)


def test_nonfinite_duplicate_and_out_of_order_rejected():
    evidence = recorder()
    with pytest.raises(ValueError):
        evidence.observe_bar(bar('2026-03-06T15:00:00Z'), equity=float('nan'))
    evidence.observe_bar(bar('2026-03-06T15:00:00Z'), equity=1000)
    with pytest.raises(ValueError):
        evidence.observe_bar(bar('2026-03-06T15:00:00Z'), equity=1000)
    with pytest.raises(ValueError):
        evidence.observe_bar(bar('2026-03-06T14:59:00Z'), equity=1000)


def test_shared_replay_records_only_economic_bars_and_final_costs(monkeypatch):
    from test_prepared_historical_replay import fixture, run
    captured = []
    original = ObservedDataDayEquity.for_request.__func__

    def capture(cls, request):
        evidence = original(cls, request)
        captured.append(evidence)
        return evidence

    monkeypatch.setattr(ObservedDataDayEquity, 'for_request', classmethod(capture))
    args = fixture()
    result = run(args)
    assert len(captured) == 1
    rows, contract = captured[0].finalize()
    assert contract['sessionCount'] == 1
    assert contract['observedBarCount'] == len(args['bars'])
    assert contract['observedBarCount'] < len(args['bars']) + len(args['warmup_bars'])
    assert rows[0]['date'] == '2026-01-05'
    assert rows[0]['equity'] == pytest.approx(result['endingCash'])
    assert rows[0]['pnl'] == pytest.approx(result['netPnl'])
