from datetime import date, datetime
from decimal import Decimal

import pytest

from ati_shared_sdk.common.accounting.session_pnl import SessionPnl, SessionSeries, daily_portfolio_pnl


D = Decimal
DAYS = tuple(date(2026, 11, day) for day in (25, 27, 30))


def session(*trades):
    total = sum((D(value) for value in trades), D(0))
    return SessionPnl(total, total)


def test_both_ledgers_count_the_union_and_keep_flat_days_and_operating_costs():
    first, flat, last = DAYS
    ordinary = SessionSeries('ordinary/version-1', DAYS, {
        first: session(125, 95), flat: session(), last: session(100),
    })
    contracts = SessionSeries('option/version-1', (first, last), {
        first: session(-30, 110), last: session(100, 100),
    })
    report = daily_portfolio_pnl([ordinary, contracts], dict.fromkeys(DAYS, D(5)))

    assert [point.trading.net for point in report.days] == [D(300), D(0), D(300)]
    assert report.days[1].after_all_costs == D(-5)
    assert report.average_net == D(200)
    assert report.average_after_all_costs == D(195)


def test_missing_or_revised_fees_do_not_omit_the_trading_day():
    first, flat, last = DAYS
    summaries = {first: session(300), flat: session(), last: SessionPnl(D(200), None)}
    expected = dict.fromkeys(DAYS, D(5))
    current = SessionSeries('ordinary/version-1', DAYS, summaries)
    partial = daily_portfolio_pnl([current], expected)
    assert len(partial.days) == 3
    assert partial.known_net == D(500) and partial.average_net is None
    assert partial.average_after_all_costs is None
    assert partial.days[-1].incomplete_sources == ('ordinary/version-1',)

    corrected = SessionSeries('ordinary/version-1', DAYS, {**summaries, last: session(299)})
    assert daily_portfolio_pnl([corrected], expected).net == D(599)
    with pytest.raises(ValueError, match='distinct identities'):
        daily_portfolio_pnl([current, corrected], expected)


def test_unknown_cost_leaves_trading_net_available_but_suppresses_all_costs():
    day = DAYS[0]
    source = SessionSeries('options/version-1', (day,), {day: session(200)})
    missing_cost = daily_portfolio_pnl([source], {})
    assert missing_cost.average_net == D(200)
    assert missing_cost.average_after_all_costs is None
    assert missing_cost.missing_operating_cost_days == 1
    assert daily_portfolio_pnl([source], {day: D(0)}).average_after_all_costs == D(200)


def test_overnight_marks_roll_forward_and_unknown_marks_do_not_invent_income():
    first, closing, _ = DAYS
    opened = SessionPnl.from_marks(realized=D(0), previous_mark=D(0), closing_mark=D(30), trading_costs=D(0))
    closed = SessionPnl.from_marks(realized=D(40), previous_mark=D(30), closing_mark=D(0), trading_costs=D(0))
    source = SessionSeries('options/version-1', (first, closing), {first: opened, closing: closed})
    report = daily_portfolio_pnl([source], {first: D(0), closing: D(0)})
    assert [day.trading.net for day in report.days] == [D(30), D(10)]
    assert report.net == D(40)

    unknown = SessionPnl.from_marks(realized=D(40), previous_mark=None, closing_mark=D(0), trading_costs=D(0))
    assert unknown.known_net == D(40) and unknown.net is None
    missing_observation = SessionSeries('options/version-1', (first, closing), {first: opened})
    assert daily_portfolio_pnl([missing_observation], {}).incomplete_days == 1


