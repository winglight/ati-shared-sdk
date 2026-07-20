"""Vectorized Signal Rule Engine DSL semantics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Collection, Mapping, Sequence


DSL_VERSION = "signal_rule_engine.dsl.v1"
DSL_V2_VERSION = "signal_rule_engine.dsl.v2"
SUPPORTED_DSL_VERSIONS = frozenset({DSL_VERSION, DSL_V2_VERSION})
DEFAULT_BAR_FIELDS = frozenset({"open", "high", "low", "close", "volume", "timestamp", "time", "end", "start"})
DEFAULT_SIGNAL_RULE_FEATURES = frozenset({
    "symbol", "timestamp", "timeframe", "open", "high", "low", "close", "volume",
    "hma", "rsi", "atr", "adx", "plusDi", "minusDi",
})
SIGNAL_RULE_ENGINE_DSL_OPERATORS = frozenset(
    {
        "gt",
        "gte",
        "lt",
        "lte",
        "eq",
        "neq",
        "crosses_above",
        "crosses_below",
        "rising",
        "falling",
        "is_true",
        "is_false",
    }
)


class SignalRuleEngineDslError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str,
        path: str,
        node_id: str | None = None,
        rule_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.node_id = node_id
        self.rule_id = rule_id
        self.path = path


@dataclass(frozen=True)
class CompiledSignalRuleEngine:
    config: Mapping[str, Any]
    entry_rules: tuple[Mapping[str, Any], ...]
    exit_rules: tuple[Mapping[str, Any], ...]
    direction: str
    combine: str
    version: str
    signal_template: Mapping[str, Any]


@dataclass(frozen=True)
class SignalRuleEngineEvaluation:
    signals: list[dict[str, Any]]
    runtime_signals: list[dict[str, Any]]
    latest_signal: dict[str, Any] | None
    feature_rows: list[dict[str, Any]]
    rule_traces: dict[str, Any]
    stats: dict[str, Any]


def compile_signal_rule_engine_config(
    config: Mapping[str, Any],
    *,
    available_features: Collection[str],
    available_bar_fields: Collection[str] = DEFAULT_BAR_FIELDS,
    node_id: str | None = None,
) -> CompiledSignalRuleEngine:
    version = str(config.get("version") or "")
    if version not in SUPPORTED_DSL_VERSIONS:
        _fail(
            "decision.signal_rule_engine.config.version must be signal_rule_engine.dsl.v1 or signal_rule_engine.dsl.v2.",
            code="signal_rule_dsl_missing_version",
            path="config.version",
            node_id=node_id,
        )
    direction = str(config.get("direction") or "long_short").strip().lower()
    if direction not in {"long_only", "short_only", "long_short"}:
        _fail(
            "decision.signal_rule_engine.config.direction must be long_only, short_only, or long_short.",
            code="signal_rule_dsl_invalid_direction",
            path="config.direction",
            node_id=node_id,
        )
    combine = str(config.get("combine") or "all").strip().lower()
    if combine not in {"all", "any"}:
        _fail(
            "decision.signal_rule_engine.config.combine must be all or any.",
            code="signal_rule_dsl_invalid_combine",
            path="config.combine",
            node_id=node_id,
        )
    entry_rules = _rules(config.get("entryRules"), path="config.entryRules", node_id=node_id, require_enabled=True)
    exit_rules = _rules(config.get("exitRules") or [], path="config.exitRules", node_id=node_id, require_enabled=False)
    seen: set[str] = set()
    for rules_path, rules in (("config.entryRules", entry_rules), ("config.exitRules", exit_rules)):
        for index, rule in enumerate(rules):
            rule_id = str(rule.get("id") or "").strip()
            if not rule_id:
                _fail(
                    "Signal rule id is required.",
                    code="signal_rule_dsl_invalid_rule",
                    path=f"{rules_path}[{index}].id",
                    node_id=node_id,
                )
            if rule_id in seen:
                _fail(
                    f"Duplicate signal rule id: {rule_id}.",
                    code="signal_rule_dsl_invalid_rule",
                    path=f"{rules_path}[{index}].id",
                    node_id=node_id,
                    rule_id=rule_id,
                )
            seen.add(rule_id)
            operator = str(rule.get("operator") or "").strip().lower()
            if not operator:
                _fail(
                    "Signal rule operator is required.",
                    code="signal_rule_dsl_missing_operator",
                    path=f"{rules_path}[{index}].operator",
                    node_id=node_id,
                    rule_id=rule_id,
                )
            if operator not in SIGNAL_RULE_ENGINE_DSL_OPERATORS:
                _fail(
                    f"Unsupported signal rule operator: {operator}",
                    code="signal_rule_dsl_invalid_operator",
                    path=f"{rules_path}[{index}].operator",
                    node_id=node_id,
                    rule_id=rule_id,
                )
            _validate_operand(
                rule.get("left"),
                path=f"{rules_path}[{index}].left",
                node_id=node_id,
                rule_id=rule_id,
                available_features=available_features,
                available_bar_fields=available_bar_fields,
            )
            if operator not in {"is_true", "is_false", "rising", "falling"}:
                _validate_operand(
                    rule.get("right"),
                    path=f"{rules_path}[{index}].right",
                    node_id=node_id,
                    rule_id=rule_id,
                    available_features=available_features,
                    available_bar_fields=available_bar_fields,
                )
    signal_template = config.get("signalTemplate") or {}
    if version == DSL_V2_VERSION:
        if not isinstance(signal_template, Mapping):
            _fail("signalTemplate must be an object.", code="signal_rule_template_invalid", path="config.signalTemplate", node_id=node_id)
        for path, operand in _iter_template_operands(signal_template):
            _validate_operand(
                operand,
                path=f"config.signalTemplate.{path}",
                node_id=node_id,
                rule_id=None,
                available_features=available_features,
                available_bar_fields=available_bar_fields,
            )
    elif signal_template:
        _fail("signalTemplate requires signal_rule_engine.dsl.v2.", code="signal_rule_template_version_required", path="config.signalTemplate", node_id=node_id)
    return CompiledSignalRuleEngine(
        config=config,
        entry_rules=tuple(entry_rules),
        exit_rules=tuple(exit_rules),
        direction=direction,
        combine=combine,
        version=version,
        signal_template=dict(signal_template),
    )


def evaluate_signal_rule_engine_vectorized(
    bars: Sequence[Mapping[str, Any]],
    feature_rows: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any],
    *,
    symbol: str | None,
    timeframe: str | None,
    parameters: Mapping[str, Any] | None = None,
    runtime_mode: str = "backtest",
    node_id: str | None = None,
) -> SignalRuleEngineEvaluation:
    rows = [dict(item) for item in feature_rows if isinstance(item, Mapping)]
    bar_rows = [dict(item) for item in bars if isinstance(item, Mapping)]
    if not rows and bar_rows:
        rows = [dict(item) for item in bar_rows]
    if len(rows) != len(bar_rows):
        _fail(
            f"Feature row count ({len(rows)}) must match bar count ({len(bar_rows)}).",
            code="signal_rule_dsl_series_length_mismatch",
            path="features.rows",
            node_id=node_id,
        )
    available_features = {key for row in rows for key in row.keys()}
    compiled = compile_signal_rule_engine_config(config, available_features=available_features, node_id=node_id)
    params = parameters or {}
    signals: list[dict[str, Any]] = []
    trace_rules: dict[str, Any] = {}
    for index, (bar, features) in enumerate(zip(bar_rows, rows, strict=True)):
        row_context = {**bar, **features}
        entry_matches, entry_failed_optional = _evaluate_rules(
            compiled.entry_rules,
            rules_path="config.entryRules",
            index=index,
            rows=rows,
            bars=bar_rows,
            parameters=params,
            combine=compiled.combine,
            default_side=_default_entry_side(compiled.direction),
            node_id=node_id,
            trace_rules=trace_rules,
        )
        for side, matched_ids in entry_matches:
            action = "BUY" if side == "long" else "SELL"
            default_price = _number(row_context.get("close")) or _number(row_context.get("price"))
            template = _materialize_signal_template(
                compiled.signal_template,
                index=index,
                rows=rows,
                bars=bar_rows,
                parameters=params,
                node_id=node_id,
            )
            price = _number(template.pop("entryPrice", None)) if template else default_price
            price = price if price is not None else default_price
            signals.append(
                {
                    "timestamp": _timestamp(row_context),
                    "barIndex": index,
                    "symbol": row_context.get("symbol") or symbol,
                    "timeframe": row_context.get("timeframe") or row_context.get("interval") or timeframe,
                    "action": action,
                    "side": side,
                    "price": price,
                    "entryPrice": price,
                    "confidence": 1,
                    "reason": ",".join(matched_ids),
                    "matchedRuleIds": matched_ids,
                    "failedOptionalRuleIds": entry_failed_optional.get(side, []),
                    "replaySource": compiled.version.replace(".", "_"),
                    **template,
                }
            )
        exit_matches, exit_failed_optional = _evaluate_rules(
            compiled.exit_rules,
            rules_path="config.exitRules",
            index=index,
            rows=rows,
            bars=bar_rows,
            parameters=params,
            combine=compiled.combine,
            default_side=_default_entry_side(compiled.direction),
            node_id=node_id,
            trace_rules=trace_rules,
        )
        for side, matched_ids in exit_matches:
            action = "EXIT_LONG" if side == "long" else "EXIT_SHORT"
            price = _number(row_context.get("close")) or _number(row_context.get("price"))
            signals.append(
                {
                    "timestamp": _timestamp(row_context),
                    "barIndex": index,
                    "symbol": row_context.get("symbol") or symbol,
                    "timeframe": row_context.get("timeframe") or row_context.get("interval") or timeframe,
                    "action": action,
                    "side": side,
                    "price": price,
                    "entryPrice": price,
                    "confidence": 1,
                    "reason": ",".join(matched_ids),
                    "matchedRuleIds": matched_ids,
                    "failedOptionalRuleIds": exit_failed_optional.get(side, []),
                    "replaySource": compiled.version.replace(".", "_"),
                }
            )
    mode = str(runtime_mode or "").strip().lower()
    latest_index = len(bar_rows) - 1
    runtime_signals = [item for item in signals if mode != "backtest" and item.get("barIndex") == latest_index]
    latest_signal = runtime_signals[-1] if runtime_signals else None
    return SignalRuleEngineEvaluation(
        signals=signals,
        runtime_signals=runtime_signals,
        latest_signal=latest_signal,
        feature_rows=rows,
        rule_traces={"dslVersion": compiled.version, "ruleResults": trace_rules},
        stats={"bars": len(bar_rows), "signals": len(signals), "rules": len(compiled.entry_rules) + len(compiled.exit_rules)},
    )


def _rules(value: Any, *, path: str, node_id: str | None, require_enabled: bool) -> list[Mapping[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        _fail("Signal rules must be an array.", code="signal_rule_dsl_missing_entry_rules", path=path, node_id=node_id)
    rules: list[Mapping[str, Any]] = []
    for index, item in enumerate(value):
        if not isinstance(item, Mapping):
            _fail(
                "Signal rule must be an object.",
                code="signal_rule_dsl_invalid_rule",
                path=f"{path}[{index}]",
                node_id=node_id,
            )
        rules.append(dict(item))
    enabled = [rule for rule in rules if rule.get("enabled", True) is not False]
    if require_enabled and not enabled:
        _fail("At least one enabled entry rule is required.", code="signal_rule_dsl_missing_entry_rules", path=path, node_id=node_id)
    return rules


def _validate_operand(
    operand: Any,
    *,
    path: str,
    node_id: str | None,
    rule_id: str | None,
    available_features: Collection[str],
    available_bar_fields: Collection[str],
) -> None:
    if not isinstance(operand, Mapping):
        _fail("Signal rule operand must be an object.", code="signal_rule_dsl_invalid_operand", path=path, node_id=node_id, rule_id=rule_id)
    operand_type = str(operand.get("type") or "").strip().lower()
    if operand_type == "feature":
        ref = str(operand.get("ref") or "").strip()
        if not ref:
            _fail("Feature operand ref is required.", code="signal_rule_dsl_invalid_operand", path=f"{path}.ref", node_id=node_id, rule_id=rule_id)
        if ref not in available_features:
            _fail(f"Unknown feature ref: {ref}", code="signal_rule_dsl_unknown_feature", path=f"{path}.ref", node_id=node_id, rule_id=rule_id)
    elif operand_type == "bar":
        field = str(operand.get("field") or "").strip()
        if field not in available_bar_fields:
            _fail(f"Unknown bar field: {field or '-'}", code="signal_rule_dsl_invalid_operand", path=f"{path}.field", node_id=node_id, rule_id=rule_id)
    elif operand_type == "constant":
        if "value" not in operand:
            _fail("Constant operand value is required.", code="signal_rule_dsl_invalid_operand", path=f"{path}.value", node_id=node_id, rule_id=rule_id)
    elif operand_type == "parameter":
        ref = str(operand.get("ref") or "").strip()
        if not ref:
            _fail("Parameter operand ref is required.", code="signal_rule_dsl_invalid_operand", path=f"{path}.ref", node_id=node_id, rule_id=rule_id)
    else:
        _fail(f"Unsupported operand type: {operand_type or '-'}", code="signal_rule_dsl_invalid_operand", path=f"{path}.type", node_id=node_id, rule_id=rule_id)


def _iter_template_operands(template: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    operands: list[tuple[str, Mapping[str, Any]]] = []
    entry_price = template.get("entryPrice")
    if isinstance(entry_price, Mapping):
        operands.append(("entryPrice", entry_price))
    elif entry_price is not None:
        _fail("signalTemplate.entryPrice must be an operand.", code="signal_rule_template_invalid", path="config.signalTemplate.entryPrice")
    for section in ("referenceLevels", "metadata"):
        values = template.get(section) or {}
        if not isinstance(values, Mapping):
            _fail(f"signalTemplate.{section} must be an object.", code="signal_rule_template_invalid", path=f"config.signalTemplate.{section}")
        for key, operand in values.items():
            if not isinstance(operand, Mapping):
                _fail("Signal template value must be an operand.", code="signal_rule_template_invalid", path=f"config.signalTemplate.{section}.{key}")
            operands.append((f"{section}.{key}", operand))
    return operands


def _materialize_signal_template(
    template: Mapping[str, Any],
    *,
    index: int,
    rows: Sequence[Mapping[str, Any]],
    bars: Sequence[Mapping[str, Any]],
    parameters: Mapping[str, Any],
    node_id: str | None,
) -> dict[str, Any]:
    if not template:
        return {}
    output: dict[str, Any] = {}
    entry_price = template.get("entryPrice")
    if isinstance(entry_price, Mapping):
        output["entryPrice"] = _operand_value(entry_price, index=index, rows=rows, bars=bars, parameters=parameters, node_id=node_id, rule_id="signalTemplate", path="config.signalTemplate.entryPrice")
    for section in ("referenceLevels", "metadata"):
        values = template.get(section)
        if isinstance(values, Mapping):
            output[section] = {
                str(key): _operand_value(operand, index=index, rows=rows, bars=bars, parameters=parameters, node_id=node_id, rule_id="signalTemplate", path=f"config.signalTemplate.{section}.{key}")
                for key, operand in values.items()
            }
    return output


def _evaluate_rules(
    rules: Sequence[Mapping[str, Any]],
    *,
    rules_path: str,
    index: int,
    rows: Sequence[Mapping[str, Any]],
    bars: Sequence[Mapping[str, Any]],
    parameters: Mapping[str, Any],
    combine: str,
    default_side: str,
    node_id: str | None,
    trace_rules: dict[str, Any],
) -> tuple[list[tuple[str, list[str]]], dict[str, list[str]]]:
    sides = ["long", "short"] if default_side == "both" else [default_side]
    matches: list[tuple[str, list[str]]] = []
    failed_optional: dict[str, list[str]] = {}
    for side in sides:
        required_results: list[bool] = []
        optional_results: list[bool] = []
        matched_ids: list[str] = []
        failed_optional_ids: list[str] = []
        for rule_index, rule in enumerate(rules):
            if rule.get("enabled", True) is False:
                continue
            rule_side = str(rule.get("side") or default_side).strip().lower()
            if rule_side == "both":
                rule_side = side
            if rule_side != side:
                continue
            rule_id = str(rule.get("id") or "").strip()
            rule_path = f"{rules_path}[{rule_index}]"
            passed = _eval_rule(rule, rule_path=rule_path, index=index, rows=rows, bars=bars, parameters=parameters, node_id=node_id)
            trace_rules.setdefault(rule_id, {"passes": 0, "fails": 0})
            trace_rules[rule_id]["passes" if passed else "fails"] += 1
            if rule.get("required", True) is False:
                optional_results.append(passed)
                if passed:
                    matched_ids.append(rule_id)
                else:
                    failed_optional_ids.append(rule_id)
            else:
                required_results.append(passed)
                if passed:
                    matched_ids.append(rule_id)
        required_passed = all(required_results) if combine == "all" else any(required_results)
        if required_results and required_passed:
            matches.append((side, matched_ids))
        failed_optional[side] = failed_optional_ids
    return matches, failed_optional


def _eval_rule(
    rule: Mapping[str, Any],
    *,
    rule_path: str,
    index: int,
    rows: Sequence[Mapping[str, Any]],
    bars: Sequence[Mapping[str, Any]],
    parameters: Mapping[str, Any],
    node_id: str | None,
) -> bool:
    operator = str(rule.get("operator") or "").strip().lower()
    lookback = max(_int(rule.get("lookback"), 1), 1)
    left = _operand_value(rule["left"], index=index, rows=rows, bars=bars, parameters=parameters, node_id=node_id, rule_id=str(rule.get("id") or ""), path=f"{rule_path}.left")
    if operator == "is_true":
        return bool(left) is True
    if operator == "is_false":
        return bool(left) is False
    if operator in {"rising", "falling"}:
        previous_index = index - lookback
        if previous_index < 0:
            return False
        previous = _operand_value(rule["left"], index=previous_index, rows=rows, bars=bars, parameters=parameters, node_id=node_id, rule_id=str(rule.get("id") or ""), path=f"{rule_path}.left")
        return (_number(left) or 0) > (_number(previous) or 0) if operator == "rising" else (_number(left) or 0) < (_number(previous) or 0)
    right = _operand_value(rule["right"], index=index, rows=rows, bars=bars, parameters=parameters, node_id=node_id, rule_id=str(rule.get("id") or ""), path=f"{rule_path}.right")
    if operator in {"crosses_above", "crosses_below"}:
        previous_index = index - lookback
        if previous_index < 0:
            return False
        prev_left = _operand_value(rule["left"], index=previous_index, rows=rows, bars=bars, parameters=parameters, node_id=node_id, rule_id=str(rule.get("id") or ""), path=f"{rule_path}.left")
        prev_right = _operand_value(rule["right"], index=previous_index, rows=rows, bars=bars, parameters=parameters, node_id=node_id, rule_id=str(rule.get("id") or ""), path=f"{rule_path}.right")
        if operator == "crosses_above":
            return (_number(prev_left) or 0) <= (_number(prev_right) or 0) and (_number(left) or 0) > (_number(right) or 0)
        return (_number(prev_left) or 0) >= (_number(prev_right) or 0) and (_number(left) or 0) < (_number(right) or 0)
    if operator == "gt":
        return (_number(left) or 0) > (_number(right) or 0)
    if operator == "gte":
        return (_number(left) or 0) >= (_number(right) or 0)
    if operator == "lt":
        return (_number(left) or 0) < (_number(right) or 0)
    if operator == "lte":
        return (_number(left) or 0) <= (_number(right) or 0)
    if operator == "eq":
        return left == right
    if operator == "neq":
        return left != right
    _fail(f"Unsupported signal rule operator: {operator}", code="signal_rule_dsl_invalid_operator", path=f"{rule_path}.operator", node_id=node_id, rule_id=str(rule.get("id") or ""))


def _operand_value(
    operand: Mapping[str, Any],
    *,
    index: int,
    rows: Sequence[Mapping[str, Any]],
    bars: Sequence[Mapping[str, Any]],
    parameters: Mapping[str, Any],
    node_id: str | None,
    rule_id: str,
    path: str,
) -> Any:
    operand_type = str(operand.get("type") or "").strip().lower()
    if operand_type == "feature":
        ref = str(operand.get("ref") or "").strip()
        return rows[index].get(ref)
    if operand_type == "bar":
        return bars[index].get(str(operand.get("field") or "").strip())
    if operand_type == "constant":
        return operand.get("value")
    if operand_type == "parameter":
        ref = str(operand.get("ref") or "").strip()
        current: Any = parameters
        for token in ref.split("."):
            if isinstance(current, Mapping) and token in current:
                current = current[token]
            else:
                _fail(f"Unknown parameter ref: {ref}", code="signal_rule_dsl_unknown_parameter", path=f"{path}.ref", node_id=node_id, rule_id=rule_id)
        return current
    _fail(f"Unsupported operand type: {operand_type}", code="signal_rule_dsl_invalid_operand", path=f"{path}.type", node_id=node_id, rule_id=rule_id)


def _default_entry_side(direction: str) -> str:
    if direction == "long_only":
        return "long"
    if direction == "short_only":
        return "short"
    return "both"


def _timestamp(row: Mapping[str, Any]) -> str | None:
    value = row.get("timestamp") or row.get("time") or row.get("end") or row.get("start")
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _fail(message: str, *, code: str, path: str, node_id: str | None = None, rule_id: str | None = None) -> None:
    raise SignalRuleEngineDslError(message, code=code, path=path, node_id=node_id, rule_id=rule_id)
