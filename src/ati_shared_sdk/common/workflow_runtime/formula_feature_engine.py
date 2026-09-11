"""Shared, allow-listed formula feature compiler and evaluator.

The engine is intentionally consumer-neutral: Strategy Workflow and Screener
compile and execute the same logical formula contract.  Consumers provide rows
and, for session-aware functions, an exchange-calendar-derived session context.
"""

from __future__ import annotations

import ast
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.workflow_timeframes import normalize_workflow_timeframe_token


FORMULA_FEATURE_DSL_VERSION = "formula_feature_expression.v1"
FORMULA_COMPUTATION_LANGUAGE_VERSION = "feature_formula.v2"
FORMULA_FEATURE_MARKET_TIMEZONE = "America/New_York"

_MARKET_TZ = ZoneInfo(FORMULA_FEATURE_MARKET_TIMEZONE)
_RAW_BAR_FIELDS = frozenset(
    {
        "symbol",
        "timestamp",
        "time",
        "timeframe",
        "barIndex",
        "open",
        "high",
        "low",
        "close",
        "volume",
    }
)
_RAW_FIELD_TYPES = {
    "symbol": "string",
    "timestamp": "string",
    "time": "string",
    "timeframe": "string",
    "barIndex": "number",
    "open": "number",
    "high": "number",
    "low": "number",
    "close": "number",
    "volume": "number",
}


@dataclass(frozen=True)
class FormulaFeatureLimits:
    max_expression_length: int = 4096
    max_ast_nodes: int = 256
    max_derived_features: int = 64
    max_dependencies: int = 64
    max_lookback_bars: int = 10_000
    max_lookback_sessions: int = 250


DEFAULT_FORMULA_FEATURE_LIMITS = FormulaFeatureLimits()


@dataclass(frozen=True)
class FormulaFeatureFieldDefinition:
    key: str
    name: str
    description: str
    result_type: str
    is_series: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "description": self.description,
            "resultType": self.result_type,
            "isSeries": self.is_series,
        }


@dataclass(frozen=True)
class FormulaFeatureFunctionDefinition:
    key: str
    name: str
    description: str
    signature: str
    argument_types: tuple[str, ...]
    result_type: str
    arguments: str | None = None

    def as_dict(self) -> dict[str, Any]:
        result = {
            "key": self.key,
            "name": self.name,
            "description": self.description,
            "signature": self.signature,
            "argumentTypes": list(self.argument_types),
            "resultType": self.result_type,
        }
        if self.arguments:
            result["arguments"] = self.arguments
        return result


_FIELD_DEFINITIONS = tuple(
    FormulaFeatureFieldDefinition(key=key, name=key, description=description, result_type=result_type)
    for key, description, result_type in (
        ("symbol", "Instrument symbol.", "string"),
        ("timestamp", "Bar timestamp in ISO-8601 form.", "string"),
        ("time", "Exchange-local market time derived from timestamp.", "string"),
        ("timeframe", "Canonical market-bar timeframe.", "string"),
        ("barIndex", "Zero-based causal index of the bar in the supplied series.", "number"),
        ("open", "Bar open price.", "number"),
        ("high", "Bar high price.", "number"),
        ("low", "Bar low price.", "number"),
        ("close", "Bar close price.", "number"),
        ("volume", "Bar volume.", "number"),
    )
)

