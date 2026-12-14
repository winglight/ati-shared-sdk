from datetime import date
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
