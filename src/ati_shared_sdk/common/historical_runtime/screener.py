"""Prepared multi-instrument Screener portfolio on one causal event clock.

Close events precede the next open at the same instant. All symbols' opens are
processed together; a later bar extreme cannot release capacity for an earlier
open in a different symbol. Native fee, tick, slippage and protective fill
functions are used unchanged. No service, account or broker I/O is permitted.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal
import hashlib
import json
import math

from ..execution_templates import FeeFill, calculate_fill_fees, resolve_fee_profile
from ..screener_strategy import ScreenerPatternState, ScreenerStrategyContract
from ..screener_trading import ScreenerPortfolioLedger, amount, instant
from ..prop_evaluation import historical_account_limit_fill
from .instrument_context import with_frozen_instrument
from .prices import adverse_slippage_price, protective_bar_fill

ENGINE_VERSION = "prepared-screener-portfolio.v1"


def validate_execution(execution):
    allowed = {'initialCash', 'defaultQuantity', 'feeProfileId', 'commissionModel',
               'fillModel', 'flattenAtEnd', 'slippageModel', 'currency'}
    if set(execution) - allowed:
        raise ValueError('SCREENER_EXECUTION_FIELDS_UNSUPPORTED')
    if amount(execution.get('initialCash', 0)) <= 0 or not execution.get('feeProfileId'):
        raise ValueError('SCREENER_CAPITAL_AND_FEES_REQUIRED')
    if execution.get('commissionModel') != 'IBKR_DEFAULT' or execution.get('flattenAtEnd') is not True:
        raise ValueError('SCREENER_COST_OR_FLAT_POLICY_UNSUPPORTED')
    fill = execution.get('fillModel')
    if fill != 'next_bar_open' and fill != {'type': 'next_bar_open'}:
        raise ValueError('SCREENER_NEXT_OPEN_FILL_REQUIRED')
    if execution.get('currency', 'USD') != 'USD':
        raise ValueError('SCREENER_USD_EXECUTION_REQUIRED')
    slip = execution.get('slippageModel', {'type': 'fixed_ticks', 'ticks': 0, 'tickSize': .01})
    if not isinstance(slip, dict) or set(slip) - {'type', 'ticks', 'tickSize'} or slip.get('type', 'fixed_ticks') != 'fixed_ticks':
        raise ValueError('SCREENER_SLIPPAGE_MODEL_UNSUPPORTED')
    if any(isinstance(slip.get(key, default), bool) or not math.isfinite(float(slip.get(key, default)))
           or float(slip.get(key, default)) < 0 for key, default in (('ticks', 0), ('tickSize', .01))):
        raise ValueError('SCREENER_SLIPPAGE_VALUE_INVALID')
    if float(slip.get('tickSize', .01)) <= 0:
        raise ValueError('SCREENER_SLIPPAGE_VALUE_INVALID')
    return resolve_fee_profile(execution['feeProfileId']), slip


@with_frozen_instrument
def protection(*, instrument, bar, stop, target):
    return protective_bar_fill(symbol=instrument['symbol'], side='LONG', stop_loss=stop,
        take_profit=target, open_price=float(bar['open']), high=float(bar['high']), low=float(bar['low']))


@with_frozen_instrument
def account_protection(*, instrument, bar, position, net_balance, loss_limit):
    return historical_account_limit_fill(cash=float(net_balance), entry_price=float(position['entryPrice']),
        side='LONG', quantity=position['quantity'], point_value=1, trigger_equity=-float(loss_limit),
        bar=bar, symbol=instrument['symbol'])


def run_portfolio(*, contract, execution, instances, session, cancelled, initial_cash=None):
    """instances carry sealed histories, real instrument metadata and selectedAt."""
    contract = ScreenerStrategyContract.model_validate(contract)
    if contract.risk.max_positions != 1:
        raise ValueError('SCREENER_V1_SINGLE_POSITION_PORTFOLIO_REQUIRED')
    fees, slippage = validate_execution(execution)
    initial = amount(initial_cash if initial_cash is not None else execution['initialCash'])
    if initial <= 0:
        raise ValueError('SCREENER_CAPITAL_EXHAUSTED')
    cash = initial
    net_balance = Decimal(0)
    ledger = ScreenerPortfolioLedger(contract.risk.policy(), str(session['sessionDate']))
    close_at = instant(session['sessionClose'])
    flatten_at = close_at - timedelta(minutes=contract.parameters.flatten_minutes_before_close)
    states, instruments, pending, positions, failures = {}, {}, {}, {}, {}
    events = defaultdict(lambda: {'open': {}, 'close': {}})
    trades, decisions, equity = [], [], []
    marks = {}

    def check_cancel():
        if cancelled.is_set():
            raise ValueError('REPORT_CANCELLED')

    def fee(key, side, quantity, price):
        return calculate_fill_fees(fees, FeeFill(product=instruments[key]['symbol'], assetClass='STK',
            side=side, quantity=quantity, price=amount(price))).total

    def executable(key, price, side, *, limit=None):
        return amount(adverse_slippage_price(float(price), order_side=side,
            ticks=float(slippage.get('ticks', 0)), tick_size=float(slippage.get('tickSize', .01)),
            price_increment=float(instruments[key]['tickSize']), limit_price=limit))

    def record(key, at, kind, **values):
        decisions.append({'instrumentId': key, 'symbol': instruments[key]['symbol'],
                          'at': at.isoformat(), 'kind': kind, **values})

    def close_position(key, price, at, reason, *, limit=None):
        nonlocal cash, net_balance
        position = positions.pop(key)
        fill = executable(key, price, 'SELL', limit=limit)
        quantity = position['quantity']
        commission = position['entryFee'] + fee(key, 'sell', quantity, fill)
        gross = (fill-position['entryPrice']) * quantity
        net = gross-commission
        cash += fill * quantity - (commission-position['entryFee'])
        net_balance += net
        ledger.closing_fill(event_id=position['intentId']+':close', intent_id=position['intentId'],
            quantity=quantity, net_pnl=net, at=at.isoformat())
        trades.append({'instrumentId': key, 'symbol': instruments[key]['symbol'], 'side': 'LONG',
            'quantity': quantity, 'entryAt': position['entryAt'], 'exitAt': at.isoformat(),
            'entryPrice': str(position['entryPrice']), 'exitPrice': str(fill),
            'stopLoss': str(position['stop']), 'takeProfit': str(position['target']),
            'grossPnl': str(gross), 'commission': str(commission), 'netPnl': str(net), 'reason': reason})
        record(key, at, 'CLOSE', reason=reason, netPnl=str(net))
        if net_balance <= -contract.risk.account_daily_loss:
            ledger.stopped, ledger.stop_reason = True, 'ACCOUNT_DAILY_LOSS_STOP'

    for slot, instance in enumerate(instances):
        check_cancel()
        instrument, selected = instance['instrument'], instant(instance['selected_at'])
        key = instrument['instrumentId']
        if key in states:
            raise ValueError('SCREENER_DUPLICATE_SELECTED_INSTRUMENT')
        instruments[key] = instrument
        state = states[key] = ScreenerPatternState(contract, selected,
            instant(session['sessionOpen']), close_at)
        for bar in instance['warmup_bars']:
            state.on_closed_bar(bar)
        if state.atr is None or state.opening_bars != 3 and selected >= instant(session['sessionOpen']) + timedelta(minutes=15):
            raise ValueError('REPORT_SCREENER_INDICATOR_CONTEXT_INCOMPLETE')
        for bar in instance['bars']:
            start, end = instant(bar.get('start', bar['timestamp'])), instant(bar['end'])
            events[start]['open'][key] = (slot, bar)
            events[end]['close'][key] = (slot, bar)
        if not any(key in value['open'] for at, value in events.items() if at == flatten_at):
            raise ValueError('REPORT_SCREENER_FLATTEN_BAR_MISSING')

    for at, batch in sorted(events.items()):
        check_cancel()
        # Complete the previous interval before processing any next-open entry.
        for key, (_, bar) in sorted(batch['close'].items(), key=lambda item: item[1][0]):
            marks[key] = amount(bar['close'])
            if key in positions:
                position = positions[key]
                protective = protection(instrument=instruments[key], bar=bar,
                    stop=float(position['stop']), target=float(position['target']))
                # A standing stop bounds exposure before a later bar extreme.
                adverse = max(amount(bar['low']), amount(protective.price) if protective and protective.reason == 'stop_loss' else Decimal(0))
                observed = net_balance-position['entryFee'] + (adverse-position['entryPrice'])*position['quantity']
                if observed <= -contract.risk.account_daily_loss:
                    protective = account_protection(instrument=instruments[key], bar=bar, position=position,
                        net_balance=net_balance-position['entryFee'], loss_limit=contract.risk.account_daily_loss)
                    close_position(key, protective.price, at, 'account_daily_loss')
                    ledger.stopped, ledger.stop_reason = True, 'ACCOUNT_DAILY_LOSS_STOP'
                elif protective:
                    close_position(key, protective.price, at, protective.reason, limit=protective.limit_price)
            proposal = states[key].on_closed_bar(bar)
            if proposal:
                pending[key] = proposal
                record(key, at, 'CONFIRMATION', proposal=proposal)
            if key in positions:
                position = positions[key]
                failed = states[key].failure_exit(bar) if contract.pattern == 'VWAP_FIRST_PULLBACK' else amount(bar['close']) < position['failureLevel']
                if failed:
                    failures[key] = at

        openings = batch['open']
        # Reduce at an adverse gap, time boundary or confirmed failure first.
        for key in tuple(positions):
            if key not in openings:
                continue
            _, bar = openings[key]
            position = positions[key]
            gap = protection(instrument=instruments[key], bar={**bar, 'high': bar['open'], 'low': bar['open']},
                stop=float(position['stop']), target=float(position['target']))
            if gap:
                close_position(key, gap.price, at, gap.reason, limit=gap.limit_price)
            elif at >= flatten_at or failures.get(key) == at:
                close_position(key, bar['open'], at, 'session_flatten' if at >= flatten_at else 'pattern_failure')
            failures.pop(key, None)

        for key, proposal in list(pending.items()):
            if instant(proposal['executeAt']) < at:
                record(key, at, 'SKIP', reason='NEXT_OPEN_NOT_OBSERVED')
                pending.pop(key)
        for key, (_, bar) in sorted(openings.items(), key=lambda item: item[1][0]):
            marks[key] = amount(bar['open'])
            proposal = pending.pop(key, None)
            if proposal is None:
                continue
            if not states[key].in_entry_window(at) or at >= flatten_at:
                record(key, at, 'SKIP', reason='ENTRY_WINDOW_ENDED')
                continue
            price, stop = executable(key, bar['open'], 'BUY'), amount(proposal['stopPrice'])
            if proposal['priorHigh'] is not None and amount(proposal['priorHigh'])-price < contract.parameters.target_r*(price-stop):
                record(key, at, 'SKIP', reason='VWAP_TARGET_ROOM_INSUFFICIENT')
                continue
            intent = hashlib.sha256(f'{contract.workflow_id}:{key}:{proposal["confirmationAt"]}'.encode()).hexdigest()
            exit_stop = executable(key, stop, 'SELL')
            def estimated_cost(quantity):
                return fee(key, 'buy', quantity, price)+fee(key, 'sell', quantity, exit_stop)+(stop-exit_stop)*quantity
            observed_pnl = net_balance-sum(p['entryFee'] for p in positions.values()) + sum((marks[k]-p['entryPrice'])*p['quantity'] for k,p in positions.items())
            admitted = ledger.reserve(intent_id=intent, instrument_id=key, at=at.isoformat(), entry_price=price,
                stop_price=stop, atr=proposal['atr'], confirmation_close=proposal['confirmationClose'],
                available_cash=cash, account_net_pnl=observed_pnl, round_trip_cost=estimated_cost)
            if not admitted['accepted']:
                record(key, at, 'BLOCK', reason=admitted['reason'])
                continue
            quantity = admitted['reservation']['quantity']
            entry_fee = fee(key, 'buy', quantity, price)
            cash -= price*quantity+entry_fee
            ledger.opening_fill(event_id=intent+':open', intent_id=intent, quantity=quantity, at=at.isoformat())
            positions[key] = {'intentId': intent, 'entryPrice': price, 'entryFee': entry_fee,
                'entryAt': at.isoformat(), 'quantity': quantity, 'stop': stop,
                'target': price+(price-stop)*contract.parameters.target_r,
                'failureLevel': amount(proposal['failureLevel'])}
            record(key, at, 'OPEN', quantity=quantity, price=str(price), expectedStopLoss=str(quantity*(price-stop)+estimated_cost(quantity)))
        total_equity = cash+sum(marks[key]*position['quantity'] for key, position in positions.items())
        equity.append({'at': at.isoformat(), 'equity': str(total_equity)})
    if positions or ledger.positions or ledger.reservations:
        raise ValueError('REPORT_SCREENER_PORTFOLIO_NOT_FLAT')
    gross = sum((amount(trade['grossPnl']) for trade in trades), Decimal(0))
    commission = sum((amount(trade['commission']) for trade in trades), Decimal(0))
    if abs(cash-initial-(gross-commission)) > Decimal('.000001'):
        raise ValueError('REPORT_SCREENER_CASH_ACCOUNTING_MISMATCH')
    peak, maximum_drawdown = initial, Decimal(0)
    for item in equity:
        value = amount(item['equity']); peak = max(peak, value); maximum_drawdown = max(maximum_drawdown, peak-value)
    return {'complete': True, 'engineVersion': ENGINE_VERSION, 'positionFlat': True,
        'netRealizedPnl': str(gross-commission), 'grossRealizedPnl': str(gross), 'fees': str(commission),
        'tradeCount': len(trades), 'roundCount': len(trades), 'trades': trades, 'decisions': decisions,
        'initialCash': str(initial), 'endingCash': str(cash), 'equityCurve': equity,
        'maxDrawdown': str(maximum_drawdown), 'winRate': sum(amount(t['netPnl'])>0 for t in trades)/len(trades) if trades else None,
        'blockedReasons': dict(Counter(item['reason'] for item in decisions if item['kind'] in {'BLOCK','SKIP'})),
        'ledger': ledger.snapshot(), 'priceView': 'provider-unspecified',
        'executionAssumptions': {'clock': 'all-closes-then-all-opens', 'sameBarProtection': 'stop-first',
            'intrabarFillClock': 'interval-end-conservative-capacity', 'entryTieBreak': 'selection-slot',
            'funding': 'capital-carried-by-report-series', 'sessionExit': 'cash-close-minus-five-minutes'}}
