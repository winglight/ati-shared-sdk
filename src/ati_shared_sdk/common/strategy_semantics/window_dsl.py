"""Safe, causal expression and window DSL used by state-machine features."""

from __future__ import annotations

import ast
import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any


WINDOW_DSL_VERSION = "window_dsl.v4"
WINDOW_FUNCTIONS = frozenset(
    {
        "shift", "rolling_min", "rolling_max", "rolling_median", "rolling_sum",
        "rolling_count", "rolling_any", "rolling_all", "bars_since", "value_when",
        "cumulative_count", "min", "max", "abs", "round",
    }
)
_PREFIX_VALUE_ERRORS = {error.__name__: error for error in (
    TypeError, ValueError, IndexError, KeyError, OverflowError, ZeroDivisionError,
)}
_LITERALS = {"True": True, "False": False, "None": None,
             "true": True, "false": False, "null": None}


class WindowDslError(ValueError):
    def __init__(self, message: str, *, code: str, path: str) -> None:
        super().__init__(message)
        self.code = code
        self.path = path


@dataclass(frozen=True)
class CompiledExpression:
    source: str
    tree: ast.Expression
    names: frozenset[str]
    required_lookback: int


@dataclass(frozen=True)
class CompiledWindowProgram:
    outputs: Mapping[str, CompiledExpression]
    required_lookback: int
    output_lookbacks: Mapping[str, int] = field(default_factory=dict)
    requires_full_history: bool = False
    requires_unbounded_history: bool = False
    prefix_outputs: Mapping[str, ast.Call] = field(default_factory=dict)


_ALLOWED_NODES = (
    ast.Expression, ast.Constant, ast.Name, ast.Load, ast.Attribute, ast.Subscript,
    ast.UnaryOp, ast.USub, ast.UAdd, ast.Not, ast.BinOp, ast.Add, ast.Sub, ast.Mult,
    ast.Div, ast.FloorDiv, ast.Mod, ast.Pow, ast.BoolOp, ast.And, ast.Or, ast.Compare,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn, ast.Call,
    ast.List, ast.Tuple, ast.Dict, ast.IfExp,
)


def compile_expression(source: str, *, path: str = "expression") -> CompiledExpression:
    if not isinstance(source, str) or not source.strip():
        raise WindowDslError("Expression must be a non-empty string.", code="window_expression_invalid", path=path)
    try:
        tree = ast.parse(source.strip(), mode="eval")
    except SyntaxError as exc:
        raise WindowDslError(str(exc), code="window_expression_syntax", path=path) from exc
    names: set[str] = set()
    callees = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODES):
            raise WindowDslError(
                f"Unsupported expression syntax: {type(node).__name__}",
                code="window_expression_unsupported",
                path=path,
            )
        if isinstance(node, ast.Name) and id(node) not in callees:
            names.add(node.id)
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in WINDOW_FUNCTIONS:
                raise WindowDslError("Unregistered function.", code="window_function_unregistered", path=path)
            if node.func.id == "shift" and len(node.args) >= 2:
                amount = _literal_int(node.args[1], path)
                if amount < 0:
                    raise WindowDslError("Negative shift is forbidden.", code="window_future_reference", path=path)
            elif node.func.id.startswith("rolling_") and len(node.args) >= 2:
                window = _literal_int(node.args[1], path)
                if window < 1:
                    raise WindowDslError("Rolling window must be positive.", code="window_invalid_size", path=path)
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.UnaryOp) and isinstance(node.slice.op, ast.USub):
            _literal_int(node.slice.operand, path)
        elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, int):
            if node.slice.value > 0:
                raise WindowDslError("Future row references are forbidden.", code="window_future_reference", path=path)
    lookback = _required_lookback(tree.body, path)
    return CompiledExpression(source=source.strip(), tree=tree, names=frozenset(names), required_lookback=lookback)


