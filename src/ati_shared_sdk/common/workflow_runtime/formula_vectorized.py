"""Conservative, exact-semantics batching for stateless formula expressions.

This is an optional fast path, not a second formula language.  ``None`` means
that the caller must use ``evaluate_formula_expression`` for the entire feature.
Object-array ufuncs deliberately retain Python scalar arithmetic: converting to
float64 would change large integers, mixed-type handling, and rounding behavior.
Quality-aware, rolling, and session expressions remain on the scalar path.
"""

from __future__ import annotations

import ast
import math
import operator
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from functools import lru_cache
from typing import Any, Callable

import numpy as np


class _UnsupportedFormula(Exception):
    """The scalar evaluator owns this expression or its input types."""


_SCALAR_TYPES = frozenset({type(None), bool, int, float, str})
_BINARY_OPERATORS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_COMPARISON_OPERATORS = {
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
}
_FUNCTION_ARITIES = {
    "min": (1, None),
    "max": (1, None),
    "count_true": (1, None),
    "abs": (1, 1),
    "floor": (1, 1),
    "ceil": (1, 1),
    "clamp": (3, 3),
}


def _binary_ufunc(operation: Callable[[Any, Any], Any]) -> Any:
    def apply(left: Any, right: Any) -> Any:
        if left is None or right is None:
            return None
        try:
            return operation(left, right)
        except (TypeError, ZeroDivisionError):
            # This exception policy is intentionally identical to the scalar DSL.
            return None

    return np.frompyfunc(apply, 2, 1)


def _comparison_ufunc(operation: Callable[[Any, Any], Any]) -> Any:
    def apply(left: Any, right: Any) -> bool:
        return False if left is None or right is None else operation(left, right)

    return np.frompyfunc(apply, 2, 1)


_BINARY_UFUNCS = {kind: _binary_ufunc(op) for kind, op in _BINARY_OPERATORS.items()}
_COMPARISON_UFUNCS = {kind: _comparison_ufunc(op) for kind, op in _COMPARISON_OPERATORS.items()}
_IS_NULL_UFUNC = np.frompyfunc(lambda value: value is None, 1, 1)
_NOT_UFUNC = np.frompyfunc(lambda value: not bool(value), 1, 1)
_NEGATIVE_UFUNC = np.frompyfunc(lambda value: None if value is None else -value, 1, 1)


@lru_cache(maxsize=128)
def _function_ufunc(name: str, arity: int) -> Any:
    def apply(*values: Any) -> Any:
        if any(value is None for value in values):
            return None
        if name == "min":
            return min(values)
        if name == "max":
            return max(values)
        if name == "count_true":
            return sum(1 for value in values if value is True)
        if name == "abs":
            return abs(values[0])
        if name == "clamp":
            return min(max(values[0], values[1]), values[2])
        try:
            return math.floor(values[0]) if name == "floor" else math.ceil(values[0])
        except (TypeError, ValueError, OverflowError):
            return None

    # NumPy caps ufunc operand counts.  Larger valid calls fall back to scalar.
    return np.frompyfunc(apply, arity, 1)


