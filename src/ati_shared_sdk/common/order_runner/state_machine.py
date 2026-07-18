"""State names for the common order runner exit execution lifecycle."""

from __future__ import annotations

from typing import Literal

ExitExecutionState = Literal[
    "armed",
    "pre_exit_triggered",
    "limit_submitted",
    "retry_pending",
    "manual_review_required",
    "market_submitted",
    "filled",
    "failed",
    "frozen",
]

__all__ = ["ExitExecutionState"]
