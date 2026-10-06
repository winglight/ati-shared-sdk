"""Utilities for carrying workflow performance baselines across services."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Mapping


def _mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if hasattr(value, "model_dump"):
        dumped = value.model_dump(mode="json", by_alias=True)
        return dumped if isinstance(dumped, Mapping) else {}
    return {}


def _number(value: Any) -> float | int | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not (parsed == parsed):
        return None
    return int(parsed) if parsed.is_integer() else parsed


def _string(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _put_number(target: dict[str, Any], key: str, value: Any) -> None:
    parsed = _number(value)
    if parsed is not None:
        target[key] = parsed


def _nested(payload: Mapping[str, Any], *keys: str) -> Mapping[str, Any]:
    current: Any = payload
    for key in keys:
        current = _mapping(current).get(key)
    return _mapping(current)


def build_backtest_runtime_baseline_artifact(
    report: Any,
    *,
    run_id: str,
) -> dict[str, Any]:
    """Build a workflow runtime baseline artifact from a completed Studio backtest report."""

    payload = _mapping(report)
    workflow = _nested(payload, "workflow")
    window = _nested(payload, "window")
    universe = _nested(payload, "universe")
    execution = _nested(payload, "execution")
    trades = _nested(payload, "trades")
    request = _nested(payload, "request")
    request_execution = _nested(request, "execution")
    baseline: dict[str, Any] = {}
    _put_number(baseline, "tradeCount", trades.get("total"))
    _put_number(baseline, "signalFrequency", trades.get("tradesPerYear"))
    _put_number(baseline, "winRate", trades.get("winRate"))
    _put_number(baseline, "profitFactor", trades.get("profitFactor"))
    _put_number(baseline, "maxDrawdown", execution.get("maxDrawdown"))
    _put_number(baseline, "maxDrawdownPct", execution.get("maxDrawdownPct"))
    _put_number(baseline, "totalPnl", execution.get("totalPnl"))
    _put_number(baseline, "netPnl", execution.get("totalPnl"))
    _put_number(baseline, "assumedSlippage", execution.get("slippage"))
    _put_number(baseline, "commission", execution.get("commission"))
    if workflow.get("specHash"):
        baseline["specHash"] = workflow.get("specHash")
    return {
        "sourceType": "backtest",
        "sourceId": run_id,
        "workflowId": _string(workflow.get("workflowId")),
        "workflowVersion": workflow.get("workflowVersion"),
        "specHash": _string(workflow.get("specHash")),
        "generatedAt": _string(payload.get("generatedAt")) or datetime.now(UTC).isoformat(),
        "baseline": baseline,
        "summary": {
            "window": dict(window),
            "universe": dict(universe),
            "execution": {
                "initialCash": execution.get("initialCash"),
                "endingEquity": execution.get("endingEquity"),
                "totalReturn": execution.get("totalReturn"),
                "commissionModel": execution.get("commissionModel"),
                "slippageModel": request_execution.get("slippageModel"),
            },
            "trades": {
                "total": trades.get("total"),
                "winRate": trades.get("winRate"),
                "profitFactor": trades.get("profitFactor"),
            },
        },
    }


def build_simulation_runtime_baseline_artifact(
    report: Any,
    *,
    run_id: str,
) -> dict[str, Any]:
    """Build a workflow runtime baseline artifact from a completed Studio simulation report."""

    payload = _mapping(report)
    workflow = _nested(payload, "workflow")
    window = _nested(payload, "window")
    signal = _nested(payload, "signalDiagnostics")
    signal_metrics = _nested(signal, "metrics")
    order = _nested(payload, "orderDiagnostics")
    trades = _nested(payload, "tradeDiagnostics", "baseline")
    baseline: dict[str, Any] = {}
    # Replay signals include non-entry actions and unfilled candidates. Only
    # the persisted native trade ledger can establish closed trades/economics.
    _put_number(baseline, "tradeCount", trades.get("closedTrades"))
    _put_number(baseline, "totalPnl", trades.get("totalPnl"))
    _put_number(baseline, "netPnl", trades.get("totalPnl"))
    _put_number(baseline, "commission", trades.get("commission"))
    _put_number(baseline, "signalCount", signal_metrics.get("signalCount"))
    _put_number(baseline, "signalFrequency", signal_metrics.get("avgSignalsPerDay"))
    _put_number(baseline, "targetSignalFrequency", signal_metrics.get("targetSignalsPerDay"))
    _put_number(baseline, "trendFlipRate", signal_metrics.get("trendFlipRate"))
    _put_number(baseline, "assumedSlippage", order.get("avgExpectedSlippage"))
    _put_number(baseline, "orderEvents", order.get("orderEvents"))
    return {
        "sourceType": "simulation",
        "sourceId": run_id,
        "workflowId": _string(workflow.get("workflowId")),
        "workflowVersion": workflow.get("workflowVersion"),
        "generatedAt": _string(payload.get("generatedAt")) or datetime.now(UTC).isoformat(),
        "baseline": baseline,
        "summary": {
            "window": dict(window),
            "verdict": payload.get("verdict"),
            "confidenceScore": payload.get("confidenceScore"),
            "signalMetrics": dict(signal_metrics),
            "orderMetrics": dict(order),
            "tradeMetrics": dict(trades),
        },
    }


__all__ = [
    "build_backtest_runtime_baseline_artifact",
    "build_simulation_runtime_baseline_artifact",
]