def _string_lookup(node: ast.AST) -> tuple[str | None, Any, dict[str, Any]]:
    """Fold finite string predicates, not arbitrary formulas or source values.

    Calendar formulas often encode thousands of exact timestamps as equality
    predicates and integer-weighted counts. Their only varying input is one
    string: every unlisted value (including null) has the same result. Retain
    the original AST/fingerprint, eager boolean semantics, integer arithmetic,
    duplicate-key contributions and count_true's strict boolean identity.
    No numeric coercion, date parsing, calendar inference or eval is involved.
    """
    from .formula_feature_engine import _source_name

    if isinstance(node, ast.Expression):
        return _string_lookup(node.body)
    if isinstance(node, ast.Constant) and type(node.value) in (bool, int):
        return None, node.value, {}
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
        left, right = node.left, node.comparators[0]
        if isinstance(left, ast.Constant):
            left, right = right, left
        if isinstance(left, (ast.Name, ast.Attribute)) and isinstance(right, ast.Constant) and type(right.value) is str:
            name = _source_name(left)
            if name is not None:
                return name, False, {right.value: True}
        raise _UnsupportedFormula
    if isinstance(node, ast.BoolOp):
        children = node.values
        def operation(values):
            return all(bool(value) for value in values) if isinstance(node.op, ast.And) else any(bool(value) for value in values)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult)):
        children = [node.left, node.right]
        binary = _BINARY_OPERATORS[type(node.op)]
        def operation(values):
            return binary(*values)
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "count_true":
        children = node.args
        def operation(values):
            return sum(value is True for value in values)
    else:
        raise _UnsupportedFormula
    parts = [_string_lookup(child) for child in children]
    names = {name for name, _, _ in parts if name is not None}
    if len(names) > 1:
        raise _UnsupportedFormula
    default = operation([value for _, value, _ in parts])
    keys = {key for _, _, mapping in parts for key in mapping}
    mapped = {key: operation([mapping.get(key, value) for _, value, mapping in parts]) for key in keys}
    return next(iter(names), None), default, mapped


