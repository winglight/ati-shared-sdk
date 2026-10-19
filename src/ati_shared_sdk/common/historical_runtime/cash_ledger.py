"""Independently rebuild historical cash in the original realization order.

The execution kernel applies each net trade PnL with ``cash + pnl``. Summing
PnL from zero and adding initial capital afterwards is not the same floating
point operation. Evidence readers must replay that ordered ledger instead of
changing the kernel, borrowing observed cash, or widening reconciliation bounds.
"""
from __future__ import annotations

from collections.abc import Iterable
import math


def _amount(value: float, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"historical cash {label} is invalid")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"historical cash {label} is invalid") from exc
    if not math.isfinite(number):
        raise ValueError(f"historical cash {label} must be finite")
    return number


def replay_cash_from_trade_pnls(initial_cash: float, trade_pnls: Iterable[float]) -> float:
    """Fold original-order net PnLs onto capital, with O(N) time/O(1) space.

    The caller owns completeness, realization order and trade-economics checks.
    An existing independently rebuilt balance can seed a continuation, so chunk
    boundaries never regroup additions or change the historical cash result.
    """
    cash = _amount(initial_cash, "initial balance")
    for pnl in trade_pnls:
        cash += _amount(pnl, "trade PnL")
        if not math.isfinite(cash):
            raise ValueError("historical cash running balance must be finite")
    return cash