_WINDOW_ARGUMENTS = (
    "The first argument must be an unindexed feature name such as high or bar.high; the second must "
    "be a positive integer literal. To exclude the current bar, offset the completed function result: "
    "highest(high, 5)[-1] or lowest(low, 5)[-1]. Never write highest(high[-1], 5) or "
    "lowest(low[-1], 5)."
)
_FUNCTION_DEFINITIONS = (
    FormulaFeatureFunctionDefinition("min", "min", "Minimum of all supplied numeric values.", "min(value, ...)", ("number", "...number"), "number"),
    FormulaFeatureFunctionDefinition("max", "max", "Maximum of all supplied numeric values.", "max(value, ...)", ("number", "...number"), "number"),
    FormulaFeatureFunctionDefinition(
        "count_true",
        "count_true",
        "Count the supplied boolean conditions whose current-row value is true.",
        "count_true(condition, ...)",
        ("boolean", "...boolean"),
        "number",
    ),
    FormulaFeatureFunctionDefinition("abs", "abs", "Absolute numeric value.", "abs(value)", ("number",), "number"),
    FormulaFeatureFunctionDefinition("floor", "floor", "Greatest integer less than or equal to a numeric value.", "floor(value)", ("number",), "number"),
    FormulaFeatureFunctionDefinition("ceil", "ceil", "Smallest integer greater than or equal to a numeric value.", "ceil(value)", ("number",), "number"),
    FormulaFeatureFunctionDefinition("clamp", "clamp", "Clamp a number to inclusive bounds.", "clamp(value, minimum, maximum)", ("number", "number", "number"), "number"),
    FormulaFeatureFunctionDefinition("highest", "highest", "Highest value in a causal bar window.", "highest(feature_name, positive_integer_literal)", ("number_series", "positive_integer_literal"), "number", _WINDOW_ARGUMENTS),
    FormulaFeatureFunctionDefinition("lowest", "lowest", "Lowest value in a causal bar window.", "lowest(feature_name, positive_integer_literal)", ("number_series", "positive_integer_literal"), "number", _WINDOW_ARGUMENTS),
    FormulaFeatureFunctionDefinition("rolling_sum", "rolling_sum", "Sum of a complete causal bar window.", "rolling_sum(feature_name, positive_integer_literal)", ("number_series", "positive_integer_literal"), "number", _WINDOW_ARGUMENTS),
    FormulaFeatureFunctionDefinition("rolling_mean", "rolling_mean", "Arithmetic mean of a complete causal bar window.", "rolling_mean(feature_name, positive_integer_literal)", ("number_series", "positive_integer_literal"), "number", _WINDOW_ARGUMENTS),
    FormulaFeatureFunctionDefinition("rolling_std", "rolling_std", "Population standard deviation of a complete causal bar window.", "rolling_std(feature_name, positive_integer_literal)", ("number_series", "positive_integer_literal"), "number", _WINDOW_ARGUMENTS),
    FormulaFeatureFunctionDefinition("rolling_wma", "rolling_wma", "Linearly weighted mean of a complete causal bar window; the newest value has the greatest weight.", "rolling_wma(feature_name, positive_integer_literal)", ("number_series", "positive_integer_literal"), "number", _WINDOW_ARGUMENTS),
    FormulaFeatureFunctionDefinition(
        "mean_by_session_time",
        "mean_by_session_time",
        "Mean from prior comparable sessions at the same exchange-local session bucket.",
        "mean_by_session_time(feature_name, positive_integer_literal)",
        ("number_series", "positive_integer_literal"),
        "number",
        "The current session is excluded. Missing or non-comparable sessions are not zero-filled; "
        "the result is pending until the requested number of comparable sessions exists.",
    ),
)
_FUNCTIONS = frozenset(item.name for item in _FUNCTION_DEFINITIONS)


@dataclass(frozen=True)
class FormulaFunctionRuntime:
    definition: FormulaFeatureFunctionDefinition
    mode: str
    minimum_arguments: int
    maximum_arguments: int | None
    history_unit: str | None
    require_complete_window: bool
    evaluator: Callable[[Sequence[Any], int | None, "FormulaSessionContext | None", int | None], Any]


@dataclass(frozen=True)
class FormulaSessionContext:
    """Exchange-calendar annotations aligned one-to-one with formula rows.

    ``bucket_keys`` must be canonical exchange-local bucket identifiers. This
    keeps DST and early-close rules in the calendar adapter, not in the formula.
    """

    session_ids: tuple[str | None, ...]
    bucket_keys: tuple[str | None, ...]
    timezone: str = FORMULA_FEATURE_MARKET_TIMEZONE
    session_mode: str = "regular"

    def __post_init__(self) -> None:
        if len(self.session_ids) != len(self.bucket_keys):
            raise ValueError("Formula session IDs and bucket keys must have the same length.")

    @classmethod
    def from_rows(
        cls,
        rows: Sequence[Mapping[str, Any]],
        *,
        session_id_field: str = "sessionId",
        bucket_key_field: str = "sessionBucket",
        timezone: str = FORMULA_FEATURE_MARKET_TIMEZONE,
        session_mode: str = "regular",
    ) -> FormulaSessionContext:
        return cls(
            session_ids=tuple(_optional_text(row.get(session_id_field)) for row in rows),
            bucket_keys=tuple(_optional_text(row.get(bucket_key_field)) for row in rows),
            timezone=timezone,
            session_mode=session_mode,
        )


@dataclass(frozen=True)
class FormulaFeatureAnalysis:
    feature_name: str
    expression: str
    dependencies: tuple[str, ...]
    derived_dependencies: tuple[str, ...]
    minimum_warmup_bars: int
    required_lookback_sessions: int
    output_type: str
    ast_nodes: int

    def as_dict(self) -> dict[str, Any]:
        result = {
            "featureName": self.feature_name,
            "expression": self.expression,
            "dependencies": list(self.dependencies),
            "derivedDependencies": list(self.derived_dependencies),
            "minimumWarmupBars": self.minimum_warmup_bars,
            "requiredBars": self.minimum_warmup_bars + 1,
            "outputType": self.output_type,
        }
        if self.required_lookback_sessions:
            result["requiredLookbackSessions"] = self.required_lookback_sessions
        return result


@dataclass(frozen=True)
class CompiledFormulaFeature:
    name: str
    expression: str
    tree: ast.Expression
    arithmetic_code: ast.Expression
    dependencies: frozenset[str]
    analysis: FormulaFeatureAnalysis


class FormulaFeatureCompilationError(ValueError):
    def __init__(
        self,
        feature_name: str,
        message: str,
        *,
        code: str = "derived_feature_expression_invalid",
    ) -> None:
        super().__init__(message)
        self.feature_name = feature_name
        self.code = code