def compile_window_program(windows: Mapping[str, Any]) -> CompiledWindowProgram:
    outputs: dict[str, CompiledExpression] = {}
    for name, raw in windows.items():
        expression = raw.get("expression") if isinstance(raw, Mapping) else raw
        outputs[str(name)] = compile_expression(str(expression), path=f"windows.{name}")
    references = {name: _temporal_references(expr.tree.body) for name, expr in outputs.items()}
    current = {name: {ref for ref, low, _ in refs if low == 0 and ref in outputs}
               for name, refs in references.items()}
    ordered: dict[str, CompiledExpression] = {}
    pending = set(outputs)
    while pending:
        ready = sorted(name for name in pending if not (current[name] & pending))
        if not ready:
            name = min(pending)
            raise WindowDslError(
                "Current-row window dependencies contain a cycle: " + ", ".join(sorted(pending)),
                code="window_dependency_cycle", path=f"windows.{name}",
            )
        for name in ready:
            ordered[name] = outputs[name]
            pending.remove(name)
    lookbacks: dict[str, int] = {}
    visiting: set[str] = set()
    recursive = False

    def history(name: str) -> int:
        nonlocal recursive
        if name in lookbacks:
            return lookbacks[name]
        if name in visiting:
            recursive = True
            return 0
        visiting.add(name)
        depth = outputs[name].required_lookback
        for ref, _, high in references[name]:
            if ref in outputs:
                depth = max(depth, high + history(ref))
        visiting.remove(name)
        lookbacks[name] = depth
        return depth

    for name in sorted(outputs):
        history(name)
    unbounded = any(expression_requires_unbounded_history(expr) for expr in outputs.values())
    # Only row-scoped, unconditional reducers can discard their raw prefix.
    # Dynamic occurrences, nested searches and historical cycles retain the
    # ordinary evaluator: their historical arguments cannot be summarized by
    # a fixed number of values without changing the language's semantics.
    prefix_outputs: dict[str, ast.Call] = {}
    available: set[str] = set()
    for name, expr in ordered.items():
        if expression_requires_unbounded_history(expr):
            call = expr.tree.body
            if (not isinstance(call, ast.Call)
                    or call.func.id not in {"bars_since", "value_when", "cumulative_count"}
                    or any(expression_requires_unbounded_history(
                        CompiledExpression("", ast.Expression(arg), frozenset(), 0)) for arg in call.args)
                    or (expr.names & set(outputs)) - available):
                prefix_outputs.clear()
                break
            if call.func.id == "value_when":
                try:
                    occurrence = _literal_int(call.args[2], "expression") if len(call.args) > 2 else 0
                except WindowDslError:
                    prefix_outputs.clear()
                    break
                if len(call.args) not in {2, 3} or not 0 <= occurrence <= 4096:
                    prefix_outputs.clear()
                    break
            elif len(call.args) != 1:
                prefix_outputs.clear()
                break
            prefix_outputs[name] = call
        available.add(name)
    if recursive:
        prefix_outputs.clear()
    return CompiledWindowProgram(
        outputs=ordered, required_lookback=max(lookbacks.values(), default=0),
        output_lookbacks=lookbacks, requires_full_history=recursive or unbounded,
        requires_unbounded_history=unbounded,
        prefix_outputs=prefix_outputs,
    )


