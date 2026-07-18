"""Pure metric helpers for Monte Carlo analysis."""

from __future__ import annotations

import math
from statistics import mean


def quantile(values: list[float], probability: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(item) for item in values if math.isfinite(float(item)))
    if not ordered:
        return 0.0
    p = min(max(float(probability), 0.0), 1.0)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * p
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def percentile_rank(values: list[float], observed: float) -> float:
    finite = [float(item) for item in values if math.isfinite(float(item))]
    if not finite:
        return 0.0
    count = sum(1 for item in finite if item <= observed)
    return count / len(finite)


def max_drawdown_pct_from_pnls(pnls: list[float], initial_cash: float) -> float:
    equity = max(float(initial_cash), 0.0)
    if equity <= 0:
        return 0.0
    peak = equity
    max_dd = 0.0
    for pnl in pnls:
        equity += float(pnl)
        peak = max(peak, equity)
        if peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak)
    return max_dd


def sharpe_from_returns(returns: list[float]) -> float:
    if len(returns) < 2:
        return 0.0
    avg = mean(returns)
    variance = sum((item - avg) ** 2 for item in returns) / (len(returns) - 1)
    std = math.sqrt(max(variance, 0.0))
    return (avg / std) * math.sqrt(252.0) if std > 1e-12 else 0.0


def profit_factor(pnls: list[float]) -> float:
    wins = sum(item for item in pnls if item > 0)
    losses = abs(sum(item for item in pnls if item < 0))
    if losses <= 1e-12:
        return wins if wins > 0 else 0.0
    return wins / losses
