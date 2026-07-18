"""Pure recommendation classification for Monte Carlo reports."""

from __future__ import annotations


def classify_verdict(*, reliability_score: float, ruin_probability: float, p95_drawdown_pct: float) -> str:
    if reliability_score < 0.35 or ruin_probability > 0.1:
        return "stop_and_refactor"
    if reliability_score < 0.6 or ruin_probability > 0.03 or p95_drawdown_pct > 0.25:
        return "paper_only"
    return "continue_observation"


def position_sizing_recommendation(
    *,
    current_quantity: float,
    recommended_quantity: float,
    current_ruin_probability: float,
    recommended_ruin_probability: float,
) -> dict[str, object] | None:
    if recommended_quantity >= current_quantity:
        return None
    return {
        "type": "position_sizing",
        "recommendationType": "verified_recommendation",
        "change": f"Reduce default quantity from {current_quantity:g} to {recommended_quantity:g}.",
        "reason": (
            "Current position size exceeds the configured ruin/drawdown target in Monte Carlo paths; "
            f"estimated ruin probability changes from {current_ruin_probability:.4f} to {recommended_ruin_probability:.4f}."
        ),
        "patch": {"target": "execution.defaultQuantity", "value": recommended_quantity},
    }