def _optional_text(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def formula_feature_market_time(value: Any) -> str | None:
    if isinstance(value, datetime):
        parsed = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    elif isinstance(value, str) and value.strip():
        normalized = value.strip().replace("Z", "+00:00") if value.strip().endswith("Z") else value.strip()
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
    else:
        return None
    return parsed.astimezone(_MARKET_TZ).strftime("%H:%M:%S")


def list_formula_feature_fields(query: str | None = None) -> list[dict[str, Any]]:
    needle = (query or "").strip().lower()
    return [
        item.as_dict()
        for item in _FIELD_DEFINITIONS
        if not needle or needle in f"{item.key} {item.name} {item.description}".lower()
    ]


def formula_feature_field_type(name: str) -> str | None:
    """Return the formula type of one canonical raw bar field."""

    return _RAW_FIELD_TYPES.get(str(name or "").strip())


def list_formula_feature_functions(query: str | None = None) -> list[dict[str, Any]]:
    needle = (query or "").strip().lower()
    return [
        item.as_dict()
        for item in _FUNCTION_DEFINITIONS
        if not needle or needle in f"{item.key} {item.name} {item.description} {item.signature}".lower()
    ]


def get_formula_feature_dsl_contract() -> dict[str, Any]:
    return {
        "schemaVersion": FORMULA_FEATURE_DSL_VERSION,
        "languageVersion": FORMULA_COMPUTATION_LANGUAGE_VERSION,
        "rawFields": [item.key for item in _FIELD_DEFINITIONS],
        "fields": list_formula_feature_fields(),
        "functions": list_formula_feature_functions(),
        "operators": ["+", "-", "*", "/", "<", "<=", ">", ">=", "==", "!=", "and", "or", "not"],
        "historySyntax": "feature[-N]",
        "causality": "Only current and prior values are allowed; positive/future offsets are not supported.",
        "sessionContext": {
            "requiredBy": ["mean_by_session_time"],
            "fields": ["sessionId", "sessionBucket"],
            "missingPolicy": "pending",
            "timezonePolicy": "exchange_calendar_bucket",
        },
        "limits": {
            "maxExpressionLength": DEFAULT_FORMULA_FEATURE_LIMITS.max_expression_length,
            "maxAstNodes": DEFAULT_FORMULA_FEATURE_LIMITS.max_ast_nodes,
            "maxDerivedFeatures": DEFAULT_FORMULA_FEATURE_LIMITS.max_derived_features,
            "maxDependencies": DEFAULT_FORMULA_FEATURE_LIMITS.max_dependencies,
            "maxLookbackBars": DEFAULT_FORMULA_FEATURE_LIMITS.max_lookback_bars,
            "maxLookbackSessions": DEFAULT_FORMULA_FEATURE_LIMITS.max_lookback_sessions,
        },
        "examples": [
            {"name": "typicalPrice", "expression": "(high + low + close) / 3"},
            {"name": "candleRange", "expression": "high - low"},
            {
                "name": "balancedConditionMatchCount",
                "expression": "count_true(adxBalanced, vwapBalanced, pocBalanced, acceptanceBalanced)",
            },
            {"name": "lowerPsychologicalLevel100", "expression": "floor(close / 100) * 100"},
            {"name": "upperPsychologicalLevel250", "expression": "ceil(close / 250) * 250"},
            {"name": "breakout", "expression": "close >= highest(high, 20)"},
            {"name": "priorSwingHigh", "expression": "highest(high, 5)[-1]"},
            {"name": "priorSwingLow", "expression": "lowest(low, 5)[-1]"},
            {"name": "volumeSum20", "expression": "rolling_sum(volume, 20)"},
            {"name": "priceMean20", "expression": "rolling_mean(close, 20)"},
            {"name": "priceStd20", "expression": "rolling_std(close, 20)"},
            {"name": "priceWma20", "expression": "rolling_wma(close, 20)"},
            {
                "name": "rvol20",
                "expression": "sessionCumVolume / mean_by_session_time(sessionCumVolume, 20)",
            },
        ],
    }


def _base_names(config: Mapping[str, Any]) -> set[str]:
    names = {"hma", "rsi", "atr", "adx", "plusDi", "minusDi"}

    def add_outputs(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            names.add(value.strip())
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            for item in value:
                if isinstance(item, str) and item.strip():
                    names.add(item.strip())
                elif isinstance(item, Mapping):
                    for key in ("outputs", "featureOutputs", "outputFeatures"):
                        add_outputs(item.get(key))

    for key in ("featureOutputs", "outputFeatures", "features", "customFeatures", "featureSpecs"):
        add_outputs(config.get(key))
    feature_types = config.get("featureTypes")
    if isinstance(feature_types, Mapping):
        names.update(str(name).strip() for name in feature_types if str(name).strip())
    return names


def _history_offset(node: ast.AST) -> int | None:
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, int)
        and not isinstance(node.operand.value, bool)
        and node.operand.value > 0
    ):
        return node.operand.value
    if isinstance(node, ast.Constant) and node.value == 0 and not isinstance(node.value, bool):
        return 0
    return None


