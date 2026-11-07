"""Exact object-array evaluation of finite, numeric, acyclic window columns.

Python scalar objects retain integer precision and Python arithmetic. This
restricted path has no reducers, user functions, coercion, parameters or state;
unknown syntax/values return to the scalar interpreter before committing rows.
"""
from __future__ import annotations

import ast
import operator

import numpy as np

_SCALARS = (type(None), bool, int, float)
_LITERALS = {"null": None, "None": None, "true": True, "True": True, "false": False, "False": False}
_COMPARISONS = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
                ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}


class _Unsupported(Exception):
    pass


def evaluate_numeric_windows(rows, program, start_index):
    if (len(rows) - start_index < 32 or len(rows) > 16384
            or len(program.outputs) > 256 or len(rows) * len(program.outputs) > 2_000_000
            or program.requires_full_history or program.prefix_outputs
            or any(type(name) is not str for row in rows for name in row)):
        return False
    size = len(rows)
    columns, pending = {}, {}
    names = set(program.outputs)

    def filled(value):
        result = np.empty(size, dtype=object)
        result.fill(value)
        return result

    def column(name):
        if name in _LITERALS:
            return filled(_LITERALS[name])
        if name in pending:
            return pending[name]
        if name not in columns:
            values = [row.get(name) for row in rows]
            if any(type(value) not in _SCALARS for value in values):
                raise _Unsupported
            columns[name] = np.array(values, dtype=object)
        return columns[name]

    def shifted(values, amount):
        if amount < 0:
            raise _Unsupported
        result = filled(None)
        if amount == 0:
            return values.copy()
        if amount < size:
            result[amount:] = values[:-amount]
        return result

    def evaluate(node):
        if isinstance(node, ast.Constant) and type(node.value) in _SCALARS:
            return filled(node.value)
        if isinstance(node, ast.Name) and node.id != "parameters":
            return column(node.id)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "shift" and len(node.args) == 2
                and isinstance(node.args[1], ast.Constant) and type(node.args[1].value) in (int, bool)):
            return shifted(evaluate(node.args[0]), int(node.args[1].value))
        if isinstance(node, ast.Subscript):
            part = node.slice
            if isinstance(part, ast.UnaryOp) and isinstance(part.op, ast.USub) and isinstance(part.operand, ast.Constant) and type(part.operand.value) is int:
                return shifted(evaluate(node.value), part.operand.value)
            if isinstance(part, ast.Constant) and type(part.value) is int and part.value == 0:
                return evaluate(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in (ast.Add, ast.Sub):
            left, right = evaluate(node.left), evaluate(node.right)
            valid = np.not_equal(left, None) & np.not_equal(right, None)
            result = filled(None)
            # Object arrays execute Python +/-, preserving arbitrary-size ints,
            # bool arithmetic, float rounding, infinities and signed zero.
            operation = operator.add if type(node.op) is ast.Add else operator.sub
            result[valid] = operation(left[valid], right[valid])
            return result
        if isinstance(node, ast.Compare) and all(type(op) in _COMPARISONS for op in node.ops):
            left = evaluate(node.left)
            passed = np.ones(size, dtype=bool)
            for op, expression in zip(node.ops, node.comparators, strict=True):
                right = evaluate(expression)
                comparable = (np.ones(size, dtype=bool) if type(op) in (ast.Eq, ast.NotEq)
                              else np.not_equal(left, None) & np.not_equal(right, None))
                selected = comparable & passed
                current = np.zeros(size, dtype=bool)
                current[selected] = _COMPARISONS[type(op)](left[selected], right[selected])
                passed &= current
                left = right
            return passed.astype(object)
        if isinstance(node, ast.BoolOp):
            # The admitted expressions are total on builtin numeric values;
            # still evaluate every operand, matching the DSL's eager BoolOp.
            values = [evaluate(value).astype(bool) for value in node.values]
            result = np.ones(size, dtype=bool) if isinstance(node.op, ast.And) else np.zeros(size, dtype=bool)
            for value in values:
                if isinstance(node.op, ast.And): result &= value
                else: result |= value
            return result.astype(object)
        if isinstance(node, ast.IfExp):
            condition = evaluate(node.test).astype(bool)
            yes, no = evaluate(node.body), evaluate(node.orelse)
            return np.where(condition, yes, no)
        raise _Unsupported

    try:
        # Include delayed output dependencies too. Recursive windows retain
        # their scalar/checkpoint evaluator; no row-wise recurrence is reordered.
        waiting = dict(program.outputs)
        while waiting:
            ready = [name for name, expression in waiting.items()
                     if not (expression.names & set(waiting))]
            if not ready:
                return False
            for name in ready:
                values = evaluate(waiting.pop(name).tree.body)
                if start_index:
                    values[:start_index] = column(name)[:start_index]
                pending[name] = values
    except (_Unsupported, TypeError, ValueError, OverflowError):
        return False
    # Scalar list conversion preserves Python bool/int/float/None checkpoint
    # types. Only newly admitted rows are written; retained history is immutable.
    for name in program.outputs:
        for index, value in enumerate(pending[name][start_index:].tolist(), start_index):
            rows[index][name] = value
    return True
