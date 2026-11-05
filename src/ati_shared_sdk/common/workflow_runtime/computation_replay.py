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

_NATIVE_KERNELS = {"ema", "macd", "rsi", "sma", "atr", "session_vwap", "intraday_noise_area", "decimal_scale", "autocorrelation_common_mean_v1",
                   "variance_ratio_population_v1", "hurst_dfa1_returns_v1"}


def formula_replay_history(tree: ast.AST) -> int:
    """Include both the window and a lag on its result (mean(20)[-1])."""
    history = max((formula_replay_history(child) for child in ast.iter_child_nodes(tree)), default=0)
    if (isinstance(tree, ast.Call) and isinstance(tree.func, ast.Name)
            and tree.func.id in {"highest", "lowest", "rolling_mean"}
            and len(tree.args) == 2 and isinstance(tree.args[1], ast.Constant)):
        history += max(int(tree.args[1].value) - 1, 0)
    if (isinstance(tree, ast.Subscript) and isinstance(tree.slice, ast.UnaryOp)
            and isinstance(tree.slice.operand, ast.Constant)):
        history += int(tree.slice.operand.value)
    return history


def supports_computation_replay(plan: CompiledComputationPlan) -> bool:
    feature_input = plan.source_version == "computation_transform.v1"
    available_features: set[str] = set()
    for item in plan.computations:
        if item.condition.condition_type != "always":
            return False
        if item.kind == "indicator":
            if (item.implementation_name not in _NATIVE_KERNELS
                    or item.implementation_version != "1.0.0"
                    or any(not (ref.startswith("source." if feature_input else "bar.")
                                 or (feature_input and ref.startswith("feature.")
                                     and ref.split(".", 1)[1] in available_features))
                           for port in item.inputs.values() for ref in port.refs)):
                return False
            if item.implementation_name == "atr" and item.inputs["timestamp"].refs != ("bar.timestamp",):
                return False
        elif item.kind == "formula":
            if item.formula_tree is None:
                return False
            if item.required_history.has_calendar_windows or item.required_history.bar_warmup > 64:
                return False
            if feature_input:
                # Only current-row expressions over compiler-resolved inputs
                # and earlier computations are proven for feature transforms.
                syntax = (ast.Expression, ast.Constant, ast.Attribute, ast.Name, ast.Load,
                    ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.Add, ast.Sub,
                    ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow, ast.USub, ast.UAdd,
                    ast.Not, ast.And, ast.Or, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)
                if any(not isinstance(part, syntax) for part in ast.walk(item.formula_tree)):
                    return False
                available_features.update(item.outputs.values())
                continue
            # Fixed raw-bar windows use the executor's compiled history suffix.
            # Session aggregates, nested windows and dynamic history remain on
            # the ordinary batch path. Evaluation stays in the native AST engine.
            for part in ast.walk(item.formula_tree):
                if isinstance(part, ast.Call):
                    if isinstance(part.func, ast.Name) and part.func.id in {"min", "max", "abs", "round"}:
                        continue
                    if (not isinstance(part.func, ast.Name)
                            or part.func.id not in {"highest", "lowest", "rolling_mean"}
                            or len(part.args) != 2 or part.keywords
                            or not isinstance(part.args[1], ast.Constant)
                            or type(part.args[1].value) is not int
                            or not 1 <= part.args[1].value <= 64):
                        return False
                    source = part.args[0]
                    if not ((isinstance(source, ast.Name)
                             and source.id in {"open", "high", "low", "close", "volume"})
                            or (isinstance(source, ast.Attribute)
                                and isinstance(source.value, ast.Name) and source.value.id == "bar"
                                and source.attr in {"open", "high", "low", "close", "volume"})):
                        return False
                if isinstance(part, ast.Name) and part.id in {"barIndex", "index"}:
                    return False
                if isinstance(part, ast.Subscript):
                    value = part.slice
                    if not (isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.USub)
                            and isinstance(value.operand, ast.Constant)
                            and type(value.operand.value) is int and 1 <= value.operand.value <= 64):
                        return False
            if formula_replay_history(item.formula_tree) > 64:
                return False
        else:
            return False
        available_features.update(item.outputs.values())
    return True


def replay_timestamp(row: dict[str, Any]) -> datetime:
    value = row.get("timestamp") or row.get("time") or row.get("end")
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("computation_replay_timestamp_invalid")
    return stamp
