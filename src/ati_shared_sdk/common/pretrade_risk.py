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
    """Keep the existing Trading precedence: declared, fixed stop, ATR stop."""
    declared = _number((signal or {}).get("riskDistance"))
    if declared is not None and declared > 0:
        return declared
    fixed = _number(_risk_params(exit_engine_spec, "hard_stop.fixed_points").get("value"))
    if fixed is not None and fixed > 0:
        return fixed
    multiple = _number(_risk_params(exit_engine_spec, "hard_stop.atr_multiple").get("value"))
    observed = _number(atr)
    if observed is not None and observed > 0 and multiple is not None and multiple > 0:
        result = observed * multiple
        return result if math.isfinite(result) else None
    return None


def bind_pretrade_risk_rule(rule: Mapping[str, Any], *, scope: str,
                            exit_engine_spec: Any) -> Mapping[str, Any]:
    """Supply the existing EE ATR multiplier only when Risk has no override.

    This is the same binding formerly performed only in Risk's live adapter.
    Missing ATR or a missing EE stop still fails closed in the Risk evaluator.
    """
    kind = str(rule.get("type") or rule.get("ruleType") or "")
    params = rule.get("params") or rule.get("config") or {}
    if scope != "order" or kind != "max_risk_per_trade":
        return rule
    if any(params.get(key) is not None for key in ("atrMultiple", "atr_multiple")):
        return rule
    multiple = _number(_risk_params(exit_engine_spec, "hard_stop.atr_multiple").get("value"))
    if multiple is None:
        return rule
    return {**rule, "params": {**params, "atrMultiple": multiple}}