def _temporal_references(node: ast.AST, low: int = 0, high: int = 0) -> list[tuple[str, int, int]]:
    """Value-name references with minimum and fixed syntactic row lags.

    Function callees are syntax, whereas identically named values remain data.
    Runtime literals and parameters take precedence over row/window columns.
    Prefix searches have no finite maximum lag: their separate unbounded-history
    flag controls retention, and these integers only account for fixed offsets.
    """
    if isinstance(node, ast.Name):
        return [] if node.id in {"parameters", "True", "False", "None", "true", "false", "null"} else [(node.id, low, high)]
    if isinstance(node, ast.Subscript):
        offset = _subscript_offset(node.slice)
        if offset is not None:
            return _temporal_references(node.value, low - offset, high - offset)
    if isinstance(node, ast.Call):
        name = node.func.id
        if name == "shift" and len(node.args) >= 2:
            lag = _literal_int(node.args[1], "expression")
            return _temporal_references(node.args[0], low + lag, high + lag)
        if name.startswith("rolling_") and len(node.args) >= 2:
            width = _literal_int(node.args[1], "expression")
            refs = _temporal_references(node.args[0], low, high + width - 1)
            for arg in node.args[2:]:
                refs.extend(_temporal_references(arg, low, high))
            return refs
        if name == "value_when" and len(node.args) >= 3:
            try:
                occurrence = _literal_int(node.args[2], "expression")
            except WindowDslError:
                occurrence = 0  # Dynamic occurrences may select the current row.
            if occurrence > 0:
                # Matching rows are distinct: the nth previous match is at
                # least n rows old, but sparse matches can be arbitrarily old.
                refs = _temporal_references(node.args[0], low, high)
                refs.extend(_temporal_references(node.args[1], low + occurrence, high + occurrence))
                for arg in node.args[2:]:
                    refs.extend(_temporal_references(arg, low, high))
                return refs
        return [ref for arg in node.args for ref in _temporal_references(arg, low, high)]
    return [ref for child in ast.iter_child_nodes(node) for ref in _temporal_references(child, low, high)]


def expression_requires_unbounded_history(expression: CompiledExpression) -> bool:
    """Whether exact evaluation can inspect an arbitrarily old input row.

    This is separate from recursive initialization: a fixed-lag recurrence can
    continue from a bounded evaluated checkpoint, while prefix searches cannot
    reconstruct missing matches from a fixed-length tail.
    """
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in {"value_when", "bars_since", "cumulative_count"}
        for node in ast.walk(expression.tree)
    )


def expression_required_lookback(
    expression: CompiledExpression, program: CompiledWindowProgram, *,
    excluded_names: Sequence[str] = (),
) -> int:
    """Finite history component; unbounded searches additionally need the full prefix."""
    excluded = set(excluded_names)
    return max([expression.required_lookback, *(
        high + program.output_lookbacks[name]
        for name, _, high in _temporal_references(expression.tree.body)
        if name in program.output_lookbacks and name not in excluded
    )])


