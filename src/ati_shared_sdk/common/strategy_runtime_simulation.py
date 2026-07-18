"""Strategy-level runtime simulation gate built on the shared asset model."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import uuid4

from ati_shared_sdk.common.simulation_model import AssetExecutionEstimate, estimate_asset_execution


@dataclass(frozen=True)
class RuntimeSimulationDecision:
    status: str
    action: str
    reason: str
    enforcement_mode: str
    trace: dict[str, Any]
    adjusted_quantity: float | None = None
    adjusted_order_type: str | None = None
    adjusted_limit_price: float | None = None


def evaluate_strategy_runtime_simulation(
    *,
    simulation_spec: Mapping[str, Any] | None,
    order: Mapping[str, Any],
    symbol: str,
    side: str,
    quantity: float,
    order_type: str,
    limit_price: float | None = None,
    stop_price: float | None = None,
    invoker_price: float | None = None,
    evaluated_at: datetime | None = None,
) -> RuntimeSimulationDecision:
    """Evaluate strategy-level pre-order simulation from workflow simulationSpec."""

    now = evaluated_at or datetime.now(timezone.utc)
    if not isinstance(simulation_spec, Mapping) or not _boolish(
        simulation_spec.get("enabled")
    ):
        return _decision(
            status="disabled",
            action="allow",
            reason="strategy_simulation_disabled",
            enforcement_mode="off",
            now=now,
            simulation_spec=simulation_spec,
        )

    runtime_spec = _mapping(
        simulation_spec.get("runtime")
        or simulation_spec.get("runtimeSimulation")
        or simulation_spec.get("runtimePolicy")
    )
    spec = runtime_spec or simulation_spec
    if not _boolish(spec.get("enabled", True)):
        return _decision(
            status="disabled",
            action="allow",
            reason="strategy_runtime_simulation_disabled",
            enforcement_mode="off",
            now=now,
            simulation_spec=simulation_spec,
        )

    mode = _mode(
        spec.get("mode")
        or spec.get("enforcementMode")
        or spec.get("orderActionMode")
        or simulation_spec.get("enforcementMode")
        or "shadow"
    )
    entry_price = _price(
        limit_price,
        stop_price,
        invoker_price,
        _metadata_number(order, "mark_price", "markPrice", "last_price", "lastPrice", "current_price", "currentPrice", "price"),
    )
    if entry_price is None:
        return _decision(
            status="not_evaluated",
            action="allow",
            reason="strategy_simulation_price_unavailable",
            enforcement_mode=mode,
            now=now,
            simulation_spec=simulation_spec,
            warnings=["price_unavailable"],
        )

    mark_price = _price(
        _metadata_number(order, "mark_price", "markPrice", "last_price", "lastPrice", "current_price", "currentPrice"),
        invoker_price,
        entry_price,
    )
    payoff_spec = _mapping(spec.get("payoffSpec") or spec.get("payoff")) or {}
    horizon_s = _number(spec.get("horizonS") or spec.get("horizon_s"))
    if horizon_s is not None:
        payoff_spec = {**payoff_spec, "horizon_s": horizon_s}
    estimate = estimate_asset_execution(
        trade_candidate={
            "symbol": symbol,
            "side": side,
            "quantity": quantity,
            "entry_price": entry_price,
            "mark_price": mark_price,
            "time_in_position_s": _metadata_number(order, "time_in_position_s", "timeInPositionS") or 0,
        },
        payoff_spec=payoff_spec,
        evaluated_at=now,
    )
    thresholds = _mapping(spec.get("thresholds") or spec.get("limits")) or {}
    breaches = _threshold_breaches(estimate, thresholds)
    trace = _trace(
        now=now,
        simulation_spec=simulation_spec,
        mode=mode,
        order={
            "symbol": symbol,
            "side": side,
            "quantity": quantity,
            "orderType": order_type,
            "entryPrice": entry_price,
            "markPrice": mark_price,
        },
        estimate=estimate,
        breaches=breaches,
    )
    if not breaches:
        trace.update(
            {
                "status": "passed",
                "action": "allow",
                "reason": "strategy_simulation_passed",
            }
        )
        return RuntimeSimulationDecision(
            status="passed",
            action="allow",
            reason="strategy_simulation_passed",
            enforcement_mode=mode,
            trace=trace,
        )
    if mode == "block":
        trace.update(
            {
                "status": "blocked",
                "action": "block",
                "reason": "strategy_simulation_threshold_breach",
            }
        )
        return RuntimeSimulationDecision(
            status="blocked",
            action="block",
            reason="strategy_simulation_threshold_breach",
            enforcement_mode=mode,
            trace=trace,
        )
    if mode == "degrade":
        adjusted_quantity = _degraded_quantity(quantity, spec)
        adjusted_order_type = _degraded_order_type(order_type, estimate, spec)
        adjusted_limit_price = _degraded_limit_price(
            side=side,
            entry_price=entry_price,
            current_limit=limit_price,
            estimate=estimate,
            spec=spec,
        )
        if adjusted_quantity != quantity or adjusted_order_type != order_type or adjusted_limit_price != limit_price:
            trace["adjustment"] = {
                "quantity": adjusted_quantity,
                "orderType": adjusted_order_type,
                "limitPrice": adjusted_limit_price,
            }
            trace.update(
                {
                    "status": "degraded",
                    "action": "degrade",
                    "reason": "strategy_simulation_degraded",
                }
            )
            return RuntimeSimulationDecision(
                status="degraded",
                action="degrade",
                reason="strategy_simulation_degraded",
                enforcement_mode=mode,
                trace=trace,
                adjusted_quantity=adjusted_quantity,
                adjusted_order_type=adjusted_order_type,
                adjusted_limit_price=adjusted_limit_price,
            )
    trace.update(
        {
            "status": "warning",
            "action": "allow",
            "reason": "strategy_simulation_threshold_warning",
        }
    )
    return RuntimeSimulationDecision(
        status="warning",
        action="allow",
        reason="strategy_simulation_threshold_warning",
        enforcement_mode=mode,
        trace=trace,
    )


def _decision(
    *,
    status: str,
    action: str,
    reason: str,
    enforcement_mode: str,
    now: datetime,
    simulation_spec: Mapping[str, Any] | None,
    warnings: list[str] | None = None,
) -> RuntimeSimulationDecision:
    return RuntimeSimulationDecision(
        status=status,
        action=action,
        reason=reason,
        enforcement_mode=enforcement_mode,
        trace={
            "kind": "strategy_runtime_simulation",
            "traceId": f"srsim_{uuid4().hex[:16]}",
            "evaluatedAt": now.isoformat(),
            "enabled": bool(isinstance(simulation_spec, Mapping) and simulation_spec.get("enabled")),
            "status": status,
            "action": action,
            "reason": reason,
            "warnings": list(warnings or []),
        },
    )


def _trace(
    *,
    now: datetime,
    simulation_spec: Mapping[str, Any],
    mode: str,
    order: Mapping[str, Any],
    estimate: AssetExecutionEstimate,
    breaches: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "kind": "strategy_runtime_simulation",
        "traceId": f"srsim_{uuid4().hex[:16]}",
        "evaluatedAt": now.isoformat(),
        "enabled": True,
        "enforcementMode": mode,
        "order": dict(order),
        "estimate": {
            "summary": dict(estimate.summary),
            "recommendations": dict(estimate.recommendations),
            "diagnostics": dict(estimate.diagnostics),
        },
        "breaches": breaches,
        "source": {
            "simulationSpecSchemaVersion": simulation_spec.get("schemaVersion"),
        },
    }


def _threshold_breaches(
    estimate: AssetExecutionEstimate,
    thresholds: Mapping[str, Any],
) -> list[dict[str, Any]]:
    summary = estimate.summary
    checks = (
        ("maxPLoss", "p_loss", ">", _number(thresholds.get("maxPLoss") or thresholds.get("max_p_loss"))),
        ("minFillProbability", "fill_prob_30s", "<", _number(thresholds.get("minFillProbability") or thresholds.get("min_fill_probability"))),
        ("maxExpectedSlippage", "expected_slippage", ">", _number(thresholds.get("maxExpectedSlippage") or thresholds.get("max_expected_slippage"))),
    )
    breaches: list[dict[str, Any]] = []
    for threshold_name, metric_name, operator, limit in checks:
        if limit is None:
            continue
        value = _number(summary.get(metric_name))
        if value is None:
            continue
        breached = value > limit if operator == ">" else value < limit
        if breached:
            breaches.append(
                {
                    "threshold": threshold_name,
                    "metric": metric_name,
                    "operator": operator,
                    "limit": limit,
                    "value": value,
                }
            )
    return breaches


def _degraded_quantity(quantity: float, spec: Mapping[str, Any]) -> float:
    degrade = _mapping(spec.get("degrade") or spec.get("degradePolicy")) or {}
    multiplier = _number(degrade.get("quantityMultiplier") or degrade.get("quantity_multiplier"))
    max_quantity = _number(degrade.get("maxQuantity") or degrade.get("max_quantity"))
    adjusted = quantity
    if multiplier is not None:
        adjusted = max(0.0, adjusted * max(0.0, min(1.0, multiplier)))
    if max_quantity is not None:
        adjusted = min(adjusted, max_quantity)
    return round(adjusted, 8)


def _degraded_order_type(
    order_type: str,
    estimate: AssetExecutionEstimate,
    spec: Mapping[str, Any],
) -> str:
    degrade = _mapping(spec.get("degrade") or spec.get("degradePolicy")) or {}
    configured = degrade.get("orderType") or degrade.get("order_type")
    if isinstance(configured, str) and configured.strip():
        return configured.strip().upper()
    recommended = (
        _mapping(estimate.recommendations.get("suggested_exec_plan")) or {}
    ).get("order_type")
    if isinstance(recommended, str) and recommended.strip():
        return recommended.strip().upper()
    return str(order_type or "").upper()


def _degraded_limit_price(
    *,
    side: str,
    entry_price: float,
    current_limit: float | None,
    estimate: AssetExecutionEstimate,
    spec: Mapping[str, Any],
) -> float | None:
    order_type = _degraded_order_type("", estimate, spec)
    if order_type != "LIMIT":
        return None
    degrade = _mapping(spec.get("degrade") or spec.get("degradePolicy")) or {}
    tick_size = _number(degrade.get("tickSize") or degrade.get("tick_size")) or 0.25
    offset_ticks = _number(degrade.get("limitOffsetTicks") or degrade.get("limit_offset_ticks"))
    if offset_ticks is None:
        plan = _mapping(estimate.recommendations.get("suggested_exec_plan")) or {}
        offset_ticks = _number(plan.get("limit_offset_ticks")) or 0
    base = current_limit if current_limit is not None else entry_price
    direction = -1.0 if str(side).upper() == "BUY" else 1.0
    return round(base + direction * float(offset_ticks) * tick_size, 8)


def _mapping(value: Any) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _boolish(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on", "enabled"}
    return bool(value)


def _mode(value: Any) -> str:
    token = str(value or "shadow").strip().lower().replace("-", "_")
    if token in {"shadow", "dry_run", "dry_run_shadow"}:
        return "shadow"
    if token in {"advisory", "advise", "warn", "warning"}:
        return "advisory"
    if token in {"block", "blocking"}:
        return "block"
    if token in {"degrade", "degraded"}:
        return "degrade"
    return "shadow"


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _metadata_number(order: Mapping[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = order.get(key)
        result = _number(value)
        if result is not None:
            return result
    metadata = order.get("metadata")
    if isinstance(metadata, Mapping):
        for key in keys:
            result = _number(metadata.get(key))
            if result is not None:
                return result
    return None


def _price(*candidates: float | None) -> float | None:
    for candidate in candidates:
        value = _number(candidate)
        if value is not None and value > 0:
            return value
    return None
