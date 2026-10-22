"""Prove a finite raw-row suffix for pure clock/boolean formula plans.

This is deliberately narrower than general computation replay. It admits no
numeric arithmetic, recursive indicators, session aggregates, external inputs,
row indices or custom operators. The ordinary source is still read and checked;
only observations which cannot affect retained outputs need not be recomputed.
"""

from __future__ import annotations

import ast

from .computation_contracts import CompiledComputationPlan


def finite_clock_formula_history(plan: CompiledComputationPlan) -> int | None:
    """Return the exact maximum raw-row dependency, or decline the shortcut.

    Dependencies compose across feature aliases (including lags on derived values).
    Null clock/lag values retain the scalar DSL's false-comparison behavior. Strings
    are normalized by the existing executor, never parsed or reformatted here.
    """
    if plan.source_version != "indicator_pack.v3" or not plan.computations:
        return None
    aliases: dict[str, tuple[str, int]] = {}
    for computation in plan.computations:
        if (
            computation.kind != "formula"
            or computation.formula_tree is None
            or computation.implementation_name != "feature_formula"
            or computation.implementation_version != "2.0.0"
            or computation.condition.condition_type != "always"
            or computation.required_history.has_calendar_windows
        ):
            return None
        names = {"time": ("string", 0), "timestamp": ("string", 0), **aliases}
        for name, source in computation.inputs.items():
            if source.value_type != "series" or len(source.refs) != 1:
                return None
            ref = source.refs[0]
            if ref in {"bar.time", "bar.timestamp"}:
                names[f"__input_{name}"] = ("string", 0)
            elif ref.startswith("feature.") and ref[8:] in aliases:
                names[f"__input_{name}"] = aliases[ref[8:]]
            else:
                return None

        def prove(node):
            if isinstance(node, ast.Expression):
                return prove(node.body)
            if isinstance(node, ast.Constant):
                kind = {str: "string", bool: "bool", type(None): "null"}.get(type(node.value))
                return (kind, 0) if kind else None
            if isinstance(node, ast.Name):
                return names.get(node.id)
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and node.value.id == "bar"
                and node.attr in {"time", "timestamp"}
            ):
                return "string", 0
            if isinstance(node, ast.Subscript):
                lag = node.slice
                if (
                    not isinstance(lag, ast.UnaryOp)
                    or not isinstance(lag.op, ast.USub)
                    or not isinstance(lag.operand, ast.Constant)
                    or type(lag.operand.value) is not int
                    or not 1 <= lag.operand.value <= 64
                ):
                    return None
                source = prove(node.value)
                return (source[0], source[1] + lag.operand.value) if source else None
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
                source = prove(node.operand)
                return ("bool", source[1]) if source else None
            if isinstance(node, ast.BoolOp) and isinstance(node.op, (ast.And, ast.Or)):
                children = [prove(child) for child in node.values]
                if children and all(child is not None for child in children):
                    return "bool", max(child[1] for child in children)
                return None
            if isinstance(node, ast.Compare) and len(node.ops) == len(node.comparators):
                children = [prove(child) for child in (node.left, *node.comparators)]
                if not all(child is not None for child in children):
                    return None
                for op, left, right in zip(node.ops, children, children[1:]):
                    if isinstance(op, (ast.Eq, ast.NotEq)):
                        continue
                    if not isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) or {
                        left[0],
                        right[0],
                    } - {"string", "null"}:
                        return None
                return "bool", max(child[1] for child in children)
            return None

        result = prove(computation.formula_tree)
        if result is None or result[1] > 64:
            return None
        for alias in computation.outputs.values():
            aliases[alias] = result
    return max(history for _, history in aliases.values()) if aliases else None
