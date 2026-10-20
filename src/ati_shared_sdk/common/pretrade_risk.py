"""Shared EE-to-entry-Risk binding used by live and historical adapters.

These helpers consume an already compiled EE spec and an observed causal ATR.
They never calculate indicators, change a configured rule, or invent a stop.
"""
from __future__ import annotations

import math
from typing import Any, Mapping

from .risk_ee_spec import resolve_ee_rule_semantic


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _risk_params(exit_engine_spec: Any, semantic: str) -> Mapping[str, Any]:
    if hasattr(exit_engine_spec, "model_dump"):
        exit_engine_spec = exit_engine_spec.model_dump(by_alias=True, mode="json")
    if not isinstance(exit_engine_spec, Mapping) or exit_engine_spec.get("enabled") is False:
        return {}
    strategy = exit_engine_spec.get("strategyEESpec") or {}
    layers = strategy.get("layers") or {}
    for rule in layers.get("risk", []):
        if rule.get("enabled") is False:
            continue
        params = rule.get("params") or {}
        if resolve_ee_rule_semantic(rule.get("type"), params) == semantic:
            return params
    return {}


def resolve_pretrade_risk_distance(signal: Mapping[str, Any] | None,
                                  exit_engine_spec: Any, atr: float | None) -> float | None:
    """Resolve planned entry risk; this does not guarantee a later fill price."""
    declared = _number((signal or {}).get("riskDistance"))
    if declared is not None and declared > 0:
        return declared
    fixed = _number(_risk_params(exit_engine_spec, "hard_stop.fixed_points").get("value"))
    if fixed is not None and fixed > 0:
        return fixed
    reference = _risk_params(exit_engine_spec, "hard_stop.reference_price")
    if reference:
        return reference_stop_distance(signal or {}, reference)
    multiple = _number(_risk_params(exit_engine_spec, "hard_stop.atr_multiple").get("value"))
    observed = _number(atr)
    if observed is not None and observed > 0 and multiple is not None and multiple > 0:
        result = observed * multiple
        return result if math.isfinite(result) else None
    return None


def reference_stop_distance(signal: Mapping[str, Any], params: Mapping[str, Any]) -> float | None:
    """Use the configured causal reference and signed side, never an ATR proxy.

    The EE convention is long reference minus the tick offset, short reference
    plus the offset. Missing, invalid or non-protective stops fail closed.
    """
    references = signal.get("referenceLevels")
    if not isinstance(references, Mapping):
        return None
    reference_name = str(params.get("reference") or "structureExtreme")
    reference = _number(references.get(reference_name))
    entry = next((_number(signal[key]) for key in ("entryPrice", "price", "close")
                  if signal.get(key) is not None), None)
    side = str(signal.get("side") or signal.get("action") or "").upper()
    tick_size = _number(params.get("tickSize", 0))
    offset_ticks = _number(params.get("offsetTicks", 0))
    if (reference is None or entry is None or tick_size is None or offset_ticks is None
            or tick_size < 0 or offset_ticks < 0 or (offset_ticks > 0 and tick_size <= 0)):
        return None
    offset = tick_size * offset_ticks
    if side in {"BUY", "LONG"}:
        distance = entry - (reference - offset)
    elif side in {"SELL", "SHORT"}:
        distance = (reference + offset) - entry
    else:
        return None
    return distance if math.isfinite(distance) and distance > 0 else None


def bind_pretrade_risk_rule(rule: Mapping[str, Any], *, scope: str,
                            exit_engine_spec: Any) -> Mapping[str, Any]:
    """Bind the compiled EE stop only when Risk has no explicit override.

    This is the same binding formerly performed only in Risk's live adapter.
    Missing ATR or a missing EE stop still fails closed in the Risk evaluator.
    """
    kind = str(rule.get("type") or rule.get("ruleType") or "")
    params = rule.get("params") or rule.get("config") or {}
    if scope != "order" or kind != "max_risk_per_trade":
        return rule
    if any(params.get(key) is not None for key in (
        "atrMultiple", "atr_multiple", "stopDistancePoints", "stop_distance_points", "stopPoints",
    )):
        return rule
    reference = _risk_params(exit_engine_spec, "hard_stop.reference_price")
    if reference:
        # Preserve the existing live adapter's fixed-before-reference planned
        # distance even when a compiled EE enables more than one hard stop.
        fixed = _number(_risk_params(exit_engine_spec, "hard_stop.fixed_points").get("value"))
        if fixed is not None and fixed > 0:
            return {**rule, "params": {**params, "stopDistancePoints": fixed}}
        return {**rule, "params": {**params, "eeReferenceStop": dict(reference)}}
    multiple = _number(_risk_params(exit_engine_spec, "hard_stop.atr_multiple").get("value"))
    if multiple is None:
        return rule
    return {**rule, "params": {**params, "atrMultiple": multiple}}
