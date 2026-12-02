"""Shared pre-entry risk semantics."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping
from typing import Any


def numeric_trend_direction(value: Any) -> str | None:
    """Decode the signed trend states emitted by TrendTracker."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    if value in (1, 2):
        return "long"
    if value in (-1, -2):
        return "short"
    return None


def market_regime_filter_enabled(config: Mapping[str, Any]) -> bool:
    """Legacy Trend Guardrails switch for higher-timeframe entry alignment.

    This does not calculate a classifier or disable the other entry safeguards.
    Omission keeps the existing requireMtfAlignment behavior.
    """
    if "marketRegimeFilter" not in config:
        return True
    regime = config["marketRegimeFilter"]
    if not isinstance(regime, Mapping):
        raise ValueError("risk.trend_guardrails config.marketRegimeFilter must be an object.")
    enabled = regime.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("risk.trend_guardrails config.marketRegimeFilter.enabled must be boolean.")
    return enabled


@dataclass(frozen=True)
class MtfAlignmentResult:
    score: float
    state: str
    reasons: tuple[str, ...]
    hard_failures: tuple[str, ...]


def evaluate_mtf_alignment(
    *,
    direction: str,
    primary_bias: str | None,
    higher_bias: str | None,
    require_alignment: bool,
    block_on_misalignment: bool,
    block_on_missing_htf: bool,
    require_higher_alignment: bool = True,
) -> MtfAlignmentResult:
    if not require_alignment:
        return MtfAlignmentResult(
            score=0.55,
            state="neutral",
            reasons=(),
            hard_failures=(),
        )

    if not require_higher_alignment:
        if primary_bias is not None and primary_bias != direction:
            reason = "MTF primary trend conflicts with entry direction."
            return MtfAlignmentResult(
                score=0.15, state="fail", reasons=(reason,),
                hard_failures=(reason,) if block_on_misalignment else (),
            )
        return MtfAlignmentResult(score=0.55, state="neutral", reasons=(), hard_failures=())

    if primary_bias == direction and higher_bias == direction:
        return MtfAlignmentResult(
            score=0.95,
            state="pass",
            reasons=("MTF trend alignment passed.",),
            hard_failures=(),
        )

    if primary_bias == direction and higher_bias is None:
        if block_on_missing_htf:
            reason = "MTF higher-timeframe trend input missing."
            return MtfAlignmentResult(
                score=0.15,
                state="missing",
                reasons=(reason,),
                hard_failures=(reason,),
            )
        return MtfAlignmentResult(
            score=0.75,
            state="pass",
            reasons=("MTF trend alignment passed with missing higher-timeframe input treated as neutral.",),
            hard_failures=(),
        )

    if primary_bias is None and higher_bias is None:
        reason = "MTF trend inputs missing."
        return MtfAlignmentResult(
            score=0.55,
            state="missing" if block_on_missing_htf else "unknown",
            reasons=(
                f"{reason} Alignment blocked by blockOnMissingHtf."
                if block_on_missing_htf
                else f"{reason} Alignment treated as neutral.",
            ),
            hard_failures=(reason,) if block_on_missing_htf else (),
        )

    reason = "MTF trend alignment conflicts with entry direction."
    return MtfAlignmentResult(
        score=0.15,
        state="fail",
        reasons=(reason,),
        hard_failures=(reason,) if block_on_misalignment else (),
    )