def _string_intervals(node: ast.AST) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Recognize pure same-source unions of lexical half-open string ranges.

    Keep the canonical AST and its fingerprint. This is not date parsing or a
    calendar cache: only exact built-in string comparisons can use the lookup.
    Calls, lagged inputs, mixed sources and other comparison operators fall back.
    """
    from .formula_feature_engine import _source_name

    if isinstance(node, ast.Expression):
        node = node.body
    terms = node.values if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or) else [node]
    name = None
    intervals = []
    for term in terms:
        if (
            not isinstance(term, ast.BoolOp)
            or not isinstance(term.op, ast.And)
            or len(term.values) != 2
        ):
            raise _UnsupportedFormula
        bounds = {}
        for comparison in term.values:
            if not isinstance(comparison, ast.Compare) or len(comparison.ops) != 1:
                raise _UnsupportedFormula
            kind = type(comparison.ops[0])
            if kind not in (ast.GtE, ast.Lt) or kind in bounds or len(comparison.comparators) != 1:
                raise _UnsupportedFormula
            left, right = comparison.left, comparison.comparators[0]
            if (
                not isinstance(left, (ast.Name, ast.Attribute))
                or not isinstance(right, ast.Constant)
                or type(right.value) is not str
            ):
                raise _UnsupportedFormula
            source_name = _source_name(left)
            if source_name is None or (name is not None and source_name != name):
                raise _UnsupportedFormula
            name = source_name
            bounds[kind] = right.value
        lower, upper = bounds[ast.GtE], bounds[ast.Lt]
        if lower < upper:
            intervals.append((lower, upper))
    if name is None:
        raise _UnsupportedFormula
    merged = []
    for lower, upper in sorted(intervals):
        if merged and lower <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], upper))
        else:
            merged.append((lower, upper))
    return name, tuple(lower for lower, _ in merged), tuple(upper for _, upper in merged)


def try_evaluate_formula_vectorized(
    tree: ast.Expression,
    series: Mapping[str, Sequence[Any]],
    row_count: int,
) -> list[Any] | None:
    """Evaluate a validated, stateless AST for all rows, or request fallback.

    ``series`` must contain the full aligned input series, including aliased
    computation inputs; missing positions within a present series are null.
    Only exact built-in scalar values are batched, so overloaded operators,
    NumPy scalar promotion and custom truthiness cannot change semantics or
    create side effects before fallback.  Callers must not use this path when
    quality diagnostics or inherited safe-log evidence are required.

    Python arithmetic exceptions not swallowed by the reference evaluator cause
    fallback rather than being hidden or converted into a new result.  The
    scalar caller then retains its established exception and row ordering.
    """
    # Import lazily: formula_feature_engine can import this fast path safely.
    from .formula_feature_engine import _RAW_BAR_FIELDS, _history_offset, _is_null_literal, _source_name

    if not isinstance(tree, ast.Expression) or type(row_count) is not int or row_count < 0:
        return None
    if row_count == 0:
        return []

    def validate(node: ast.AST) -> None:
        if isinstance(node, ast.Expression):
            validate(node.body)
        elif isinstance(node, ast.Constant):
            if type(node.value) not in _SCALAR_TYPES:
                raise _UnsupportedFormula
        elif isinstance(node, ast.Name):
            pass
        elif isinstance(node, ast.Attribute):
            if _source_name(node) not in _RAW_BAR_FIELDS:
                raise _UnsupportedFormula
        elif isinstance(node, ast.Subscript):
            if _history_offset(node.slice) is None:
                raise _UnsupportedFormula
            validate(node.value)
        elif isinstance(node, ast.BinOp):
            if type(node.op) not in _BINARY_UFUNCS:
                raise _UnsupportedFormula
            validate(node.left)
            validate(node.right)
        elif isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.UAdd, ast.USub, ast.Not)):
                raise _UnsupportedFormula
            validate(node.operand)
        elif isinstance(node, ast.BoolOp):
            if not isinstance(node.op, (ast.And, ast.Or)) or not node.values:
                raise _UnsupportedFormula
            for value in node.values:
                validate(value)
        elif isinstance(node, ast.Compare):
            if len(node.ops) != len(node.comparators) or not node.ops:
                raise _UnsupportedFormula
            if any(type(op) not in _COMPARISON_UFUNCS for op in node.ops):
                raise _UnsupportedFormula
            validate(node.left)
            for value in node.comparators:
                validate(value)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            arity = _FUNCTION_ARITIES.get(node.func.id)
            if arity is None or node.keywords:
                raise _UnsupportedFormula
            minimum, maximum = arity
            if len(node.args) < minimum or (maximum is not None and len(node.args) > maximum):
                raise _UnsupportedFormula
            for value in node.args:
                validate(value)
        else:
            raise _UnsupportedFormula

    source_arrays: dict[str, np.ndarray] = {}
    shifted_arrays: dict[tuple[str, int], np.ndarray] = {}

    def filled(value: Any, count: int) -> np.ndarray:
        result = np.empty(count, dtype=object)
        result.fill(value)
        return result

    def source(name: str, offset: int, positions: np.ndarray) -> np.ndarray:
        key = (name, offset)
        if key not in shifted_arrays:
            if name not in source_arrays:
                if name == "null" and name not in series:
                    source_arrays[name] = filled(None, row_count)
                else:
                    if name not in series:
                        raise _UnsupportedFormula
                    items = series[name]
                    # Avoid executing user-defined sequence behavior speculatively.
                    if type(items) not in (list, tuple, np.ndarray):
                        raise _UnsupportedFormula
                    if isinstance(items, np.ndarray) and items.ndim != 1:
                        raise _UnsupportedFormula
                    retained = items[:row_count]
                    if any(type(value) not in _SCALAR_TYPES for value in retained):
                        raise _UnsupportedFormula
                    values = filled(None, row_count)
                    values[:len(retained)] = retained
                    source_arrays[name] = values
            values = source_arrays[name]
            if offset:
                shifted = filled(None, row_count)
                if offset < row_count:
                    shifted[offset:] = values[:row_count - offset]
                shifted_arrays[key] = shifted
            else:
                shifted_arrays[key] = values
        return shifted_arrays[key][positions]

    def evaluate(node: ast.AST, positions: np.ndarray, offset: int = 0) -> np.ndarray:
        if isinstance(node, ast.Expression):
            return evaluate(node.body, positions, offset)
        if isinstance(node, ast.Constant):
            # A constant remains constant even at a negative historical index.
            return filled(node.value, len(positions))
        if isinstance(node, (ast.Name, ast.Attribute)):
            return source(_source_name(node), offset, positions)
        if isinstance(node, ast.Subscript):
            return evaluate(node.value, positions, offset + _history_offset(node.slice))
        if isinstance(node, ast.BinOp):
            left = evaluate(node.left, positions, offset)
            right = evaluate(node.right, positions, offset)
            return _BINARY_UFUNCS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp):
            value = evaluate(node.operand, positions, offset)
            if isinstance(node.op, ast.Not):
                return _NOT_UFUNC(value)
            # Unary plus in the reference DSL is identity, even for strings/bools.
            return value if isinstance(node.op, ast.UAdd) else _NEGATIVE_UFUNC(value)
        if isinstance(node, ast.BoolOp):
            # DSL boolean operands are eager, unlike Python's and/or expressions.
            operands = [evaluate(value, positions, offset) for value in node.values]
            result = operands[0].astype(bool)
            for operand in operands[1:]:
                if isinstance(node.op, ast.And):
                    result = np.logical_and(result, operand.astype(bool))
                else:
                    result = np.logical_or(result, operand.astype(bool))
            return result.astype(object)
        if isinstance(node, ast.Compare):
            # Chained comparisons short-circuit per row.  Do not evaluate later
            # operands on a row already rejected by a comparison or a null.
            result = np.ones(len(positions), dtype=bool)
            active = np.arange(len(positions))
            left = evaluate(node.left, positions, offset)
            null_bound = "null" in series
            for op, comparator in zip(node.ops, node.comparators, strict=True):
                if not len(active):
                    break
                right = evaluate(comparator, positions[active], offset)
                presence_test = len(node.ops) == 1 and isinstance(op, (ast.Eq, ast.NotEq))
                if presence_test and _is_null_literal(comparator, null_bound=null_bound):
                    matched = _IS_NULL_UFUNC(left).astype(bool) == isinstance(op, ast.Eq)
                elif presence_test and _is_null_literal(node.left, null_bound=null_bound):
                    matched = _IS_NULL_UFUNC(right).astype(bool) == isinstance(op, ast.Eq)
                else:
                    matched = _COMPARISON_UFUNCS[type(op)](left, right).astype(bool)
                result[active] = matched
                active = active[matched]
                left = right[matched]
            return result.astype(object)
        if isinstance(node, ast.Call):
            arguments = [evaluate(value, positions, offset) for value in node.args]
            return _function_ufunc(node.func.id, len(arguments))(*arguments)
        raise _UnsupportedFormula

    try:
        validate(tree)
        try:
            name, starts, ends = _string_intervals(tree)
        except _UnsupportedFormula:
            pass
        else:
            values = source(name, 0, np.arange(row_count))
            if any(value is not None and type(value) is not str for value in values):
                raise _UnsupportedFormula

            def contains(value: str | None) -> bool:
                if value is None:
                    return False
                index = bisect_right(starts, value) - 1
                return index >= 0 and value < ends[index]

            return [contains(value) for value in values]
        try:
            name, default, mapping = _string_lookup(tree)
        except _UnsupportedFormula:
            pass
        else:
            if name is not None:
                # source() verifies exact built-in scalar types before hashing;
                # custom equality/hash/truthiness must still use scalar fallback.
                values = source(name, 0, np.arange(row_count))
                return [mapping.get(value, default) for value in values]
        # Object ufuncs can report hardware float flags even though Python
        # arithmetic already produced the reference result (for example inf-inf).
        # Do not introduce NumPy warnings or global-seterr-dependent failures.
        with np.errstate(all="ignore"):
            return evaluate(tree, np.arange(row_count)).tolist()
    except (_UnsupportedFormula, ArithmeticError, TypeError, ValueError, KeyError, IndexError):
        return None


__all__ = ["try_evaluate_formula_vectorized"]