def _source_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "bar":
        return node.attr
    return None


def _analyze_tree(
    feature_name: str,
    expression: str,
    tree: ast.Expression,
    *,
    allowed_names: set[str],
    derived_names: set[str],
    limits: FormulaFeatureLimits,
) -> FormulaFeatureAnalysis:
    dependencies: set[str] = set()
    minimum_warmup_bars = 0
    required_lookback_sessions = 0
    ast_nodes = sum(1 for _ in ast.walk(tree))

    def fail(message: str, code: str = "derived_feature_expression_invalid") -> None:
        raise FormulaFeatureCompilationError(feature_name, message, code=code)

    if len(expression) > limits.max_expression_length:
        fail("Formula expression exceeds the configured length limit.", "derived_feature_expression_too_long")
    if ast_nodes > limits.max_ast_nodes:
        fail("Formula expression exceeds the configured AST cost limit.", "derived_feature_cost_limit_exceeded")

    def visit(node: ast.AST, *, function_position: bool = False) -> None:
        nonlocal minimum_warmup_bars, required_lookback_sessions
        if isinstance(node, ast.Expression):
            visit(node.body)
            return
        if isinstance(node, ast.Constant):
            if not isinstance(node.value, (bool, int, float, str)):
                fail("Only boolean, number, and string literals are supported.")
            return
        if isinstance(node, ast.Name):
            if node.id not in allowed_names:
                fail(f"Unknown feature `{node.id}` in derived expression.")
            if not function_position and node.id not in _FUNCTIONS and node.id != "bar":
                dependencies.add(node.id)
            return
        if isinstance(node, ast.Attribute):
            if not (isinstance(node.value, ast.Name) and node.value.id == "bar" and node.attr in _RAW_BAR_FIELDS):
                fail("Only declared bar.<field> attributes are supported in derived expressions.")
            dependencies.add(node.attr)
            return
        if isinstance(node, ast.Subscript):
            offset = _history_offset(node.slice)
            if offset is None:
                fail(
                    "History references must use a causal literal offset such as feature[-1].",
                    "derived_feature_history_offset_invalid",
                )
            if offset > limits.max_lookback_bars:
                fail("Formula bar lookback exceeds the configured limit.", "derived_feature_lookback_limit_exceeded")
            minimum_warmup_bars = max(minimum_warmup_bars, offset)
            visit(node.value)
            return
        if isinstance(node, ast.BinOp):
            if not isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
                fail("Only +, -, *, and / arithmetic operators are supported.")
            visit(node.left)
            visit(node.right)
            return
        if isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, (ast.UAdd, ast.USub, ast.Not)):
                fail("Only unary +, -, and not operators are supported.")
            visit(node.operand)
            return
        if isinstance(node, ast.BoolOp):
            if not isinstance(node.op, (ast.And, ast.Or)):
                fail("Only and/or boolean operators are supported.")
            for value in node.values:
                visit(value)
            return
        if isinstance(node, ast.Compare):
            if any(not isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq)) for op in node.ops):
                fail("Only <, <=, >, >=, ==, and != comparisons are supported.")
            visit(node.left)
            for comparator in node.comparators:
                visit(comparator)
            operands = [node.left, *node.comparators]
            for left, right in zip(operands, operands[1:], strict=False):
                for field_node, literal_node in ((left, right), (right, left)):
                    if (
                        _source_name(field_node) == "timeframe"
                        and isinstance(literal_node, ast.Constant)
                        and isinstance(literal_node.value, str)
                        and normalize_workflow_timeframe_token(literal_node.value) is None
                    ):
                        fail(
                            f"`{literal_node.value}` is not a market-bar timeframe.",
                            "derived_feature_timeframe_literal_invalid",
                        )
            return
        if isinstance(node, ast.Call):
            if node.keywords or not isinstance(node.func, ast.Name):
                fail("Formula functions do not accept keyword arguments or attribute calls.")
            function_name = node.func.id
            runtime = _FORMULA_FUNCTION_RUNTIMES.get(function_name)
            if runtime is None:
                fail(f"Unknown function `{function_name}` in derived expression.")
            if len(node.args) < runtime.minimum_arguments or (
                runtime.maximum_arguments is not None and len(node.args) > runtime.maximum_arguments
            ):
                expected = (
                    str(runtime.minimum_arguments)
                    if runtime.maximum_arguments == runtime.minimum_arguments
                    else f"at least {runtime.minimum_arguments}"
                )
                fail(f"{function_name} requires {expected} arguments.")
            if runtime.mode in {"window", "session"}:
                source = node.args[0]
                lookback = node.args[1]
                if (
                    _source_name(source) is None
                    or not isinstance(lookback, ast.Constant)
                    or not isinstance(lookback.value, int)
                    or isinstance(lookback.value, bool)
                    or lookback.value < 1
                ):
                    fail(f"{function_name} requires a feature name and a positive integer literal lookback.")
                if runtime.history_unit == "sessions":
                    if lookback.value > limits.max_lookback_sessions:
                        fail("Formula session lookback exceeds the configured limit.", "derived_feature_lookback_limit_exceeded")
                    required_lookback_sessions = max(required_lookback_sessions, lookback.value)
                elif runtime.history_unit == "bars":
                    if lookback.value > limits.max_lookback_bars:
                        fail("Formula bar lookback exceeds the configured limit.", "derived_feature_lookback_limit_exceeded")
                    minimum_warmup_bars = max(minimum_warmup_bars, lookback.value - 1)
            visit(node.func, function_position=True)
            for argument in node.args:
                visit(argument)
            return
        fail(f"Unsupported syntax `{type(node).__name__}` in derived feature expression.")

    visit(tree)
    if len(dependencies) > limits.max_dependencies:
        fail("Formula dependency count exceeds the configured limit.", "derived_feature_dependency_limit_exceeded")
    output_type = "boolean" if isinstance(tree.body, (ast.BoolOp, ast.Compare)) or (
        isinstance(tree.body, ast.UnaryOp) and isinstance(tree.body.op, ast.Not)
    ) else "number"
    return FormulaFeatureAnalysis(
        feature_name,
        expression,
        tuple(sorted(dependencies)),
        tuple(sorted(dependencies & derived_names)),
        minimum_warmup_bars,
        required_lookback_sessions,
        output_type,
        ast_nodes,
    )