def test_ordinary_native_partial_close_and_option_session_share_one_portfolio_result(tmp_path, monkeypatch, capsys):
    import hashlib
    import json
    import sys

    from ati_shared_sdk.common.accounting.execution_sessions import ClosingPrice, ExecutionSession, ledger_session_series
    from ati_shared_sdk.common.accounting.performance import PerformanceLedger
    from ati_shared_sdk.common.accounting.portfolio_report import main, report

    first, closing, unused = DAYS
    sessions = [ExecutionSession(day, datetime.fromisoformat(f'{day}T14:30:00Z'),
                                datetime.fromisoformat(f'{day}T{close}:00Z'))
                for day, close in zip(DAYS, ('21:00', '18:00', '21:00'), strict=True)]

    def trade(identity, day, side, quantity, price, fee, **fields):
        return dict(adapter_execution_id=str(identity), order_id=identity, adapter_id='ibkr_paper', account='fixture',
                    instrument_id='stock:X', symbol='X', sec_type='STK', currency='USD', commission_currency='USD',
                    side=side, quantity=quantity, price=price, metrics_owner_id='strategy-a', commission=fee,
                    fill_time=f'{day}T15:00:00Z', package_version_id=42) | fields

    exit_fill = trade(3, closing, 'SELL', 2, 120, 2,
                      entry_order_links=[{'order_id': 1, 'quantity': 1}, {'order_id': 2, 'quantity': 1}])
    ledger = PerformanceLedger.from_read_model(PerformanceLedger([
        trade(1, first, 'BUY', 1, 100, 1), trade(2, first, 'BUY', 1, 100, 1), exit_fill, exit_fill,
        trade(4, closing, 'BUY', 1, 10, 0, metrics_owner_id='MANUAL'),
        trade(5, unused, 'BUY', 1, 10, 0, package_version_id=43),
    ]).to_read_model())
    ordinary = ledger_session_series(ledger, source_id='ordinary/version-42', owner='strategy-a', version_id=42,
        sessions=sessions, complete_days=set(DAYS),
        closing_prices={first: {'stock:X': ClosingPrice(D(115), sessions[0].closes_at)}})
    assert [ordinary.results[day].net for day in DAYS] == [D(28), D(8), D(0)]

    options = SessionSeries('options/version-1', (first, closing), {first: session(100), closing: session(-30)})
    portfolio = daily_portfolio_pnl([ordinary, options], dict.fromkeys(DAYS, D(2)))
    assert [item.trading.net for item in portfolio.days] == [D(128), D(-22), D(0)]
    assert portfolio.net == D(106) and portfolio.after_all_costs == D(100)

    missing_mark = ledger_session_series(ledger, source_id='ordinary/version-42', owner='strategy-a', version_id=42,
        sessions=sessions, complete_days=set(DAYS), closing_prices={})
    assert [missing_mark.results[day].net for day in DAYS] == [None, None, D(0)]

    account = hashlib.sha256(b'fixture').hexdigest()
    bundle = {
        'schema': 'ati.portfolio-evidence/v1', 'portfolio_id': 'controlled-fixture', 'environment': 'PAPER',
        'ordinary': [{
            'account_fingerprint': account, 'source_id': 'ordinary/version-42', 'environment': 'PAPER',
            'owner': 'strategy-a', 'version_id': 42,
            'ledger': ledger.to_read_model() | {'accountScope': {'fingerprint': account, 'adapterId': 'ibkr_paper'}},
            'observed_days': [day.isoformat() for day in DAYS],
            'sessions': [{'day': window.day.isoformat(), 'opens_at': window.opens_at.isoformat(),
                          'closes_at': window.closes_at.isoformat()} for window in sessions],
            'closing_prices': {first.isoformat(): {'stock:X': {'price': '115', 'as_of': sessions[0].closes_at.isoformat()}}},
        }],
        'options': [{
            'account_fingerprint': account, 'strategy_version': 'qqq-plan-1',
            'source_id': 'options/version-1', 'environment': 'PAPER',
            'planned_days': [first.isoformat(), closing.isoformat()],
            'observations': [{'day': day.isoformat(), 'known_net_cash': str(item.known_net), 'net_cash': str(item.net)}
                             for day, item in options.results.items()],
        }],
        'operating_costs': {day.isoformat(): '2' for day in DAYS},
    }
    path = tmp_path / 'portfolio.json'
    path.write_text(json.dumps(bundle))
    monkeypatch.setattr(sys, 'argv', ['portfolio_report', str(path)])
    main()
    statement = json.loads(capsys.readouterr().out)
    assert (statement['planned_days'], statement['net'], statement['after_all_costs']) == (3, '106', '100')
    assert statement['evidence_sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()

    bundle['options'][0]['environment'] = 'LIVE'
    with pytest.raises(ValueError, match='portfolio environment'):
        report(bundle)


@pytest.mark.parametrize('evidence_kind', ['unversioned_fill', 'unresolved_entry_link'])
def test_native_order_with_unknown_version_keeps_its_deployment_month_partial(evidence_kind):
    from ati_shared_sdk.common.accounting.execution_sessions import ExecutionSession, ledger_session_series
    from ati_shared_sdk.common.accounting.performance import PerformanceLedger

    first, issue_day, closing = DAYS
    sessions = [ExecutionSession(day, datetime.fromisoformat(f'{day}T14:30:00Z'),
                                datetime.fromisoformat(f'{day}T18:00:00Z')) for day in DAYS]

    def fill(identity, day, side, price, **fields):
        return dict(adapter_execution_id=str(identity), order_id=identity, adapter_id='ibkr_paper',
                    account='fixture', instrument_id='stock:X', symbol='X', sec_type='STK', currency='USD',
                    commission_currency='USD', side=side, quantity=1, price=price, commission=1,
                    metrics_owner_id='spec-deployment:6', fill_time=f'{day}T15:00:00Z',
                    package_version_id=42) | fields

    if evidence_kind == 'unversioned_fill':
        unknown = fill(1, issue_day, 'BUY', 100, package_version_id=None)
    else:
        unknown = fill(1, issue_day, 'SELL', 100, package_version_id=None,
                       entry_order_links=[{'order_id': 999, 'quantity': 1}])
    later = [fill(2, closing, 'BUY', 100), fill(3, closing, 'SELL', 120,
             entry_order_links=[{'order_id': 2, 'quantity': 1}])]

    def project(fills):
        return ledger_session_series(PerformanceLedger(fills), source_id='ordinary/42',
                                     owner='spec-deployment:6', version_id=42, sessions=sessions,
                                     complete_days=set(DAYS), closing_prices={})

    result = project([unknown, *later])
    assert result.results[first] == session()
    assert result.results[issue_day].net is None
    assert result.results[closing] == SessionPnl(D(18), None)
    assert daily_portfolio_pnl([result], {}).average_net is None

    # An execution or issue with a different proven version is outside this report.
    other = project([unknown | {'package_version_id': 43}, *later])
    assert other.results[issue_day] == session()
    assert other.results[closing] == session(18)
