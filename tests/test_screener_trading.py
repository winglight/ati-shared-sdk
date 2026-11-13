from decimal import Decimal
import json
import pytest
from ati_shared_sdk.common.screener_trading import ScreenerPortfolioLedger, ScreenerRiskPolicy


def ledger():
    return ScreenerPortfolioLedger(ScreenerRiskPolicy(
        per_trade_loss=Decimal(50), max_notional=Decimal(10000), max_positions=1,
        daily_entries=2, cooldown_seconds=7200, loss_count_stop=2,
        account_daily_loss=Decimal(200), max_stop_atr=Decimal('1.5'), max_chase_atr=Decimal('.2')),
        session_date='2026-11-13')


def reserve(book, identity='first', symbol='stock-a', **changes):
    return book.reserve(**dict(dict(intent_id=identity, instrument_id=symbol,
        at='2026-11-13T09:50:00-05:00', entry_price=10, stop_price=9, atr=1,
        confirmation_close=10, available_cash=10000, account_net_pnl=0,
        round_trip_cost=lambda n: Decimal(2)), **changes))


def test_sizing_includes_costs_and_shares_cross_symbol_capacity():
    book=ledger()
    accepted=reserve(book)
    assert accepted['reservation']['quantity']==48  # 48 * $1 stop + $2 costs == $50
    assert reserve(book, 'second', 'stock-b')['reason']=='PORTFOLIO_POSITION_CAPACITY'
    assert reserve(book)['reused'] is True
    assert len(book.reservations)==1


def test_partial_fills_restart_and_cooldown_apply_across_stocks():
    book=ledger();reserve(book)
    book.opening_fill(event_id='open-1',intent_id='first',quantity=24,at='2026-11-13T09:50:01-05:00')
    book=book.restore(json.loads(json.dumps(book.snapshot())))
    book.opening_fill(event_id='open-1',intent_id='first',quantity=24,at='2026-11-13T09:50:01-05:00')
    book.opening_fill(event_id='open-2',intent_id='first',quantity=24,at='2026-11-13T09:50:02-05:00')
    assert book.entries==1
    book.closing_fill(event_id='close-1',intent_id='first',quantity=24,net_pnl=-20,at='2026-11-13T10:00:00-05:00')
    assert book.losses==0
    book.closing_fill(event_id='close-2',intent_id='first',quantity=24,net_pnl=-20,at='2026-11-13T10:01:00-05:00')
    assert book.losses==1
    assert reserve(book,'second','stock-b',at='2026-11-13T12:00:00-05:00')['reason']=='LOSS_COOLDOWN'
    assert reserve(book,'second','stock-b',at='2026-11-13T12:01:00-05:00')['accepted'] is True
    assert reserve(book)['reason']=='ENTRY_INTENT_ALREADY_TERMINAL'


def test_cancelled_remainder_does_not_count_as_another_entry():
    book=ledger();reserve(book)
    book.opening_fill(event_id='partial',intent_id='first',quantity=20,at='2026-11-13T09:50:00-05:00')
    book.closing_fill(event_id='flat',intent_id='first',quantity=20,net_pnl=-10,at='2026-11-13T10:00:00-05:00')
    assert 'first' in book.positions  # Remaining entry is still working.
    book.cancel_unfilled('first')
    assert not book.positions and book.losses==1 and book.entries==1


def test_price_limits_and_account_loss_are_not_relaxed_by_another_symbol():
    assert reserve(ledger(),entry_price=10.21)['reason']=='ENTRY_PRICE_CHASE_LIMIT'
    assert reserve(ledger(),stop_price=8)['reason']=='ENTRY_STOP_DISTANCE_LIMIT'
    book=ledger()
    assert reserve(book,account_net_pnl=-200)['reason']=='ACCOUNT_DAILY_LOSS_STOP'
    assert reserve(book,'other','stock-b',account_net_pnl=0)['reason']=='ACCOUNT_DAILY_LOSS_STOP'


def test_same_intent_cannot_change_geometry_and_fill_cannot_be_rewritten():
    book=ledger();reserve(book)
    with pytest.raises(ValueError,match='IDEMPOTENCY_CONFLICT'):
        reserve(book,entry_price=10.1)
    book.opening_fill(event_id='fill',intent_id='first',quantity=48,at='2026-11-13T09:50:00-05:00')
    with pytest.raises(ValueError,match='IDEMPOTENCY_CONFLICT'):
        book.opening_fill(event_id='fill',intent_id='first',quantity=47,at='2026-11-13T09:50:00-05:00')
