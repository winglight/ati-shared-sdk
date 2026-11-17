"""Frozen pre-BUG-795 oracle from ati-shared-sdk 7c4d577 (engine.py)."""
from datetime import UTC
from typing import Any
from zoneinfo import ZoneInfo
from ati_shared_sdk.common.monte_carlo.schemas import MonteCarloInputSet
from ati_shared_sdk.common.monte_carlo.metrics import quantile

def _intraday_stop_rules(input_set: MonteCarloInputSet) -> dict[str, Any]:
    timezone = ZoneInfo("America/New_York")
    daily: dict[str, dict[str, Any]] = {}
    timestamped_trades: list[dict[str, Any]] = []
    for trade in input_set.trades:
        timestamp = trade.exit_time or trade.entry_time
        if timestamp is None:
            continue
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        day = timestamp.astimezone(timezone).date().isoformat()
        timestamped_trades.append(
            {
                "tradeId": trade.trade_id,
                "timestamp": timestamp,
                "day": day,
                "pnl": float(trade.pnl),
            }
        )
        bucket = daily.setdefault(
            day,
            {
                "pnl": 0.0,
                "trades": 0,
                "maxLossStreak": 0,
                "currentLossStreak": 0,
                "tailLoss": 0.0,
            },
        )
        pnl = float(trade.pnl)
        bucket["pnl"] += pnl
        bucket["trades"] += 1
        if pnl < 0:
            bucket["tailLoss"] += abs(pnl)
        if pnl < 0:
            bucket["currentLossStreak"] += 1
            bucket["maxLossStreak"] = max(bucket["maxLossStreak"], bucket["currentLossStreak"])
        else:
            bucket["currentLossStreak"] = 0
    if not daily:
        return {"status": "blocked", "reason": "No timestamped trades are available for intraday stop rule synthesis."}
    losing_days = [abs(float(item["pnl"])) for item in daily.values() if float(item["pnl"]) < 0]
    trade_counts = [float(item["trades"]) for item in daily.values()]
    loss_streaks = [float(item["maxLossStreak"]) for item in daily.values()]
    candidates: list[dict[str, Any]] = []
    if losing_days:
        candidates.append(_evaluate_intraday_stop_rule(timestamped_trades, "maxDailyLossAmount", round(quantile(losing_days, 0.75), 2)))
    if loss_streaks and max(loss_streaks) > 0:
        candidates.append(_evaluate_intraday_stop_rule(timestamped_trades, "maxConsecutiveLosses", max(1, int(round(quantile(loss_streaks, 0.75))))))
    if trade_counts:
        candidates.append(_evaluate_intraday_stop_rule(timestamped_trades, "maxTradesPerDay", max(1, int(round(quantile(trade_counts, 0.9))))))
    daily_summaries = [
        {
            "day": day,
            "pnl": round(float(item["pnl"]), 2),
            "trades": int(item["trades"]),
            "maxLossStreak": int(item["maxLossStreak"]),
            "tailLoss": round(float(item["tailLoss"]), 2),
        }
        for day, item in sorted(daily.items())
    ]
    return {
        "status": "candidate_generated" if candidates else "insufficient_signal",
        "timezone": "America/New_York",
        "dayCount": len(daily),
        "daily": daily_summaries,
        "candidates": candidates,
    }

def _evaluate_intraday_stop_rule(
    trades: list[dict[str, Any]],
    rule: str,
    value: float | int,
) -> dict[str, Any]:
    basis_by_rule = {
        "maxDailyLossAmount": "P75 absolute losing-day PnL in America/New_York trading days",
        "maxConsecutiveLosses": "P75 daily max consecutive losing trades",
        "maxTradesPerDay": "P90 daily trade count",
    }
    path_by_rule = {
        "maxDailyLossAmount": "runtimeSpecs.riskSpec.rules.account[daily_max_loss].params.maxDailyLoss",
        "maxConsecutiveLosses": "runtimeSpecs.riskSpec.rules.preEntry[loss_streak_gate].params.maxConsecutiveLosses",
        "maxTradesPerDay": "runtimeSpecs.riskSpec.rules.preEntry[daily_trade_limit].params.maxTradesPerDay",
    }
    original_total = sum(float(item["pnl"]) for item in trades)
    original_daily_tail_loss = _daily_tail_loss(trades)
    allowed: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    trigger_count = 0
    state: dict[str, dict[str, Any]] = {}
    for trade in sorted(trades, key=lambda item: item["timestamp"]):
        day = str(trade["day"])
        bucket = state.setdefault(day, {"pnl": 0.0, "trades": 0, "lossStreak": 0, "halted": False})
        should_block = bool(bucket["halted"])
        if not should_block and rule == "maxTradesPerDay" and int(bucket["trades"]) >= int(value):
            should_block = True
        if should_block:
            blocked.append(trade)
            continue
        allowed.append(trade)
        pnl = float(trade["pnl"])
        bucket["pnl"] += pnl
        bucket["trades"] += 1
        if pnl < 0:
            bucket["lossStreak"] += 1
        else:
            bucket["lossStreak"] = 0
        triggered = False
        if rule == "maxDailyLossAmount" and float(bucket["pnl"]) <= -abs(float(value)):
            triggered = True
        elif rule == "maxConsecutiveLosses" and int(bucket["lossStreak"]) >= int(value):
            triggered = True
        if triggered and not bucket["halted"]:
            bucket["halted"] = True
            trigger_count += 1
    if rule == "maxTradesPerDay":
        trigger_count = len({str(item["day"]) for item in blocked})
    allowed_total = sum(float(item["pnl"]) for item in allowed)
    blocked_pnl = sum(float(item["pnl"]) for item in blocked)
    stressed_tail_loss = _daily_tail_loss(allowed)
    return {
        "rule": rule,
        "value": value,
        "basis": basis_by_rule.get(rule, "Monte Carlo intraday replay candidate"),
        "recommendationType": "next_experiment",
        "triggerCount": trigger_count,
        "blockedTradeCount": len(blocked),
        "blockedPnl": round(blocked_pnl, 2),
        "pnlImpact": round(allowed_total - original_total, 2),
        "tailLossImprovement": round(original_daily_tail_loss - stressed_tail_loss, 2),
        "originalTailLoss": round(original_daily_tail_loss, 2),
        "stressedTailLoss": round(stressed_tail_loss, 2),
        "patch": {
            "mode": "manual_review",
            "targetPath": path_by_rule.get(rule),
            "operation": "set",
            "value": value,
        },
    }

def _daily_tail_loss(trades: list[dict[str, Any]]) -> float:
    daily: dict[str, float] = {}
    for trade in trades:
        pnl = float(trade["pnl"])
        if pnl < 0:
            daily[str(trade["day"])] = daily.get(str(trade["day"]), 0.0) + abs(pnl)
    return sum(daily.values())