def _infer_type(node: ast.AST, symbol_types: Mapping[str, str], feature_name: str) -> str:
    def fail(message: str) -> None:
        raise FormulaFeatureCompilationError(feature_name, message, code="derived_feature_type_invalid")

    if isinstance(node, ast.Expression):
        return _infer_type(node.body, symbol_types, feature_name)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return "boolean"
        if isinstance(node.value, (int, float)):
            return "number"
        return "string"
    if isinstance(node, ast.Name):
        return symbol_types.get(node.id, "number")
    if isinstance(node, ast.Attribute):
        return symbol_types.get(node.attr, "number")
    if isinstance(node, ast.Subscript):
        return _infer_type(node.value, symbol_types, feature_name)
    if isinstance(node, ast.BinOp):
        types = {_infer_type(node.left, symbol_types, feature_name), _infer_type(node.right, symbol_types, feature_name)}
        if not types <= {"number", "unknown"}:
            fail("Arithmetic operands must be numeric.")
        return "number"
    if isinstance(node, ast.UnaryOp):
        operand_type = _infer_type(node.operand, symbol_types, feature_name)
        required = "boolean" if isinstance(node.op, ast.Not) else "number"
        if operand_type not in {required, "unknown"}:
            fail(f"Unary operator requires a {required} operand.")
        return required
    if isinstance(node, ast.BoolOp):
        if any(_infer_type(item, symbol_types, feature_name) not in {"boolean", "unknown"} for item in node.values):
            fail("Boolean operators require boolean operands.")
        return "boolean"
    if isinstance(node, ast.Compare):
        operands = [node.left, *node.comparators]
        types = [_infer_type(item, symbol_types, feature_name) for item in operands]
        for left_type, right_type in zip(types, types[1:], strict=False):
            if "unknown" not in {left_type, right_type} and left_type != right_type:
                fail("Comparison operands must have compatible types.")
        return "boolean"
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id in _FORMULA_FUNCTION_RUNTIMES:
            runtime = _FORMULA_FUNCTION_RUNTIMES[node.func.id]
            declared_types = runtime.definition.argument_types
            for index, item in enumerate(node.args):
                declared = declared_types[min(index, len(declared_types) - 1)].removeprefix("...")
                if declared == "positive_integer_literal":
                    continue
                required = declared.removesuffix("_series")
                if _infer_type(item, symbol_types, feature_name) not in {required, "unknown"}:
                    fail(f"{node.func.id} requires {required} value arguments.")
            return runtime.definition.result_type
    fail("Unable to infer formula output type.")
    return "number"


def _compile_arithmetic(tree: ast.Expression) -> ast.Expression:
    """Return the already validated AST for legacy callers; never compile it for ``eval``."""
    return tree


