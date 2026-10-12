"""Bounded, exact continuation for an explicitly supported native feature plan.

A session belongs to one immutable plan and ordered source. Recursive indicator
state lives in the original SDK kernels; formulas retain a bounded row suffix.
Unknown kernels or nonlocal formulas must keep their ordinary batch path.
"""
from __future__ import annotations

import ast
from datetime import datetime
from typing import Any

from .computation_contracts import CompiledComputationPlan

_NATIVE_KERNELS = {"ema", "atr", "autocorrelation_common_mean_v1",
                   "variance_ratio_population_v1", "hurst_dfa1_returns_v1"}


def supports_computation_replay(plan: CompiledComputationPlan) -> bool:
    for item in plan.computations:
        if item.condition.condition_type != "always":
            return False
        if item.kind == "indicator":
            if (item.implementation_name not in _NATIVE_KERNELS
                    or item.implementation_version != "1.0.0"
                    or any(not ref.startswith("bar.") for port in item.inputs.values() for ref in port.refs)):
                return False
            if item.implementation_name == "atr" and item.inputs["timestamp"].refs != ("bar.timestamp",):
                return False
        elif item.kind == "formula":
            if item.formula_tree is None:
                return False
            # No rolling/session aggregates, runtime variables, positive/future
            # offsets or dynamically sized history. The native AST evaluator is
            # still responsible for every formula value.
            for part in ast.walk(item.formula_tree):
                if isinstance(part, ast.Call):
                    return False
                if isinstance(part, ast.Name) and part.id in {"barIndex", "index"}:
                    return False
                if isinstance(part, ast.Subscript):
                    value = part.slice
                    if not (isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub)
                            and isinstance(value.operand, ast.Constant)
                            and type(value.operand.value) is int and 1 <= value.operand.value <= 64):
                        return False
        else:
            return False
    return True


def replay_timestamp(row: dict[str, Any]) -> datetime:
    value = row.get("timestamp") or row.get("time") or row.get("end")
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("computation_replay_timestamp_invalid")
    return stamp
