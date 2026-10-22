"""Canonical ledger statistics shared by Studio and standalone research."""
from __future__ import annotations
from collections import Counter
from typing import Any
import math
from .timestamps import calendar_date_key
from .report_presentation import build_exit_method_stats
from ..market_data.history_execution import execution_start
_SIMULATION_REPORT_TIMEZONE = "America/New_York"
StudioSimulationRunCreateRequest = Any

def trade_metrics(trade_events: list[dict[str, Any]], request: StudioSimulationRunCreateRequest) -> dict[str, Any]:
    closed = [event for event in trade_events if event.get("pnl") is not None]
    if not closed:
        return {
            "status": "no_closed_trades",
            "source": "simulation_trade_ledger",
            "pricingModel": "bar_close_exit_ledger",
            "closedTrades": 0,
            "totalPnl": 0.0,
            "grossPnl": 0.0,
            "commission": 0.0,
            "winRate": 0.0,
            "sharpeRatio": 0.0,
            "profitFactor": None,
            "expectancy": 0.0,
            "avgPnl": 0.0,
            "maxDrawdown": 0.0,
            "maxDrawdownPct": 0.0,
            "tradesPerDay": 0.0,
            "tradesPerYear": 0.0,
            "avgHoldingBars": 0.0,
            "avgHoldingSeconds": 0.0,
            "zeroHoldingTrades": 0,
            "exitReasonCounts": {},
            "exitReasonStats": [],
        }
    pnls = [float(event.get("pnl") or 0.0) for event in closed]
    gross_pnls = [float(event.get("grossPnl") or 0.0) for event in closed]
    commissions = [float(event.get("commission") or 0.0) for event in closed]
    wins = [pnl for pnl in pnls if pnl > 0]
    losses = [pnl for pnl in pnls if pnl < 0]
    reason_counts: Counter[str] = Counter(str(event.get("exitReason") or "unknown") for event in closed)
    initial_cash = float(request.execution.initial_cash or 0.0)
    equity = initial_cash
    peak = initial_cash
    max_drawdown = 0.0
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, peak - equity)
    window_seconds = max((request.end_time - execution_start(request)).total_seconds(), 0.0)
    window_days = max(window_seconds / 86400.0, 1.0 / 86400.0)
    total_pnl = sum(pnls)
    daily_pnl: dict[str, float] = {}
    for event, pnl in zip(closed, pnls, strict=True):
        # Match backtest report days; prop-account session boundaries are
        # evaluated separately by AccountRuleState in America/Chicago.
        day = calendar_date_key(event.get("exitTime"), _SIMULATION_REPORT_TIMEZONE) or "unknown"
        daily_pnl[day] = daily_pnl.get(day, 0.0) + pnl
    daily_returns = [value / initial_cash for value in daily_pnl.values()] if initial_cash > 0 else []
    sharpe_ratio = 0.0
    if len(daily_returns) >= 2:
        mean_return = sum(daily_returns) / len(daily_returns)
        variance = sum((value - mean_return) ** 2 for value in daily_returns) / (len(daily_returns) - 1)
        if variance > 1e-24:
            sharpe_ratio = (mean_return / math.sqrt(variance)) * math.sqrt(252.0)
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    profit_factor = None if gross_loss == 0 else round(gross_profit / gross_loss, 6)
    return {
        "status": "completed",
        "source": "simulation_trade_ledger",
        "pricingModel": "bar_close_exit_ledger",
        "closedTrades": len(closed),
        "totalPnl": round(total_pnl, 6),
        "grossPnl": round(sum(gross_pnls), 6),
        "commission": round(sum(commissions), 6),
        "winRate": round(len(wins) / len(closed), 6),
        "sharpeRatio": round(sharpe_ratio, 6),
        "profitFactor": profit_factor,
        "expectancy": round(total_pnl / len(closed), 6),
        "avgPnl": round(total_pnl / len(closed), 6),
        "maxDrawdown": round(max_drawdown, 6),
        "maxDrawdownPct": round(max_drawdown / initial_cash, 6) if initial_cash > 0 else None,
        "tradesPerDay": round(len(closed) / window_days, 6),
        "tradesPerYear": round((len(closed) / window_days) * 252.0, 6),
        "avgHoldingBars": round(sum(float(event.get("holdingBars") or 0.0) for event in closed) / len(closed), 6),
        "avgHoldingSeconds": round(sum(float(event.get("holdingSeconds") or 0.0) for event in closed) / len(closed), 6),
        "zeroHoldingTrades": sum(
            1
            for event in closed
            if float(event.get("holdingBars") or 0.0) <= 0
            or float(event.get("holdingSeconds") or 0.0) <= 0
        ),
        "exitReasonCounts": dict(reason_counts),
        "exitReasonStats": build_exit_method_stats(closed),
        "eeExitTrades": sum(count for reason, count in reason_counts.items() if reason not in {"opposite_signal", "end_of_window"}),
        "oppositeSignalExitTrades": reason_counts.get("opposite_signal", 0),
        "endWindowExitTrades": reason_counts.get("end_of_window", 0),
    }