def compile_formula_features(
    config: Mapping[str, Any],
    *,
    limits: FormulaFeatureLimits = DEFAULT_FORMULA_FEATURE_LIMITS,
) -> tuple[CompiledFormulaFeature, ...]:
    derived = config.get("derivedFeatures")
    if not isinstance(derived, Mapping):
        return ()
    if len(derived) > limits.max_derived_features:
        raise FormulaFeatureCompilationError(
            "",
            "Derived feature count exceeds the configured limit.",
            code="derived_feature_count_limit_exceeded",
        )

    expressions: dict[str, str] = {}
    original_order: dict[str, int] = {}
    for index, (raw_name, raw_expression) in enumerate(derived.items()):
        name, expression = str(raw_name).strip(), str(raw_expression).strip()
        if not name or not expression:
            continue
        if name in expressions:
            raise FormulaFeatureCompilationError(name, f"Duplicate derived feature name `{name}`.")
        if name in _RAW_BAR_FIELDS:
            raise FormulaFeatureCompilationError(name, f"Derived feature `{name}` cannot overwrite a raw bar field.", code="derived_feature_reserved_name")
        expressions[name] = expression
        original_order[name] = index

    derived_names = set(expressions)
    allowed_names = _base_names(config) | derived_names | set(_RAW_BAR_FIELDS) | set(_FUNCTIONS) | {"bar"}
    analyses: dict[str, FormulaFeatureAnalysis] = {}
    trees: dict[str, ast.Expression] = {}
    dependencies: dict[str, frozenset[str]] = {}
    for name, expression in expressions.items():
        try:
            tree = ast.parse(expression, mode="eval")
        except SyntaxError as exc:
            raise FormulaFeatureCompilationError(name, str(exc)) from exc
        analysis = _analyze_tree(name, expression, tree, allowed_names=allowed_names, derived_names=derived_names, limits=limits)
        trees[name] = tree
        analyses[name] = analysis
        dependencies[name] = frozenset(analysis.derived_dependencies)

    ordered: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()
    path: list[str] = []

    def visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            start = path.index(name)
            cycle = path[start:] + [name]
            raise FormulaFeatureCompilationError(cycle[0], f"Circular derived feature dependency: {' -> '.join(cycle)}.", code="derived_feature_dependency_cycle")
        visiting.add(name)
        path.append(name)
        for dependency in sorted(dependencies[name], key=original_order.__getitem__):
            visit(dependency)
        path.pop()
        visiting.remove(name)
        visited.add(name)
        ordered.append(name)

    for name in expressions:
        visit(name)

    symbol_types = dict(_RAW_FIELD_TYPES)
    symbol_types.update({name: "number" for name in _base_names(config)})
    configured_types = config.get("featureTypes")
    if isinstance(configured_types, Mapping):
        symbol_types.update(
            {
                str(name).strip(): str(value).strip()
                for name, value in configured_types.items()
                if str(name).strip() and str(value).strip() in {"number", "boolean", "string", "unknown"}
            }
        )
    for name in ordered:
        inferred = _infer_type(trees[name], symbol_types, name)
        if inferred != analyses[name].output_type:
            raise FormulaFeatureCompilationError(name, "Formula output type is inconsistent with its expression.", code="derived_feature_type_invalid")
        symbol_types[name] = inferred

    return tuple(
        CompiledFormulaFeature(name, expressions[name], trees[name], _compile_arithmetic(trees[name]), dependencies[name], analyses[name])
        for name in ordered
    )


def analyze_formula_feature(
    config: Mapping[str, Any],
    feature_name: str,
    expression: str,
    *,
    limits: FormulaFeatureLimits = DEFAULT_FORMULA_FEATURE_LIMITS,
) -> dict[str, Any]:
    name, formula = str(feature_name).strip(), str(expression).strip()
    if not name:
        raise FormulaFeatureCompilationError("", "Feature name is required.", code="derived_feature_name_required")
    if not formula:
        raise FormulaFeatureCompilationError(name, "Formula expression is required.", code="derived_feature_expression_required")
    next_config = dict(config)
    existing = next_config.get("derivedFeatures")
    next_derived = dict(existing) if isinstance(existing, Mapping) else {}
    next_derived[name] = formula
    next_config["derivedFeatures"] = next_derived
    selected = next(item for item in compile_formula_features(next_config, limits=limits) if item.name == name)
    return selected.analysis.as_dict()


def mean_by_session_time(
    values: Sequence[Any],
    sessions: int,
    *,
    context: FormulaSessionContext,
    index: int,
) -> float | None:
    if sessions < 1 or index < 0 or index >= len(values) or index >= len(context.session_ids):
        return None
    current_session = context.session_ids[index]
    current_bucket = context.bucket_keys[index]
    if current_session is None or current_bucket is None:
        return None
    comparable: dict[str, float] = {}
    order: list[str] = []
    for position in range(index):
        session_id = context.session_ids[position]
        if session_id is None or session_id == current_session or context.bucket_keys[position] != current_bucket:
            continue
        value = values[position]
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            continue
        if session_id not in comparable:
            order.append(session_id)
        comparable[session_id] = float(value)
    selected = [comparable[session_id] for session_id in order[-sessions:]]
    if len(selected) < sessions:
        return None
    return sum(selected) / sessions


def _safe_floor(arguments: Sequence[Any], *_: Any) -> int | None:
    try:
        return math.floor(arguments[0])
    except (TypeError, ValueError, OverflowError):
        return None


def _safe_ceil(arguments: Sequence[Any], *_: Any) -> int | None:
    try:
        return math.ceil(arguments[0])
    except (TypeError, ValueError, OverflowError):
        return None


def _rolling_std_value(arguments: Sequence[Any], lookback: int | None, *_: Any) -> float:
    divisor = int(lookback or len(arguments))
    mean = sum(float(value) for value in arguments) / divisor
    return math.sqrt(sum((float(value) - mean) ** 2 for value in arguments) / divisor)


