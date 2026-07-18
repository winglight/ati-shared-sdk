"""Shared deterministic asset-level simulation model."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping


@dataclass(frozen=True)
class AssetExecutionEstimate:
    summary: dict[str, Any]
    recommendations: dict[str, Any]
    diagnostics: dict[str, Any]


def estimate_asset_execution(
    *,
    trade_candidate: Mapping[str, Any],
    payoff_spec: Mapping[str, Any],
    timeout_ms: int | None = None,
    default_timeout_ms: int = 2500,
    evaluated_at: datetime | None = None,
) -> AssetExecutionEstimate:
    """Estimate candidate execution risk using the shared deterministic model."""

    now = evaluated_at or datetime.now(timezone.utc)
    quantity = _to_float(trade_candidate.get("quantity"), default=0.0)
    entry_price = _to_float(trade_candidate.get("entry_price"), default=0.0)
    mark_price = _to_float(trade_candidate.get("mark_price"), default=entry_price)
    horizon = _to_float(payoff_spec.get("horizon_s"), default=30.0)
    time_in_position = _to_float(trade_candidate.get("time_in_position_s"), default=0.0)
    price_gap = abs(entry_price - mark_price)
    calibration = _usable_calibration(payoff_spec.get("calibrationProfile") or payoff_spec.get("calibration_profile"))
    expected_slippage = max(1.0, round(0.25 + (quantity * 0.5) + price_gap, 2))
    p_loss = min(0.95, round(0.08 + min(quantity, 10.0) * 0.03 + price_gap * 0.01, 4))
    fill_prob = max(0.05, round(0.98 - min(quantity, 10.0) * 0.03, 4))
    calibration_source = None
    if calibration is not None:
        expected_slippage = _to_float(calibration.get("avgAbsSlippage"), default=expected_slippage)
        fill_prob = max(0.0, min(1.0, _to_float(calibration.get("fillProbability"), default=fill_prob)))
        p_loss = max(0.0, min(1.0, _to_float(calibration.get("lossProbability"), default=p_loss)))
        calibration_source = calibration.get("source") or "empirical_execution_profile"
    ev_pnl = round((mark_price - entry_price) * quantity - expected_slippage, 2)
    urgency = "high" if p_loss >= 0.25 or time_in_position > max(60.0, horizon) else "normal"
    return AssetExecutionEstimate(
        summary={
            "ev_pnl": ev_pnl,
            "p_loss": p_loss,
            "var_95": round(ev_pnl - expected_slippage * 6.0, 2),
            "es_95": round(ev_pnl - expected_slippage * 8.0, 2),
            "expected_slippage": expected_slippage,
            "fill_prob_30s": fill_prob,
        },
        recommendations={
            "exit_urgency": urgency,
            "suggested_exec_plan": {
                "plan_type": "time_sliced",
                "slices": 1 if urgency == "high" else 3,
                "slice_interval_s": 3 if urgency == "high" else 5,
                "order_type": "MARKET" if urgency == "high" else "LIMIT",
                "limit_offset_ticks": 0 if urgency == "high" else 1,
                "fallback": {"order_type": "MARKET", "after_s": 8 if urgency == "high" else 12},
            },
        },
        diagnostics={
            "latency_ms": min(timeout_ms or default_timeout_ms, 20),
            "weights_effective_n": None,
            "warnings": [] if calibration is not None or payoff_spec.get("calibrationProfile") is None else ["calibration profile ignored: insufficient or invalid empirical samples"],
            "calibrated": calibration is not None,
            "calibrationSource": calibration_source,
            "calibrationSampleCount": calibration.get("sampleCount") if calibration is not None else None,
            "evaluated_at": now.isoformat(),
        },
    )


def build_asset_execution_calibration(
    samples: list[Mapping[str, Any]],
    *,
    min_samples: int = 20,
    source: str = "orders.order_fills",
) -> dict[str, Any]:
    """Build an empirical calibration profile from real order/fill rows.

    Rows must come from actual order/fill persistence. If enough usable samples are
    not present, the returned profile is explicitly not calibrated.
    """

    usable: list[dict[str, float]] = []
    submitted = 0
    losses = 0
    for sample in samples:
        requested_price = _first_number(sample, "requestedPrice", "requested_price", "limit_price", "price", "entry_price")
        fill_price = _first_number(sample, "fillPrice", "fill_price", "avg_fill_price", "filled_price")
        filled_quantity = _first_number(sample, "filledQuantity", "filled_quantity", "quantity")
        ordered_quantity = _first_number(sample, "orderedQuantity", "ordered_quantity", "order_quantity")
        realized_pnl = _first_number(sample, "realizedPnl", "realized_pnl", "pnl")
        if ordered_quantity is not None and ordered_quantity > 0:
            submitted += 1
        if requested_price is None or fill_price is None or filled_quantity is None or filled_quantity <= 0:
            continue
        if realized_pnl is not None and realized_pnl < 0:
            losses += 1
        usable.append(
            {
                "absSlippage": abs(fill_price - requested_price),
                "filledQuantity": filled_quantity,
                "orderedQuantity": ordered_quantity or filled_quantity,
            }
        )
    if len(usable) < min_samples:
        return {
            "calibrated": False,
            "source": source,
            "sampleCount": len(usable),
            "minSamples": min_samples,
            "reason": "insufficient empirical fill samples",
        }
    filled_orders = sum(1 for item in usable if item["filledQuantity"] > 0)
    total_submitted = max(submitted, len(usable))
    return {
        "calibrated": True,
        "source": source,
        "sampleCount": len(usable),
        "minSamples": min_samples,
        "avgAbsSlippage": round(sum(item["absSlippage"] for item in usable) / len(usable), 6),
        "fillProbability": round(filled_orders / total_submitted, 6),
        "lossProbability": round(losses / len(usable), 6),
    }


def _to_float(value: Any, *, default: float) -> float:
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return float(text)
        except ValueError:
            return default
    return default


def _usable_calibration(value: Any) -> Mapping[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    if value.get("calibrated") is not True:
        return None
    sample_count = _to_float(value.get("sampleCount"), default=0.0)
    min_samples = _to_float(value.get("minSamples"), default=1.0)
    if sample_count < min_samples:
        return None
    return value


def _first_number(sample: Mapping[str, Any], *keys: str) -> float | None:
    for key in keys:
        if key not in sample:
            continue
        value = sample.get(key)
        parsed = _to_float(value, default=float("nan"))
        if parsed == parsed:
            return parsed
    return None
