"""Independent Python reference for the prepared multi-instrument account clock."""

from collections import Counter, defaultdict
from datetime import UTC, datetime
from math import isfinite

from ..prop_evaluation import AccountRuleState, historical_account_limit_fill, historical_position_equity_observation
from ..risk_runtime import (
    evaluate_daily_trade_limit_rule, evaluate_max_notional_rule, evaluate_max_order_quantity_rule,
    evaluate_max_symbol_position_rule, evaluate_time_window_gate_rule,
)
from .bar_coverage import timeframe_step
from .economics import frozen_entry_limit_reason
from .models import StudioBacktestExecutionConfig
from .prices import adverse_slippage_price, protective_bar_fill


def _account_rule_state(config, initial_cash):
    if not config:
        return None
    rules = []
    if rule := config.get("sessionLoss"):
        rules.append({"type": "period_loss_limit", "ruleId": rule["ruleId"],
                      "params": {"window": "trading_session", "amount": rule["amount"]}})
    if rule := config.get("equityFloor"):
        rules.append({"type": "equity_floor", "ruleId": rule["ruleId"],
                      "params": {"amount": rule["amount"], "upperLock": rule.get("upperLock")}})
    return AccountRuleState(risk_spec={"rules": {"account": rules}}, initial_balance=initial_cash)


def _account_action(state):
    if state is not None and state.hard_breach:
        return "flatten_and_halt"
    if state is not None and state.session_locked:
        return "flatten_and_lock_session"
    return "allow"


def _risk_snapshot(state):
    return {"sessionDate": state.current_session.isoformat() if state.current_session else None,
            "sessionStartBalance": state.session_start_balance,
            "equityFloor": state.equity_floor if isfinite(state.equity_floor) else None,
            "hardBreach": state.hard_breach, "sessionLocked": state.session_locked,
            "action": _account_action(state)}