def _rolling_wma_value(arguments: Sequence[Any], lookback: int | None, *_: Any) -> float:
    count = int(lookback or len(arguments))
    divisor = count * (count + 1) / 2.0
    return sum(float(value) * weight for weight, value in enumerate(arguments, start=1)) / divisor


def _session_mean_value(
    arguments: Sequence[Any],
    lookback: int | None,
    context: FormulaSessionContext | None,
    index: int | None,
) -> float | None:
    if context is None or lookback is None or index is None:
        return None
    return mean_by_session_time(arguments, lookback, context=context, index=index)


def _function_definition(name: str) -> FormulaFeatureFunctionDefinition:
    return next(item for item in _FUNCTION_DEFINITIONS if item.name == name)


_FORMULA_FUNCTION_RUNTIMES: dict[str, FormulaFunctionRuntime] = {
    "min": FormulaFunctionRuntime(_function_definition("min"), "scalar", 1, None, None, False, lambda values, *_: min(values)),
    "max": FormulaFunctionRuntime(_function_definition("max"), "scalar", 1, None, None, False, lambda values, *_: max(values)),
    "count_true": FormulaFunctionRuntime(
        _function_definition("count_true"),
        "scalar",
        1,
        None,
        None,
        False,
        lambda values, *_: sum(1 for value in values if value is True),
    ),
    "abs": FormulaFunctionRuntime(_function_definition("abs"), "scalar", 1, 1, None, False, lambda values, *_: abs(values[0])),
    "floor": FormulaFunctionRuntime(_function_definition("floor"), "scalar", 1, 1, None, False, _safe_floor),
    "ceil": FormulaFunctionRuntime(_function_definition("ceil"), "scalar", 1, 1, None, False, _safe_ceil),
    "clamp": FormulaFunctionRuntime(_function_definition("clamp"), "scalar", 3, 3, None, False, lambda values, *_: min(max(values[0], values[1]), values[2])),
    "highest": FormulaFunctionRuntime(_function_definition("highest"), "window", 2, 2, "bars", False, lambda values, *_: max(values)),
    "lowest": FormulaFunctionRuntime(_function_definition("lowest"), "window", 2, 2, "bars", False, lambda values, *_: min(values)),
    "rolling_sum": FormulaFunctionRuntime(_function_definition("rolling_sum"), "window", 2, 2, "bars", True, lambda values, *_: sum(values)),
    "rolling_mean": FormulaFunctionRuntime(_function_definition("rolling_mean"), "window", 2, 2, "bars", True, lambda values, lookback, *_: sum(values) / int(lookback or len(values))),
    "rolling_std": FormulaFunctionRuntime(_function_definition("rolling_std"), "window", 2, 2, "bars", True, _rolling_std_value),
    "rolling_wma": FormulaFunctionRuntime(_function_definition("rolling_wma"), "window", 2, 2, "bars", True, _rolling_wma_value),
    "mean_by_session_time": FormulaFunctionRuntime(_function_definition("mean_by_session_time"), "session", 2, 2, "sessions", True, _session_mean_value),
}