def evaluate_window_program(
    rows: Sequence[Mapping[str, Any]], program: CompiledWindowProgram, *, parameters: Mapping[str, Any] | None = None,
    start_index: int = 0,
    prefix_states: dict[str, Any] | None = None,
    prior_count: int = 0,
    enable_prefix_replay: bool = True,
    _prepared_evaluators: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    # A versioned state-machine checkpoint carries already evaluated window
    # history. Re-evaluating that prefix would reset causal recurrences.
    if not 0 <= start_index <= len(rows):
        raise ValueError("Window start_index is outside the supplied rows.")
    result = [dict(row) for row in rows]
    if program.outputs:
        from .window_numeric_batch import evaluate_numeric_windows
        if evaluate_numeric_windows(result, program, start_index):
            return result
    # A standalone batch gets the same reducers as the checkpoint path. A
    # caller supplying cached rows without accumulator state keeps the legacy
    # scan rather than silently starting the accumulator at a truncated tail.
    use_prefix = bool(program.prefix_outputs) and enable_prefix_replay and (
        prefix_states is not None or start_index == 0)
    states = prefix_states if prefix_states is not None else {}
    extra = {"parameters": dict(parameters or {})}
    # Resolve AST dispatch once for a batch, rather than for every expression
    # on every bar. Plans are call-local: public ASTs remain mutable, and no
    # executable closures or row values enter serialized checkpoints.
    evaluators = _prepared_evaluators if _prepared_evaluators is not None else ({name: _prepare_scalar_expression(expression.tree.body)
                   for name, expression in program.outputs.items()}
                  if len(result) - start_index >= 32 else {})
    for index in range(start_index, len(result)):
        for name, expression in program.outputs.items():
            if use_prefix and name in program.prefix_outputs:
                call = program.prefix_outputs[name]
                state = states.setdefault(name, {"count": 0, "lastMatch": None, "values": []})
                position = prior_count + index - start_index
                if bool(_eval(call.args[0], result, index, extra)):
                    state["count"] += 1
                    state["lastMatch"] = position
                    if call.func.id == "value_when":
                        occurrence = _literal_int(call.args[2], "expression") if len(call.args) > 2 else 0
                        # The legacy search evaluates only the selected match.
                        # Defer an older match's error until it is selected too;
                        # an invalid current value may never be selected at all.
                        try:
                            matched = {"value": _eval(call.args[1], result, index, extra)}
                        except tuple(_PREFIX_VALUE_ERRORS.values()) as error:
                            matched = {"error": type(error).__name__, "args": error.args}
                        state["values"].append(matched)
                        del state["values"][:max(0, len(state["values"]) - occurrence - 1)]
                if call.func.id == "bars_since":
                    value = None if state["lastMatch"] is None else position - state["lastMatch"]
                elif call.func.id == "cumulative_count":
                    value = state["count"]
                else:
                    occurrence = _literal_int(call.args[2], "expression") if len(call.args) > 2 else 0
                    matched = state["values"][-1 - occurrence] if len(state["values"]) > occurrence else {"value": None}
                    if "error" in matched:
                        raise _PREFIX_VALUE_ERRORS[matched["error"]](*matched["args"])
                    value = matched["value"]
                result[index][name] = value
            else:
                evaluator = evaluators.get(name)
                result[index][name] = (evaluator(result, index, extra) if evaluator is not None
                                      else evaluate_expression(expression, result, index, extra=extra))
    return result


def evaluate_expression(
    expression: CompiledExpression | str,
    rows: Sequence[Mapping[str, Any]],
    index: int,
    *,
    extra: Mapping[str, Any] | None = None,
) -> Any:
    compiled = expression if isinstance(expression, CompiledExpression) else compile_expression(expression)
    return _eval(compiled.tree.body, rows, index, dict(extra or {}))


def coerce_expression_number(value: Any) -> Any:
    """Convert a serialized finite number to the DSL's native numeric type.

    Feature contracts may preserve Decimal values as JSON strings.  Coercion is
    deliberately operation-scoped: categorical strings remain strings unless a
    numeric expression consumes them.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if type(value) is str:
        text = value.strip()
        # Canonical ISO date/time strings cannot be finite float literals:
        # two internal minus signs are outside Python's float grammar. Avoid
        # repeatedly raising ValueError for every calendar comparison.
        if not text or len(text) >= 10 and text[4] == '-' and text[7] == '-':
            return value
        try:
            parsed = float(text)
        except ValueError:
            return value
        return parsed if math.isfinite(parsed) else value
    if not isinstance(value, str) or not value.strip():
        return value
    try:
        parsed = float(value.strip())
    except ValueError:
        return value
    return parsed if math.isfinite(parsed) else value


def _numeric_operands(left: Any, right: Any) -> tuple[Any, Any]:
    if type(left) in (int, float) and type(right) in (int, float):
        return left, right
    normalized_left = coerce_expression_number(left)
    normalized_right = coerce_expression_number(right)
    left_is_number = isinstance(normalized_left, (int, float)) and not isinstance(normalized_left, bool)
    right_is_number = isinstance(normalized_right, (int, float)) and not isinstance(normalized_right, bool)
    if left_is_number and right_is_number:
        return normalized_left, normalized_right
    return left, right


def _binary_value(operator: ast.AST, left: Any, right: Any) -> Any:
    if left is None or right is None:
        return None
    left, right = _numeric_operands(left, right)
    try:
        if isinstance(operator, ast.Add): return left + right
        if isinstance(operator, ast.Sub): return left - right
        if isinstance(operator, ast.Mult): return left * right
        if isinstance(operator, ast.Div): return left / right
        if isinstance(operator, ast.FloorDiv): return left // right
        if isinstance(operator, ast.Mod): return left % right
        if isinstance(operator, ast.Pow): return left ** right
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    raise KeyError(type(operator))


def _comparison_value(operator: ast.AST, left: Any, right: Any) -> bool:
    comparison_left, comparison_right = _numeric_operands(left, right)
    if isinstance(operator, ast.Eq): return comparison_left == comparison_right
    if isinstance(operator, ast.NotEq): return comparison_left != comparison_right
    if left is None or right is None: return False
    if isinstance(operator, ast.Lt): return comparison_left < comparison_right
    if isinstance(operator, ast.LtE): return comparison_left <= comparison_right
    if isinstance(operator, ast.Gt): return comparison_left > comparison_right
    if isinstance(operator, ast.GtE): return comparison_left >= comparison_right
    if isinstance(operator, ast.In): return left in right
    return left not in right


def _prepare_scalar_expression(node: ast.AST):
    """Bind validated scalar syntax without Python eval/code generation.

    Window/search reducers and uncommon syntax keep the canonical interpreter.
    In particular BoolOp remains eager, while IfExp and chained comparisons
    preserve their original evaluation/error order.
    """
    if isinstance(node, ast.Constant):
        value = node.value
        return lambda rows, index, extra: value
    if isinstance(node, ast.Name):
        name = node.id
        if name in _LITERALS:
            value = _LITERALS[name]
            return lambda rows, index, extra: value
        def lookup(rows, index, extra):
            row = rows[index] if 0 <= index < len(rows) else {}
            return extra.get(name, row.get(name))
        return lookup
    if isinstance(node, ast.Attribute):
        value, name = _prepare_scalar_expression(node.value), node.attr
        def attribute(rows, index, extra):
            base = value(rows, index, extra)
            return base.get(name) if isinstance(base, Mapping) else None
        return attribute
    if isinstance(node, ast.Subscript):
        offset = _subscript_offset(node.slice)
        if offset is not None:
            value = _prepare_scalar_expression(node.value)
            return lambda rows, index, extra: (None if index + offset < 0
                                               else value(rows, index + offset, extra))
    if isinstance(node, ast.UnaryOp) and _eval is _CANONICAL_SCALAR_EVAL:
        operand = _prepare_scalar_expression(node.operand)
        is_not, is_negative = isinstance(node.op, ast.Not), isinstance(node.op, ast.USub)
        def unary(rows, index, extra):
            value = operand(rows, index, extra)
            if is_not:
                return not bool(value)
            if value is None:
                return None
            value = coerce_expression_number(value)
            return -value if is_negative else +value
        return unary
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in {"min", "max", "abs", "round"}
            and _eval is _CANONICAL_SCALAR_EVAL and _eval_call is _CANONICAL_SCALAR_CALL):
        arguments = tuple(_prepare_scalar_expression(argument) for argument in node.args)
        name = node.func.id
        def scalar_call(rows, index, extra):
            args = [argument(rows, index, extra) for argument in arguments]
            if any(argument is None for argument in args):
                return None
            args = [coerce_expression_number(argument) for argument in args]
            return {"min": min, "max": max, "abs": abs, "round": round}[name](*args)
        return scalar_call
    if (isinstance(node, ast.Call) and node.func.id == "shift" and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, int)):
        value, amount = _prepare_scalar_expression(node.args[0]), int(node.args[1].value)
        if isinstance(node.args[0], ast.Name) and node.args[0].id not in _LITERALS:
            name = node.args[0].id
            def shifted_name(rows, index, extra):
                target = index - amount
                if target < 0:
                    return None
                row = rows[target] if target < len(rows) else {}
                return extra.get(name, row.get(name))
            return shifted_name
        return lambda rows, index, extra: (None if index - amount < 0
                                           else value(rows, index - amount, extra))
    if isinstance(node, ast.BinOp):
        left, right = _prepare_scalar_expression(node.left), _prepare_scalar_expression(node.right)
        operator = node.op
        return lambda rows, index, extra: _binary_value(
            operator, left(rows, index, extra), right(rows, index, extra))
    if isinstance(node, ast.Compare):
        first = _prepare_scalar_expression(node.left)
        if (len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq))
                and ((isinstance(node.comparators[0], ast.Name)
                      and node.comparators[0].id in {"null", "None"})
                     or (isinstance(node.comparators[0], ast.Constant)
                         and node.comparators[0].value is None))):
            operator = node.ops[0]
            is_equal = isinstance(operator, ast.Eq)
            def compare_null(rows, index, extra):
                value = first(rows, index, extra)
                if type(value) in (type(None), bool, int, float, str):
                    return (value is None) if is_equal else (value is not None)
                return bool(_comparison_value(operator, value, None))
            return compare_null
        comparisons = tuple((op, _prepare_scalar_expression(value))
                            for op, value in zip(node.ops, node.comparators, strict=True))
        def compare(rows, index, extra):
            left = first(rows, index, extra)
            for operator, value in comparisons:
                right = value(rows, index, extra)
                if not _comparison_value(operator, left, right):
                    return False
                left = right
            return True
        return compare
    if isinstance(node, ast.BoolOp):
        values = tuple(_prepare_scalar_expression(value) for value in node.values)
        combine = all if isinstance(node.op, ast.And) else any
        def boolean(rows, index, extra):
            evaluated = [value(rows, index, extra) for value in values]
            return combine(bool(value) for value in evaluated)
        return boolean
    if isinstance(node, ast.IfExp):
        test, yes, no = (_prepare_scalar_expression(value) for value in (node.test, node.body, node.orelse))
        return lambda rows, index, extra: (yes if test(rows, index, extra) else no)(rows, index, extra)
    return lambda rows, index, extra: _eval(node, rows, index, extra)


def _eval(node: ast.AST, rows: Sequence[Mapping[str, Any]], index: int, extra: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Constant): return node.value
    if isinstance(node, ast.Name):
        if node.id in _LITERALS:
            return _LITERALS[node.id]
        row = rows[index] if 0 <= index < len(rows) else {}
        return extra.get(node.id, row.get(node.id))
    if isinstance(node, ast.Attribute):
        base = _eval(node.value, rows, index, extra)
        return base.get(node.attr) if isinstance(base, Mapping) else None
    if isinstance(node, ast.Subscript):
        offset = _subscript_offset(node.slice)
        if offset is not None:
            target = index + offset
            return None if target < 0 else _eval(node.value, rows, target, extra)
        base = _eval(node.value, rows, index, extra)
        key = _eval(node.slice, rows, index, extra)
        try: return base[key]
        except (KeyError, IndexError, TypeError): return None
    if isinstance(node, ast.UnaryOp):
        value = _eval(node.operand, rows, index, extra)
        if isinstance(node.op, ast.Not): return not bool(value)
        if value is None: return None
        value = coerce_expression_number(value)
        return -value if isinstance(node.op, ast.USub) else +value
    if isinstance(node, ast.BoolOp):
        values = [_eval(value, rows, index, extra) for value in node.values]
        return all(bool(v) for v in values) if isinstance(node.op, ast.And) else any(bool(v) for v in values)
    if isinstance(node, ast.BinOp):
        left, right = _eval(node.left, rows, index, extra), _eval(node.right, rows, index, extra)
        return _binary_value(node.op, left, right)
    if isinstance(node, ast.Compare):
        left = _eval(node.left, rows, index, extra)
        for operator, comparator in zip(node.ops, node.comparators, strict=True):
            right = _eval(comparator, rows, index, extra)
            if not _comparison_value(operator, left, right): return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return _eval(node.body if _eval(node.test, rows, index, extra) else node.orelse, rows, index, extra)
    if isinstance(node, (ast.List, ast.Tuple)):
        values = [_eval(item, rows, index, extra) for item in node.elts]
        return values if isinstance(node, ast.List) else tuple(values)
    if isinstance(node, ast.Dict):
        return {_eval(k, rows, index, extra): _eval(v, rows, index, extra) for k, v in zip(node.keys, node.values, strict=True)}
    if isinstance(node, ast.Call): return _eval_call(node, rows, index, extra)
    raise AssertionError(type(node).__name__)


def _eval_call(node: ast.Call, rows: Sequence[Mapping[str, Any]], index: int, extra: Mapping[str, Any]) -> Any:
    name = node.func.id  # validated by compiler
    if name in {"min", "max", "abs", "round"}:
        args = [_eval(arg, rows, index, extra) for arg in node.args]
        if any(arg is None for arg in args): return None
        args = [coerce_expression_number(arg) for arg in args]
        return {"min": min, "max": max, "abs": abs, "round": round}[name](*args)
    if name == "shift":
        amount = int(_eval(node.args[1], rows, index, extra))
        return None if index - amount < 0 else _eval(node.args[0], rows, index - amount, extra)
    if name.startswith("rolling_"):
        window = int(_eval(node.args[1], rows, index, extra))
        min_periods = int(_eval(node.args[2], rows, index, extra)) if len(node.args) > 2 else window
        values = [_eval(node.args[0], rows, cursor, extra) for cursor in range(max(0, index - window + 1), index + 1)]
        valid = [value for value in values if value is not None]
        if len(valid) < min_periods: return None
        if name == "rolling_count": return sum(bool(value) for value in valid)
        if name == "rolling_any": return any(bool(value) for value in valid)
        if name == "rolling_all": return all(bool(value) for value in valid)
        numeric = [coerce_expression_number(value) for value in valid]
        if name == "rolling_min": return min(numeric)
        if name == "rolling_max": return max(numeric)
        if name == "rolling_median": return statistics.median(numeric)
        if name == "rolling_sum": return sum(numeric)
    if name in {"bars_since", "value_when", "cumulative_count"}:
        matches = [cursor for cursor in range(index + 1) if bool(_eval(node.args[0], rows, cursor, extra))]
        if name == "bars_since": return None if not matches else index - matches[-1]
        if name == "cumulative_count": return len(matches)
        occurrence = int(_eval(node.args[2], rows, index, extra)) if len(node.args) > 2 else 0
        if occurrence < 0 or len(matches) <= occurrence: return None
        return _eval(node.args[1], rows, matches[-1 - occurrence], extra)
    return math.nan


def _literal_int(node: ast.AST, path: str) -> int:
    if isinstance(node, ast.Constant) and isinstance(node.value, int): return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant) and isinstance(node.operand.value, int):
        return -node.operand.value
    raise WindowDslError("Window sizes and shifts must be integer literals.", code="window_argument_invalid", path=path)


def _required_lookback(node: ast.AST, path: str) -> int:
    child_lookback = max(
        (_required_lookback(child, path) for child in ast.iter_child_nodes(node)),
        default=0,
    )
    if isinstance(node, ast.Subscript):
        offset = _subscript_offset(node.slice)
        if offset is not None:
            return abs(offset) + _required_lookback(node.value, path)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id == "shift" and len(node.args) >= 2:
            return _literal_int(node.args[1], path) + _required_lookback(node.args[0], path)
        if node.func.id.startswith("rolling_") and len(node.args) >= 2:
            return max([
                _literal_int(node.args[1], path) - 1 + _required_lookback(node.args[0], path),
                *(_required_lookback(arg, path) for arg in node.args[2:]),
            ])
    return child_lookback


def _subscript_offset(node: ast.AST) -> int | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, int): return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub) and isinstance(node.operand, ast.Constant):
        return -int(node.operand.value)
    return None


# Identity guards for private runtime preparation; public interpreter calls stay dynamic.
_CANONICAL_EVALUATE_EXPRESSION = evaluate_expression
_CANONICAL_SCALAR_EVAL = _eval
_CANONICAL_PREPARE_SCALAR = _prepare_scalar_expression

_CANONICAL_EVALUATE_WINDOW_PROGRAM = evaluate_window_program

_CANONICAL_SCALAR_CALL = _eval_call
