"""Pure recommendations derived from Monte Carlo reports."""

from __future__ import annotations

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