def evaluate_formula_expression(
    expression: str | ast.Expression,
    values: Mapping[str, Any],
    *,
    series: Mapping[str, Sequence[Any]] | None = None,
    index: int | None = None,
    session_context: FormulaSessionContext | None = None,
) -> Any:
    def value_for_name(name: str, at_index: int | None) -> Any:
        if at_index is not None and series is not None and name in series:
            items = series[name]
            return items[at_index] if 0 <= at_index < len(items) else None
        if name not in values:
            raise ValueError(f"Unknown feature `{name}` in formula expression.")
        return values[name]

    tree = ast.parse(expression, mode="eval") if isinstance(expression, str) else expression

    def evaluate(node: ast.AST, at_index: int | None = index) -> Any:
        if isinstance(node, ast.Expression):
            return evaluate(node.body, at_index)
        if isinstance(node, ast.Constant) and isinstance(node.value, (bool, int, float, str)):
            return node.value
        if isinstance(node, ast.Name):
            return value_for_name(node.id, at_index)
        if isinstance(node, ast.Attribute):
            field = _source_name(node)
            if field is None:
                raise ValueError("Only bar.<field> attributes are supported.")
            return value_for_name(field, at_index)
        if isinstance(node, ast.Subscript):
            offset = _history_offset(node.slice)
            if offset is None:
                raise ValueError("History offsets must be integer literals.")
            return evaluate(node.value, (at_index if at_index is not None else 0) - offset)
        if isinstance(node, ast.BinOp):
            left, right = evaluate(node.left, at_index), evaluate(node.right, at_index)
            if left is None or right is None:
                return None
            try:
                if isinstance(node.op, ast.Add):
                    return left + right
                if isinstance(node.op, ast.Sub):
                    return left - right
                if isinstance(node.op, ast.Mult):
                    return left * right
                return left / right
            except (TypeError, ZeroDivisionError):
                return None
        if isinstance(node, ast.UnaryOp):
            operand = evaluate(node.operand, at_index)
            if isinstance(node.op, ast.Not):
                return not bool(operand)
            if operand is None:
                return None
            return operand if isinstance(node.op, ast.UAdd) else -operand
        if isinstance(node, ast.BoolOp):
            operands = [evaluate(item, at_index) for item in node.values]
            return all(bool(item) for item in operands) if isinstance(node.op, ast.And) else any(bool(item) for item in operands)
        if isinstance(node, ast.Compare):
            left = evaluate(node.left, at_index)
            for operator, comparator in zip(node.ops, node.comparators, strict=False):
                right = evaluate(comparator, at_index)
                if left is None or right is None:
                    return False
                comparisons = {
                    ast.Lt: lambda: left < right,
                    ast.LtE: lambda: left <= right,
                    ast.Gt: lambda: left > right,
                    ast.GtE: lambda: left >= right,
                    ast.Eq: lambda: left == right,
                    ast.NotEq: lambda: left != right,
                }
                matched = comparisons[type(operator)]()
                if not matched:
                    return False
                left = right
            return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            function_name = node.func.id
            try:
                runtime = _FORMULA_FUNCTION_RUNTIMES[function_name]
            except KeyError as exc:
                raise ValueError(f"Unknown formula function `{function_name}`.") from exc
            if runtime.mode in {"window", "session"}:
                field = _source_name(node.args[0])
                lookback = evaluate(node.args[1], at_index)
                if field is None or not isinstance(lookback, int) or isinstance(lookback, bool):
                    raise ValueError(f"{function_name} requires a feature name and integer lookback.")
                items = series.get(field) if series is not None else None
                current_index = at_index if at_index is not None else 0
                if items is None:
                    items = [value_for_name(field, current_index)]
                    current_index = 0
                if runtime.mode == "session":
                    return runtime.evaluator(items, lookback, session_context, current_index)
                raw_window = items[max(0, current_index - lookback + 1) : current_index + 1]
                window = [
                    float(value)
                    for value in raw_window
                    if isinstance(value, (int, float)) and not isinstance(value, bool)
                ]
                if not window:
                    return None
                if runtime.require_complete_window and (len(raw_window) < lookback or len(window) < lookback):
                    return None
                return runtime.evaluator(window, lookback, session_context, current_index)
            arguments = [evaluate(item, at_index) for item in node.args]
            if any(item is None for item in arguments):
                return None
            return runtime.evaluator(arguments, None, session_context, at_index)
        raise ValueError("Unsupported syntax in formula expression.")

    return evaluate(tree)


def evaluate_formula_features(
    rows: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any],
    *,
    session_context: FormulaSessionContext | None = None,
) -> list[dict[str, Any]]:
    result = [dict(row) for row in rows]
    if session_context is not None and len(session_context.session_ids) != len(result):
        raise ValueError("Formula session context must align one-to-one with formula rows.")
    compiled = compile_formula_features(config)
    if any("barIndex" in feature.analysis.dependencies for feature in compiled):
        for index, row in enumerate(result):
            row.setdefault("barIndex", index)
    expression_series: dict[str, list[Any]] = {
        key: [row.get(key) for row in result]
        for key in {key for row in result for key in row}
    }
    for feature in compiled:
        computed: list[Any] = []
        for index, row in enumerate(result):
            value = evaluate_formula_expression(
                feature.arithmetic_code or feature.tree,
                row,
                series=expression_series,
                index=index,
                session_context=session_context,
            )
            row[feature.name] = value
            computed.append(value)
        expression_series[feature.name] = computed
    return result


# Compatibility aliases retained for existing SDK consumers.
_DERIVED_EXPRESSION_RAW_BAR_FIELDS = _RAW_BAR_FIELDS
_DERIVED_EXPRESSION_FUNCTIONS = _FUNCTIONS
_CompiledDerivedFeature = CompiledFormulaFeature
_DerivedFeatureCompilationError = FormulaFeatureCompilationError
DerivedFeatureFormulaAnalysis = FormulaFeatureAnalysis
_compile_derived_features = compile_formula_features
analyze_derived_feature_formula = analyze_formula_feature
_evaluate_derived_feature_expression = evaluate_formula_expression
_derived_expression_market_time = formula_feature_market_time


__all__ = [
    "CompiledFormulaFeature",
    "DEFAULT_FORMULA_FEATURE_LIMITS",
    "FORMULA_FEATURE_DSL_VERSION",
    "FORMULA_COMPUTATION_LANGUAGE_VERSION",
    "FormulaFeatureAnalysis",
    "FormulaFeatureCompilationError",
    "FormulaFeatureFieldDefinition",
    "FormulaFeatureFunctionDefinition",
    "FormulaFeatureLimits",
    "FormulaSessionContext",
    "analyze_formula_feature",
    "compile_formula_features",
    "evaluate_formula_expression",
    "evaluate_formula_features",
    "formula_feature_field_type",
    "formula_feature_market_time",
    "get_formula_feature_dsl_contract",
    "list_formula_feature_fields",
    "list_formula_feature_functions",
    "mean_by_session_time",
]