def replay_prepared_portfolio(plan, bars, *, stateful=None):
    stateful = stateful or {}
    sources = {source["symbol"]: source for source in plan["sources"]}
    opens, closes, signals = defaultdict(dict), defaultdict(dict), defaultdict(list)
    final, active, reserved, exit_next, marks = {}, {}, {}, set(), {}
    for symbol, source in sources.items():
        width = int(timeframe_step(source["timeframe"]).total_seconds())
        for row in bars[symbol]:
            opens[row["time"]][symbol] = row
            closes[row["time"] + width][symbol] = row
        final[symbol] = bars[symbol][-1]["time"] + width
        for signal in source["signals"]:
            signals[symbol, signal["time"]].append(signal)
    events, trades, equity, confirmed = [], [], [], Counter()
    balance = peak = plan["initialCash"]
    max_drawdown = 0.0
    execution = StudioBacktestExecutionConfig.model_validate({"hardLimits": plan.get("hardLimits", {})})
    risk_config = plan.get("accountRules")
    risk = _account_rule_state(risk_config, balance)
    liquidate = {}

    def entry_rule_block(symbol, row, signal):
        evidence = {"timestamp": datetime.fromtimestamp(row["time"], UTC),
                    "symbol": symbol,
                    "entryPrice": signal.get("referencePrice") or row["close"],
                    "quantity": signal["quantity"]}
        for rule in plan.get("entryRules", []):
            kind = rule["type"]
            if kind == "max_notional":
                result = evaluate_max_notional_rule(rule_id=rule["ruleId"], rule_type=kind, scope="order",
                    signal=evidence, params={"maxNotional": rule["maximum"]}, default_quantity=signal["quantity"])
            elif kind == "max_order_quantity":
                result = evaluate_max_order_quantity_rule(rule_id=rule["ruleId"], rule_type=kind, scope="order",
                    signal=evidence, params={"maxQuantity": rule["maximum"]}, default_quantity=signal["quantity"])
            elif kind == "max_symbol_position":
                # The shared account only routes a new entry once this symbol is flat.
                result = evaluate_max_symbol_position_rule(rule_id=rule["ruleId"], rule_type=kind, scope="position",
                    signal=evidence, params={"maxSymbolPosition": rule["maximum"]}, positions_by_symbol={},
                    default_quantity=signal["quantity"])
            else:
                result = evaluate_time_window_gate_rule(rule_id=rule["ruleId"], rule_type=kind, scope="preEntry",
                    signal=evidence, params={"timezone": rule.get("timezone", "America/New_York"), "windows": rule["windows"]})
            if result["decision"] == "block":
                return {"ruleId": rule["ruleId"], "reason": kind}
        return None

    def emit(kind, time, symbol, signal, **facts):
        events.append(dict(sequence=len(events) + 1, time=time, symbol=symbol, kind=kind,
                           sourceSignalKey=signal["sourceKey"] if signal is not None else None, facts=facts))

    def fill_price(symbol, raw, action, limit):
        return adverse_slippage_price(raw, order_side=action, ticks=plan["slippageTicks"],
                                      tick_size=sources[symbol]["tickSize"],
                                      price_increment=sources[symbol]["tickSize"], limit_price=limit)

    def protective(symbol, holding, row, *, opening=False):
        signal, side, _, _ = holding
        return protective_bar_fill(
            symbol=symbol, side=side, stop_loss=signal["stopLoss"], take_profit=signal["takeProfit"],
            open_price=row["open"], high=row["open"] if opening else row["high"],
            low=row["open"] if opening else row["low"],
        )

    def pnl(symbol, holding, price):
        signal, side, _, entry = holding
        return (price - entry) * signal["quantity"] * (1 if side == "LONG" else -1) * sources[symbol]["pointValue"]

    def mark_to_market():
        value, gross = balance, 0.0
        for symbol in sources:
            if symbol in active:
                holding = active[symbol]
                value += pnl(symbol, holding, marks[symbol])
                gross += marks[symbol] * holding[0]["quantity"] * sources[symbol]["pointValue"]
        return value, gross

    def settle(symbol, time, raw, reason, limit=None):
        nonlocal balance
        holding = active.pop(symbol)
        signal, side, entry_time, entry = holding
        price = fill_price(symbol, raw, "SELL" if side == "LONG" else "BUY", limit)
        quantity = signal["quantity"]
        fees = 2 * sources[symbol]["feePerContract"] * quantity
        gross = pnl(symbol, holding, price)
        net = gross - fees
        balance += net
        exit_next.discard(symbol)
        evidence = {}
        if forced := liquidate.pop(symbol, None):
            evidence["accountRiskRuleId"] = risk_rule(forced)
        trades.append(dict(symbol=symbol, sourceSignalKey=signal["sourceKey"], side=side, quantity=quantity,
                           entryTime=entry_time, exitTime=time, entryPrice=entry, exitPrice=price,
                           pointValue=sources[symbol]["pointValue"], grossPnl=gross, commission=fees,
                           pnl=net, exitReason=reason, **evidence))
        emit("EXIT", time, symbol, signal, reason=reason, price=price, quantity=quantity, grossPnl=gross,
             commission=fees, netPnl=net, balance=balance, **evidence)

    def risk_rule(action):
        return risk_config["equityFloor" if action == "flatten_and_halt" else "sessionLoss"]["ruleId"]

    def risk_entry(action):
        return {"reason": "account_halted" if action == "flatten_and_halt" else "account_session_locked",
                "ruleId": risk_rule(action)}

    def account_observation(symbol, time, phase, observed=None):
        if risk is None:
            return None
        marked = mark_to_market()[0] if observed is None else observed
        # The completed interval ending at the reopen belongs to the outgoing
        # session. Only actual opening observations can roll the boundary here.
        clock = datetime.fromtimestamp(time - int(phase in {"intrabar", "close"}), UTC)
        before = risk.current_session
        state = risk.advance(timestamp=clock, equity=marked, balance=balance)
        breach = None
        if state.new_hard_breach:
            breach = state.action, state.equity_floor
        elif state.new_session_lock and not state.hard_breach:
            breach = state.action, risk.session_start_balance - risk.daily_loss_amount
        if before != risk.current_session or state.new_hard_breach or state.new_session_lock:
            facts = _risk_snapshot(risk) | {"balance": balance, "equity": marked, "phase": phase}
            if breach:
                facts.update(ruleId=risk_rule(breach[0]), threshold=breach[1])
            emit("ACCOUNT_RISK", time, symbol, None, **facts)
        if breach:
            liquidate.update(dict.fromkeys(active, breach[0]))
            for pending in sources:
                if pending in reserved:
                    emit("ORDER_TERMINAL", time, pending, reserved.pop(pending), state="REJECTED",
                         **risk_entry(breach[0]))
        return breach

    def forced_exit(symbol, time, quote):
        action = liquidate.get(symbol)
        if action is None or active[symbol][2] >= time:
            return False
        settle(symbol, time, quote, action)
        return True

    def close_bar(symbol, time, row):
        marks[symbol] = row["close"]
        if not forced_exit(symbol, time, row["close"]) and symbol in active:
            holding = active[symbol]
            fill = protective(symbol, holding, row)
            if risk is not None:
                signal, side, _, entry = holding
                point_value = sources[symbol]["pointValue"]
                other_equity = mark_to_market()[0] - pnl(symbol, holding, row["close"])
                _, adverse = historical_position_equity_observation(cash=other_equity, entry_price=entry,
                    side=side, quantity=signal["quantity"], point_value=point_value, bar=row,
                    protective_stop=signal["stopLoss"], symbol=symbol)
                if breach := account_observation(symbol, time, "intrabar", adverse):
                    action, threshold = breach
                    liquidation = historical_account_limit_fill(cash=other_equity, entry_price=entry,
                        side=side, quantity=signal["quantity"], point_value=point_value,
                        trigger_equity=threshold, bar=row, symbol=symbol)
                    settle(symbol, time, liquidation.price, action)
                    account_observation(symbol, time, "close")
                    return
            if fill:
                settle(symbol, time, fill.price, fill.reason, fill.limit_price)
            elif final[symbol] == time:
                settle(symbol, time, row["close"], "flatten_at_end")
        account_observation(symbol, time, "close")

    def day(time):
        return datetime.fromtimestamp(time, UTC).date().isoformat()

    def limited(time):
        if plan["maxDailyEntries"] is None:
            return False
        return evaluate_daily_trade_limit_rule(
            rule_id="daily", rule_type="daily_trade_limit", scope="preEntry",
            signal={"timestamp": datetime.fromtimestamp(time, UTC)},
            params={"maxTradesPerDay": plan["maxDailyEntries"]}, trade_count_by_day=confirmed,
        )["decision"] == "block"

    for time in sorted(opens.keys() | closes.keys()):
        closing = closes.get(time, {})
        opening = opens.get(time, {})
        observed_positions = {symbol: active[symbol] for symbol in closing if symbol in active}
        observed_pending = {symbol: reserved.get(symbol) for symbol in closing if symbol in stateful}
        observed_exits = exit_next.intersection(closing)
        for symbol in sources:
            if symbol in closing:
                close_bar(symbol, time, closing[symbol])
        if risk is not None:
            for symbol in sources:
                if symbol in closing and forced_exit(symbol, time, closing[symbol]["close"]):
                    account_observation(symbol, time, "close")
        for symbol in closing:
            if symbol in stateful:
                signals[symbol, time] = stateful[symbol].at_close(
                    closing[symbol], observed_positions.get(symbol), observed_pending[symbol], symbol in observed_exits)
        for symbol in sources:
            for signal in signals[symbol, time]:
                action = signal["action"]
                emit("SIGNAL", time, symbol, signal, action=action, **(signal.get("route") or {}))
                entry = action in {"BUY", "SELL"}
                if entry and (risk_action := _account_action(risk)) != "allow":
                    emit("BLOCK", time, symbol, signal, **risk_entry(risk_action))
                    continue
                held = observed_positions[symbol][1] if symbol in observed_positions else None
                if held == "LONG" and action in {"SELL", "EXIT_LONG"} or held == "SHORT" and action in {"BUY", "EXIT_SHORT"}:
                    if symbol in active:
                        exit_next.add(symbol)
                if not entry:
                    continue
                if held:
                    reason = "position_already_open"
                elif symbol in reserved:
                    reason = "pending_order"
                elif len(active) + len(reserved) >= plan["maxOpenPositions"]:
                    reason = "max_open_positions"
                elif limited(time):
                    reason = "daily_trade_limit"
                else:
                    block = entry_rule_block(symbol, closing[symbol], signal)
                    if block is not None:
                        emit("BLOCK", time, symbol, signal, **block)
                        continue
                    reserved[symbol] = signal
                    emit("ORDER", time, symbol, signal, state="SUBMITTED", quantity=signal["quantity"])
                    continue
                emit("BLOCK", time, symbol, signal, reason=reason)
        for symbol, row in opening.items():
            if symbol in stateful:
                stateful[symbol].begin_bar(row)
            marks[symbol] = row["open"]
        if opening:
            account_observation(None, time, "open")
        for symbol in sources:
            if symbol not in opening:
                continue
            row = opening[symbol]
            if not forced_exit(symbol, time, row["open"]) and symbol in active:
                result = protective(symbol, active[symbol], row, opening=True)
                if result:
                    settle(symbol, time, result.price, result.reason, result.limit_price)
                elif symbol in exit_next:
                    settle(symbol, time, row["open"], "reverse_signal")
            account_observation(symbol, time, "open")
        if risk is not None:
            for symbol in sources:
                if symbol in opening and forced_exit(symbol, time, opening[symbol]["open"]):
                    account_observation(symbol, time, "open")
        for symbol in sources:
            if symbol not in opening or symbol not in reserved:
                continue
            signal = reserved.pop(symbol)
            price = fill_price(symbol, opening[symbol]["open"], signal["action"], None)
            side = "LONG" if signal["action"] == "BUY" else "SHORT"
            direction = 1 if side == "LONG" else -1
            if limited(time):
                reason = "daily_trade_limit"
            elif (signal["stopLoss"] is not None and (price - signal["stopLoss"]) * direction <= 0
                  or signal["takeProfit"] is not None and (signal["takeProfit"] - price) * direction <= 0):
                reason = "invalid_entry_protection"
            else:
                mark, gross = mark_to_market()
                reason = frozen_entry_limit_reason(execution, side=side, quantity=signal["quantity"], price=price,
                                                   point_value=sources[symbol]["pointValue"], equity=mark, gross_notional=gross)
                if reason is None:
                    active[symbol] = signal, side, time, price
                    confirmed[day(time)] += 1
                    if symbol in stateful:
                        stateful[symbol].confirm_entry(signal, side, time)
                    emit("FILL", time, symbol, signal, price=price, quantity=signal["quantity"])
                    emit("ORDER_TERMINAL", time, symbol, signal, state="FILLED", reason="entry_price_touched")
                    account_observation(symbol, time, "post_fill")
                    continue
            emit("ORDER_TERMINAL", time, symbol, signal, state="REJECTED", reason=reason)
        mark, gross = mark_to_market()
        peak = max(peak, mark)
        max_drawdown = max(max_drawdown, peak - mark)
        equity.append(dict(time=time, equity=mark, balance=balance, grossExposure=gross))
    for symbol in sources:
        if symbol in reserved:
            emit("ORDER_TERMINAL", plan["end"], symbol, reserved.pop(symbol), state="END_OF_WINDOW", reason="end_of_window")
    assert not active and not reserved
    report = dict(schema="ati-prepared-shared-account-report.v1", symbols=list(sources), initialCash=plan["initialCash"],
                endingCash=balance, totalPnl=balance - plan["initialCash"], grossPnl=sum(t["grossPnl"] for t in trades),
                commission=sum(t["commission"] for t in trades), maxDrawdown=max_drawdown, filledEntriesByUtcDate=dict(confirmed),
                eventCounts=dict(Counter(e["kind"] for e in events)), events=events, tradeList=trades, equityCurve=equity)
    if risk is not None:
        report["accountRisk"] = {"configuration": risk_config, "sessionTimezone": "America/Chicago",
                                 "sessionReopenTime": "17:00", "state": _risk_snapshot(risk)}
    return report
