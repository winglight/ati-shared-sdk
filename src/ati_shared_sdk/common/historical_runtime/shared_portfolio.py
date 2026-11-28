"""Independent Python reference for the prepared multi-instrument account clock."""

from collections import Counter, defaultdict
from datetime import UTC, datetime

from ..risk_runtime import evaluate_daily_trade_limit_rule, evaluate_max_notional_rule, evaluate_time_window_gate_rule
from .economics import frozen_entry_limit_reason
from .models import StudioBacktestExecutionConfig
from .prices import adverse_slippage_price, protective_bar_fill


def replay_prepared_portfolio(plan, bars):
    sources = {source["symbol"]: source for source in plan["sources"]}
    opens, closes, signals = defaultdict(dict), defaultdict(dict), defaultdict(list)
    final, active, reserved, exit_next, marks = {}, {}, {}, set(), {}
    for symbol, source in sources.items():
        width = int(source["timeframe"].removesuffix("m")) * 60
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

    def entry_rule_block(row, signal):
        evidence = {"timestamp": datetime.fromtimestamp(row["time"], UTC),
                    "entryPrice": signal.get("referencePrice") or row["close"],
                    "quantity": signal["quantity"]}
        for rule in plan.get("entryRules", []):
            kind = rule["type"]
            if kind == "max_notional":
                result = evaluate_max_notional_rule(rule_id=rule["ruleId"], rule_type=kind, scope="order",
                    signal=evidence, params={"maxNotional": rule["maximum"]}, default_quantity=signal["quantity"])
            else:
                result = evaluate_time_window_gate_rule(rule_id=rule["ruleId"], rule_type=kind, scope="preEntry",
                    signal=evidence, params={"timezone": "America/New_York", "windows": rule["windows"]})
            if result["decision"] == "block":
                return {"ruleId": rule["ruleId"], "reason": kind}
        return None

    def emit(kind, time, symbol, signal, **facts):
        events.append(dict(sequence=len(events) + 1, time=time, symbol=symbol, kind=kind,
                           sourceSignalKey=signal["sourceKey"], facts=facts))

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
        trades.append(dict(symbol=symbol, sourceSignalKey=signal["sourceKey"], side=side, quantity=quantity,
                           entryTime=entry_time, exitTime=time, entryPrice=entry, exitPrice=price,
                           pointValue=sources[symbol]["pointValue"], grossPnl=gross, commission=fees,
                           pnl=net, exitReason=reason))
        emit("EXIT", time, symbol, signal, reason=reason, price=price, quantity=quantity, grossPnl=gross,
             commission=fees, netPnl=net, balance=balance)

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
        observed_positions = {symbol: active[symbol][1] for symbol in closing if symbol in active}
        for symbol in sources:
            if symbol not in closing:
                continue
            row = closing[symbol]
            marks[symbol] = row["close"]
            if symbol in active:
                result = protective(symbol, active[symbol], row)
                if result:
                    settle(symbol, time, result.price, result.reason, result.limit_price)
                elif final[symbol] == time:
                    settle(symbol, time, row["close"], "flatten_at_end")
        for symbol in sources:
            for signal in signals[symbol, time]:
                action = signal["action"]
                emit("SIGNAL", time, symbol, signal, action=action)
                entry = action in {"BUY", "SELL"}
                held = observed_positions.get(symbol)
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
                    block = entry_rule_block(closing[symbol], signal)
                    if block is not None:
                        emit("BLOCK", time, symbol, signal, **block)
                        continue
                    reserved[symbol] = signal
                    emit("ORDER", time, symbol, signal, state="SUBMITTED", quantity=signal["quantity"])
                    continue
                emit("BLOCK", time, symbol, signal, reason=reason)
        for symbol in sources:
            if symbol not in opening:
                continue
            row = opening[symbol]
            marks[symbol] = row["open"]
            if symbol in active:
                result = protective(symbol, active[symbol], row, opening=True)
                if result:
                    settle(symbol, time, result.price, result.reason, result.limit_price)
                elif symbol in exit_next:
                    settle(symbol, time, row["open"], "reverse_signal")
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
                    emit("FILL", time, symbol, signal, price=price, quantity=signal["quantity"])
                    emit("ORDER_TERMINAL", time, symbol, signal, state="FILLED", reason="entry_price_touched")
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
    return dict(schema="ati-prepared-shared-account-report.v1", symbols=list(sources), initialCash=plan["initialCash"],
                endingCash=balance, totalPnl=balance - plan["initialCash"], grossPnl=sum(t["grossPnl"] for t in trades),
                commission=sum(t["commission"] for t in trades), maxDrawdown=max_drawdown, filledEntriesByUtcDate=dict(confirmed),
                eventCounts=dict(Counter(e["kind"] for e in events)), events=events, tradeList=trades, equityCurve=equity)
