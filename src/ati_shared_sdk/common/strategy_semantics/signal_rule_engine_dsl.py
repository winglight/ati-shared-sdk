"""Vectorized Signal Rule Engine DSL semantics."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any


DSL_VERSION = "signal_rule_engine.dsl.v1"
DSL_V2_VERSION = "signal_rule_engine.dsl.v2"
DSL_V3_VERSION = "signal_rule_engine.dsl.v3"
SUPPORTED_DSL_VERSIONS = frozenset({DSL_VERSION, DSL_V2_VERSION, DSL_V3_VERSION})
SIGNAL_RULE_COMBINE_MODES = frozenset({"all", "any", "n_of_all"})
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
    minimum_matches: int | None
    must_rule_ids: tuple[str, ...]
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
            "decision.signal_rule_engine.config.version must be signal_rule_engine.dsl.v1, signal_rule_engine.dsl.v2, or signal_rule_engine.dsl.v3.",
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
    if version == DSL_V3_VERSION:
        return _compile_signal_rule_engine_v3(
            config,
            available_features=available_features,
            available_bar_fields=available_bar_fields,
            node_id=node_id,
        )
    combine = str(config.get("combine") or "all").strip().lower()
    if combine not in SIGNAL_RULE_COMBINE_MODES:
        _fail(
            "decision.signal_rule_engine.config.combine must be all, any, or n_of_all.",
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
    minimum_matches, must_rule_ids = _compile_match_policy(
        config,
        combine=combine,
        rule_collections=(
            ("config.entryRules", entry_rules),
            ("config.exitRules", exit_rules),
        ),
        direction=direction,
        node_id=node_id,
    )
    if config.get('exitSignalTemplate') is not None:
        _fail('exitSignalTemplate requires signal_rule_engine.dsl.v3.', code='signal_rule_exit_template_version_required', path='config.exitSignalTemplate', node_id=node_id)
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
        _validate_template_side_coverage(signal_template, direction=direction, node_id=node_id)
    elif signal_template:
        _fail("signalTemplate requires signal_rule_engine.dsl.v2.", code="signal_rule_template_version_required", path="config.signalTemplate", node_id=node_id)
    return CompiledSignalRuleEngine(
        config=config,
        entry_rules=tuple(entry_rules),
        exit_rules=tuple(exit_rules),
        direction=direction,
        combine=combine,
        minimum_matches=minimum_matches,
        must_rule_ids=must_rule_ids,
        version=version,
        signal_template=dict(signal_template),
    )


def _compile_match_policy(
    config: Mapping[str, Any],
    *,
    combine: str,
    rule_collections: Sequence[tuple[str, Sequence[Mapping[str, Any]]]],
    direction: str,
    node_id: str | None,
    minimum_key: str = "minimumMatches",
    must_key: str = "must",
    config_path: str = "config",
) -> tuple[int | None, tuple[str, ...]]:
    if combine != "n_of_all":
        for key in (minimum_key, must_key):
            if key in config:
                _fail(
                    f"{config_path}.{key} is only allowed when its combine mode is n_of_all.",
                    code="signal_rule_dsl_match_policy_field_forbidden",
                    path=f"{config_path}.{key}",
                    node_id=node_id,
                )
        return None, ()

    raw_minimum = config.get(minimum_key)
    if isinstance(raw_minimum, bool) or not isinstance(raw_minimum, int) or raw_minimum < 1:
        _fail(
            f"{config_path}.{minimum_key} must be an integer greater than or equal to 1 when combine is n_of_all.",
            code="signal_rule_dsl_invalid_minimum_matches",
            path=f"{config_path}.{minimum_key}",
            node_id=node_id,
        )
    raw_must = config.get(must_key, [])
    if not isinstance(raw_must, Sequence) or isinstance(raw_must, (str, bytes)):
        _fail(
            f"{config_path}.{must_key} must be an array of rule ids when combine is n_of_all.",
            code="signal_rule_dsl_invalid_must",
            path=f"{config_path}.{must_key}",
            node_id=node_id,
        )
    must_rule_ids = tuple(str(value).strip() for value in raw_must)
    if any(not rule_id for rule_id in must_rule_ids) or len(set(must_rule_ids)) != len(must_rule_ids):
        _fail(
            f"{config_path}.{must_key} rule ids must be non-empty and unique.",
            code="signal_rule_dsl_invalid_must",
            path=f"{config_path}.{must_key}",
            node_id=node_id,
        )

    all_rules = [rule for _, rules in rule_collections for rule in rules]
    enabled_by_id = {
        str(rule.get("id") or "").strip(): rule
        for rule in all_rules
        if rule.get("enabled", True) is not False and rule.get("required", True) is not False
    }
    unknown_must = [rule_id for rule_id in must_rule_ids if rule_id not in enabled_by_id]
    if unknown_must:
        _fail(
            f"{config_path}.{must_key} contains unknown or disabled rule ids: {', '.join(unknown_must)}.",
            code="signal_rule_dsl_invalid_must",
            path=f"{config_path}.{must_key}",
            node_id=node_id,
        )

    default_side = _default_entry_side(direction)
    sides = ("long", "short") if default_side == "both" else (default_side,)
    for rules_path, rules in rule_collections:
        enabled_rules = [
            rule
            for rule in rules
            if rule.get("enabled", True) is not False and rule.get("required", True) is not False
        ]
        if not enabled_rules:
            continue
        for side in sides:
            applicable_ids = {
                str(rule.get("id") or "").strip()
                for rule in enabled_rules
                if _rule_applies_to_side(rule, side=side, default_side=default_side)
            }
            if not applicable_ids:
                continue
            if raw_minimum > len(applicable_ids):
                _fail(
                    f"{config_path}.{minimum_key}={raw_minimum} exceeds the {len(applicable_ids)} enabled {side} rule(s) in {rules_path}.",
                    code="signal_rule_dsl_invalid_minimum_matches",
                    path=f"{config_path}.{minimum_key}",
                    node_id=node_id,
                )
            applicable_must_count = sum(1 for rule_id in must_rule_ids if rule_id in applicable_ids)
            if raw_minimum < applicable_must_count:
                _fail(
                    f"{config_path}.{minimum_key} cannot be smaller than the number of applicable {config_path}.{must_key} rules.",
                    code="signal_rule_dsl_invalid_minimum_matches",
                    path=f"{config_path}.{minimum_key}",
                    node_id=node_id,
                )
    return raw_minimum, must_rule_ids


def _rule_applies_to_side(rule: Mapping[str, Any], *, side: str, default_side: str) -> bool:
    rule_side = str(rule.get("side") or default_side).strip().lower()
    return rule_side in {"both", side}


def _feature_set_aliases(group: Mapping[str, Any]) -> tuple[str, ...]:
    raw_aliases = group.get("inputAliases")
    if isinstance(raw_aliases, Sequence) and not isinstance(raw_aliases, (str, bytes)):
        aliases = tuple(str(value).strip() for value in raw_aliases if str(value).strip())
        if aliases:
            return aliases
    alias = str(group.get("inputAlias") or "").strip()
    return (alias,) if alias else ()


def _flattened_values_equal(key: str, left: Any, right: Any) -> bool:
    if left == right:
        return True
    if key in {"timestamp", "time", "start", "end", "eventTime", "availableAt"}:
        try:
            left_time = datetime.fromisoformat(str(left).replace("Z", "+00:00"))
            right_time = datetime.fromisoformat(str(right).replace("Z", "+00:00"))
        except ValueError:
            return False
        return left_time == right_time
    return False


def _compile_signal_rule_engine_v3(
    config: Mapping[str, Any],
    *,
    available_features: Collection[str],
    available_bar_fields: Collection[str],
    node_id: str | None,
) -> CompiledSignalRuleEngine:
    for key in ("combine", "minimumMatches", "must"):
        if key in config:
            _fail(
                f"config.{key} is not used by signal_rule_engine.dsl.v3; configure entryCombine/exitCombine inside each featureSets item.",
                code="signal_rule_v3_top_level_combine_forbidden",
                path=f"config.{key}",
                node_id=node_id,
            )
    anchor_input = str(config.get("anchorInput") or "").strip()
    feature_sets = config.get("featureSets")
    if not anchor_input:
        _fail(
            "signal_rule_engine.dsl.v3 requires anchorInput.",
            code="signal_rule_v3_anchor_required",
            path="config.anchorInput",
            node_id=node_id,
        )
    if not isinstance(feature_sets, Sequence) or isinstance(feature_sets, (str, bytes)) or not feature_sets:
        _fail(
            "signal_rule_engine.dsl.v3 requires non-empty featureSets.",
            code="signal_rule_v3_feature_sets_required",
            path="config.featureSets",
            node_id=node_id,
        )
    direction = str(config.get("direction") or "long_short").strip().lower()
    if direction not in {"long_only", "short_only", "long_short"}:
        _fail(
            "direction must be long_only, short_only, or long_short.",
            code="signal_rule_dsl_invalid_direction",
            path="config.direction",
            node_id=node_id,
        )
    aliases: set[str] = set()
    entry_rule_count = 0
    for index, group in enumerate(feature_sets):
        if not isinstance(group, Mapping):
            _fail(
                "featureSets item must be an object.",
                code="signal_rule_v3_feature_set_invalid",
                path=f"config.featureSets[{index}]",
                node_id=node_id,
            )
        group_aliases = _feature_set_aliases(group)
        if not group_aliases or len(set(group_aliases)) != len(group_aliases) or aliases.intersection(group_aliases):
            _fail(
                "featureSets inputAlias/inputAliases must cover unique, non-empty aliases.",
                code="signal_rule_v3_feature_set_alias_invalid",
                path=f"config.featureSets[{index}].inputAlias",
                node_id=node_id,
            )
        aliases.update(group_aliases)
        enabled_group_rule_count = 0
        for phase in ("entry", "exit"):
            rules = _rules(
                group.get(f"{phase}Rules") or [],
                path=f"config.featureSets[{index}].{phase}Rules",
                node_id=node_id,
                require_enabled=False,
            )
            combine = str(group.get(f"{phase}Combine") or ("all" if phase == "entry" else "any")).strip().lower()
            if combine not in SIGNAL_RULE_COMBINE_MODES:
                _fail(
                    f"{phase}Combine must be all, any, or n_of_all.",
                    code="signal_rule_v3_combine_invalid",
                    path=f"config.featureSets[{index}].{phase}Combine",
                    node_id=node_id,
                )
            _validate_rule_collection(
                rules,
                rules_path=f"config.featureSets[{index}].{phase}Rules",
                available_features=available_features,
                available_bar_fields=available_bar_fields,
                node_id=node_id,
            )
            enabled_rules = [rule for rule in rules if rule.get("enabled", True) is not False]
            _compile_match_policy(
                group,
                combine=combine,
                rule_collections=((f"config.featureSets[{index}].{phase}Rules", rules),),
                direction=direction,
                node_id=node_id,
                minimum_key=f"{phase}MinimumMatches",
                must_key=f"{phase}Must",
                config_path=f"config.featureSets[{index}]",
            )
            enabled_group_rule_count += len(enabled_rules)
            if phase == "entry":
                entry_rule_count += len(enabled_rules)
        if enabled_group_rule_count == 0:
            _fail(
                f"Feature set `{', '.join(group_aliases)}` is connected but has no enabled entry or exit rules.",
                code="signal_rule_v3_feature_set_unused",
                path=f"config.featureSets[{index}]",
                node_id=node_id,
            )
    if entry_rule_count == 0:
        _fail(
            "signal_rule_engine.dsl.v3 requires at least one enabled entry rule.",
            code="signal_rule_dsl_missing_entry_rules",
            path="config.featureSets",
            node_id=node_id,
        )
    if anchor_input not in aliases:
        _fail(
            "anchorInput must reference a featureSets inputAlias.",
            code="signal_rule_v3_anchor_unknown",
            path="config.anchorInput",
            node_id=node_id,
        )
    alignment = config.get("alignment") or {}
    if not isinstance(alignment, Mapping) or str(alignment.get("mode") or "exact").strip().lower() != "exact":
        _fail(
            "signal_rule_engine.dsl.v3 alignment.mode must be exact.",
            code="signal_rule_v3_alignment_invalid",
            path="config.alignment.mode",
            node_id=node_id,
        )
    if str(alignment.get("onMissing") or "unknown").strip().lower() != "unknown":
        _fail(
            "signal_rule_engine.dsl.v3 alignment.onMissing must be unknown.",
            code="signal_rule_v3_alignment_invalid",
            path="config.alignment.onMissing",
            node_id=node_id,
        )
    if str(config.get("unknownPolicy") or "no_signal").strip().lower() != "no_signal":
        _fail(
            "signal_rule_engine.dsl.v3 unknownPolicy must be no_signal.",
            code="signal_rule_v3_unknown_policy_invalid",
            path="config.unknownPolicy",
            node_id=node_id,
        )
    feature_set_combine = config.get("featureSetCombine") or {}
    if not isinstance(feature_set_combine, Mapping):
        _fail(
            "featureSetCombine must be an object.",
            code="signal_rule_v3_combine_invalid",
            path="config.featureSetCombine",
            node_id=node_id,
        )
    for phase, default in (("entry", "all"), ("exit", "any")):
        if str(feature_set_combine.get(phase) or default).strip().lower() not in {"all", "any"}:
            _fail(
                f"featureSetCombine.{phase} must be all or any.",
                code="signal_rule_v3_combine_invalid",
                path=f"config.featureSetCombine.{phase}",
                node_id=node_id,
            )
    signal_template = config.get("signalTemplate") or {}
    if not isinstance(signal_template, Mapping):
        _fail(
            "signalTemplate must be an object.",
            code="signal_rule_template_invalid",
            path="config.signalTemplate",
            node_id=node_id,
        )
    for path, operand in _iter_template_operands(signal_template):
        _validate_operand(
            operand,
            path=f"config.signalTemplate.{path}",
            node_id=node_id,
            rule_id=None,
            available_features=available_features,
            available_bar_fields=available_bar_fields,
        )
    _validate_template_side_coverage(signal_template, direction=direction, node_id=node_id)
    exit_template = config.get('exitSignalTemplate') or {}
    if not isinstance(exit_template, Mapping) or set(exit_template) - {'metadata'}:
        _fail('exitSignalTemplate supports typed metadata only.', code='signal_rule_exit_template_invalid', path='config.exitSignalTemplate', node_id=node_id)
    for path, operand in _iter_template_operands(exit_template):
        _validate_operand(operand, path=f'config.exitSignalTemplate.{path}', node_id=node_id,
            rule_id=None, available_features=available_features, available_bar_fields=available_bar_fields)
    return CompiledSignalRuleEngine(
        config=config,
        entry_rules=(),
        exit_rules=(),
        direction=direction,
        combine="all",
        minimum_matches=None,
        must_rule_ids=(),
        version=DSL_V3_VERSION,
        signal_template=dict(signal_template),
    )


def _validate_rule_collection(
    rules: Sequence[Mapping[str, Any]],
    *,
    rules_path: str,
    available_features: Collection[str],
    available_bar_fields: Collection[str],
    node_id: str | None,
) -> None:
    seen: set[str] = set()
    for index, rule in enumerate(rules):
        rule_id = str(rule.get("id") or "").strip()
        if not rule_id or rule_id in seen:
            _fail(
                "Signal rule id must be present and unique within its feature set.",
                code="signal_rule_dsl_invalid_rule",
                path=f"{rules_path}[{index}].id",
                node_id=node_id,
                rule_id=rule_id or None,
            )
        seen.add(rule_id)
        operator = str(rule.get("operator") or "").strip().lower()
        if operator not in SIGNAL_RULE_ENGINE_DSL_OPERATORS:
            _fail(
                f"Unsupported signal rule operator: {operator or '-'}",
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
    compiled: CompiledSignalRuleEngine | None = None,
) -> SignalRuleEngineEvaluation:
    if config.get("version") == DSL_V3_VERSION:
        _fail(
            "signal_rule_engine.dsl.v3 requires named feature sets.",
            code="signal_rule_v3_named_inputs_required",
            path="features",
            node_id=node_id,
        )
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
    compiled = compiled or compile_signal_rule_engine_config(
        config,
        available_features=available_features,
        node_id=node_id,
    )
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
            minimum_matches=compiled.minimum_matches,
            must_rule_ids=compiled.must_rule_ids,
            default_side=_default_entry_side(compiled.direction),
            node_id=node_id,
            trace_rules=trace_rules,
        )
        for side, matched_ids in entry_matches:
            action = "BUY" if side == "long" else "SELL"
            default_price = _number(row_context.get("close")) or _number(row_context.get("price"))
            template = _materialize_signal_template(
                compiled.signal_template,
                side=side,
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
            minimum_matches=compiled.minimum_matches,
            must_rule_ids=compiled.must_rule_ids,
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
        rule_traces={
            "dslVersion": compiled.version,
            "combine": compiled.combine,
            "minimumMatches": compiled.minimum_matches,
            "must": list(compiled.must_rule_ids),
            "ruleResults": trace_rules,
        },
        stats={"bars": len(bar_rows), "signals": len(signals), "rules": len(compiled.entry_rules) + len(compiled.exit_rules)},
    )


def evaluate_signal_rule_engine_feature_sets_vectorized(
    feature_sets: Mapping[str, Sequence[Mapping[str, Any]]],
    bars: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any],
    *,
    symbol: str | None,
    timeframe: str | None,
    parameters: Mapping[str, Any] | None = None,
    runtime_mode: str = "backtest",
    node_id: str | None = None,
    compiled: CompiledSignalRuleEngine | None = None,
) -> SignalRuleEngineEvaluation:
    if config.get("version") != DSL_V3_VERSION:
        _fail(
            "Named feature-set evaluation requires signal_rule_engine.dsl.v3.",
            code="signal_rule_v3_version_required",
            path="config.version",
            node_id=node_id,
        )
    rows_by_alias = {
        str(alias): [dict(item) for item in rows if isinstance(item, Mapping)]
        for alias, rows in feature_sets.items()
    }
    available = {key for rows in rows_by_alias.values() for row in rows for key in row}
    compiled = compiled or compile_signal_rule_engine_config(
        config,
        available_features=available,
        node_id=node_id,
    )
    anchor_alias = str(config.get("anchorInput") or "").strip()
    anchor_rows = rows_by_alias.get(anchor_alias)
    if not anchor_rows:
        _fail(
            f"Missing or empty anchor feature set: {anchor_alias}",
            code="signal_rule_v3_anchor_missing",
            path="features",
            node_id=node_id,
        )
    bar_rows = [dict(item) for item in bars if isinstance(item, Mapping)]
    if not bar_rows:
        bar_rows = [dict(item) for item in anchor_rows]
    if len(bar_rows) != len(anchor_rows):
        _fail(
            "Anchor feature row count must match bar count.",
            code="signal_rule_dsl_series_length_mismatch",
            path=f"features.{anchor_alias}",
            node_id=node_id,
        )
    expected_timestamps = [_timestamp(row) for row in anchor_rows]
    expected_symbol = {str(row.get("symbol") or symbol or "") for row in anchor_rows}
    for alias, rows in rows_by_alias.items():
        if len(rows) != len(anchor_rows):
            _fail(
                f"Feature set `{alias}` row count must match anchor `{anchor_alias}`.",
                code="signal_rule_v3_alignment_mismatch",
                path=f"features.{alias}",
                node_id=node_id,
            )
        if [_timestamp(row) for row in rows] != expected_timestamps:
            _fail(
                f"Feature set `{alias}` timestamps must exactly match anchor `{anchor_alias}`.",
                code="signal_rule_v3_alignment_mismatch",
                path=f"features.{alias}",
                node_id=node_id,
            )
        symbols = {str(row.get("symbol") or symbol or "") for row in rows}
        if symbols != expected_symbol:
            _fail(
                f"Feature set `{alias}` symbol must match anchor `{anchor_alias}`.",
                code="signal_rule_v3_symbol_mismatch",
                path=f"features.{alias}.symbol",
                node_id=node_id,
            )
    configured_groups = list(config.get("featureSets") or [])
    configured_aliases = {
        alias
        for group in configured_groups
        if isinstance(group, Mapping)
        for alias in _feature_set_aliases(group)
    }
    if configured_aliases != set(rows_by_alias):
        _fail(
            "Connected feature aliases must exactly match config.featureSets inputAlias values.",
            code="signal_rule_v3_feature_set_mismatch",
            path="features",
            node_id=node_id,
        )
    for group_index, group in enumerate(configured_groups):
        group_aliases = _feature_set_aliases(group)
        alias_features = {
            key
            for alias in group_aliases
            for row in rows_by_alias[alias]
            for key in row
        }
        for phase in ("entry", "exit"):
            rules = _rules(
                group.get(f"{phase}Rules") or [],
                path=f"config.featureSets[{group_index}].{phase}Rules",
                node_id=node_id,
                require_enabled=False,
            )
            _validate_rule_collection(
                rules,
                rules_path=f"config.featureSets[{group_index}].{phase}Rules",
                available_features=alias_features,
                available_bar_fields=DEFAULT_BAR_FIELDS,
                node_id=node_id,
            )
    params = parameters or {}
    trace_rules: dict[str, Any] = {}
    signals: list[dict[str, Any]] = []
    direction_side = _default_entry_side(compiled.direction)
    sides = ["long", "short"] if direction_side == "both" else [direction_side]
    phase_combine = config.get("featureSetCombine") or {}
    total_rules = sum(
        len(
            [
                rule
                for rule in _rules(
                    group.get(f"{phase}Rules") or [],
                    path=f"config.featureSets[{group_index}].{phase}Rules",
                    node_id=node_id,
                    require_enabled=False,
                )
                if rule.get("enabled", True) is not False
            ]
        )
        for group_index, group in enumerate(configured_groups)
        for phase in ("entry", "exit")
    )
    flattened_rows_by_group: list[tuple[str, list[dict[str, Any]]]] = []
    for group in configured_groups:
        group_aliases = _feature_set_aliases(group)
        group_key = "+".join(group_aliases)
        if len(group_aliases) == 1:
            # rows_by_alias already owns independent row dictionaries. A single
            # input has no cross-alias collisions and needs no second flattening
            # copy; multi-input groups retain the full collision checks below.
            flattened_rows_by_group.append((group_key, rows_by_alias[group_aliases[0]]))
            continue
        group_rows: list[dict[str, Any]] = []
        for row_index in range(len(anchor_rows)):
            merged: dict[str, Any] = {}
            for input_alias in group_aliases:
                for key, value in rows_by_alias[input_alias][row_index].items():
                    previous = merged.get(key)
                    if key in merged and previous is not None and value is not None and not _flattened_values_equal(key, previous, value):
                        _fail(
                            f"Feature `{key}` has conflicting values while flattening inputs {', '.join(group_aliases)}.",
                            code="signal_rule_v3_feature_collision",
                            path=f"features.{input_alias}.{key}",
                            node_id=node_id,
                        )
                    if key not in merged or previous is None:
                        merged[key] = value
            group_rows.append(merged)
        flattened_rows_by_group.append((group_key, group_rows))
    for index, anchor_row in enumerate(anchor_rows):
        for phase in ("entry", "exit"):
            group_results: dict[str, dict[str, tuple[bool, list[str]]]] = {side: {} for side in sides}
            for group_index, group in enumerate(configured_groups):
                group_aliases = _feature_set_aliases(group)
                alias, group_rows = flattened_rows_by_group[group_index]
                rules = _rules(
                    group.get(f"{phase}Rules") or [],
                    path=f"config.featureSets[{group_index}].{phase}Rules",
                    node_id=node_id,
                    require_enabled=False,
                )
                enabled_rules = [rule for rule in rules if rule.get("enabled", True) is not False]
                if not enabled_rules:
                    continue
                matches, _ = _evaluate_rules(
                    rules,
                    rules_path=f"config.featureSets[{group_index}].{phase}Rules",
                    index=index,
                    rows=group_rows,
                    bars=bar_rows,
                    parameters=params,
                    combine=str(group.get(f"{phase}Combine") or ("all" if phase == "entry" else "any")).strip().lower(),
                    minimum_matches=(
                        int(group[f"{phase}MinimumMatches"])
                        if str(group.get(f"{phase}Combine") or "").strip().lower() == "n_of_all"
                        else None
                    ),
                    must_rule_ids=(
                        tuple(str(rule_id) for rule_id in group.get(f"{phase}Must", []))
                        if str(group.get(f"{phase}Combine") or "").strip().lower() == "n_of_all"
                        else ()
                    ),
                    default_side=direction_side,
                    node_id=node_id,
                    trace_rules=trace_rules,
                )
                matches_by_side = {side: ids for side, ids in matches}
                for side in sides:
                    # A feature-set group participates only for directions for
                    # which it owns an enabled rule. Treating a long-only group
                    # as `False` for short (and vice versa) makes
                    # featureSetCombine=all mutually block every direction.
                    if not any(
                        _rule_applies_to_side(rule, side=side, default_side=direction_side)
                        for rule in enabled_rules
                    ):
                        continue
                    group_results[side][alias] = (
                        side in matches_by_side,
                        [f"{alias}:{rule_id}" for rule_id in matches_by_side.get(side, [])],
                    )
            combine = str(phase_combine.get(phase) or ("all" if phase == "entry" else "any")).strip().lower()
            for side in sides:
                applicable = list(group_results[side].values())
                if not applicable:
                    continue
                passed = all(item[0] for item in applicable) if combine == "all" else any(item[0] for item in applicable)
                if not passed:
                    continue
                matched_ids = [rule_id for _, ids in applicable for rule_id in ids]
                row_context = {**bar_rows[index], **anchor_row}
                regime_context: dict[str, Any] = {}
                for rows in rows_by_alias.values():
                    source_row = rows[index]
                    for key in (
                        "marketRegime",
                        "trendDirection",
                        "directionalityScore",
                        "volatilityScore",
                        "marketRegimeConfidence",
                    ):
                        if key in source_row:
                            regime_context[key] = source_row[key]
                action = ("BUY" if side == "long" else "SELL") if phase == "entry" else (
                    "EXIT_LONG" if side == "long" else "EXIT_SHORT"
                )
                price = _number(row_context.get("close")) or _number(row_context.get("price"))
                template = (
                    _materialize_signal_template(
                        compiled.signal_template if phase == 'entry' else (compiled.config.get('exitSignalTemplate') or {}),
                        side=side,
                        index=index,
                        rows=anchor_rows,
                        bars=bar_rows,
                        parameters=params,
                        node_id=node_id,
                    )
                )
                template_price = _number(template.pop("entryPrice", None)) if template else None
                if template_price is not None:
                    price = template_price
                signals.append(
                    {
                        "timestamp": _timestamp(row_context),
                        "barIndex": index,
                        "symbol": row_context.get("symbol") or symbol,
                        "timeframe": row_context.get("timeframe") or timeframe,
                        "action": action,
                        "side": side,
                        "price": price,
                        "entryPrice": price,
                        "confidence": 1,
                        "reason": ",".join(matched_ids),
                        "matchedRuleIds": matched_ids,
                        "replaySource": DSL_V3_VERSION.replace(".", "_"),
                        **regime_context,
                        **template,
                    }
                )
    mode = str(runtime_mode or "").strip().lower()
    latest_index = len(anchor_rows) - 1
    runtime_signals = [item for item in signals if mode != "backtest" and item.get("barIndex") == latest_index]
    return SignalRuleEngineEvaluation(
        signals=signals,
        runtime_signals=runtime_signals,
        latest_signal=runtime_signals[-1] if runtime_signals else None,
        feature_rows=anchor_rows,
        rule_traces={
            "dslVersion": DSL_V3_VERSION,
            "anchorInput": anchor_alias,
            "featureSetCombine": dict(phase_combine),
            "ruleResults": trace_rules,
        },
        stats={
            "bars": len(anchor_rows),
            "signals": len(signals),
            "rules": total_rules,
            "featureSets": len(rows_by_alias),
        },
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


def _feature_reference_key(ref: str, fields: Collection[str]) -> str:
    """Resolve an explicit feature namespace without rewriting saved rules.

    Exact field names always win, including legacy names containing a dot.
    Only the documented feature namespace may qualify an existing row field.
    """
    if ref in fields:
        return ref
    if ref.startswith("feature.") and ref[8:] in fields:
        return ref[8:]
    return ref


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
        if _feature_reference_key(ref, available_features) not in available_features:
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
    entry_price_by_side = template.get("entryPriceBySide")
    if entry_price_by_side is not None:
        if entry_price is not None:
            _fail(
                "signalTemplate.entryPrice and entryPriceBySide are mutually exclusive.",
                code="signal_rule_template_invalid",
                path="config.signalTemplate.entryPriceBySide",
            )
        if not isinstance(entry_price_by_side, Mapping) or not entry_price_by_side:
            _fail(
                "signalTemplate.entryPriceBySide must be a non-empty object.",
                code="signal_rule_template_invalid",
                path="config.signalTemplate.entryPriceBySide",
            )
        invalid_sides = sorted(str(side) for side in entry_price_by_side if str(side) not in {"long", "short"})
        if invalid_sides:
            _fail(
                "signalTemplate.entryPriceBySide supports only long and short.",
                code="signal_rule_template_invalid",
                path="config.signalTemplate.entryPriceBySide",
            )
        for side, operand in entry_price_by_side.items():
            if not isinstance(operand, Mapping):
                _fail(
                    "signalTemplate.entryPriceBySide values must be operands.",
                    code="signal_rule_template_invalid",
                    path=f"config.signalTemplate.entryPriceBySide.{side}",
                )
            operands.append((f"entryPriceBySide.{side}", operand))
    for section in ("referenceLevels", "metadata"):
        values = template.get(section) or {}
        if not isinstance(values, Mapping):
            _fail(f"signalTemplate.{section} must be an object.", code="signal_rule_template_invalid", path=f"config.signalTemplate.{section}")
        for key, operand in values.items():
            if not isinstance(operand, Mapping):
                _fail("Signal template value must be an operand.", code="signal_rule_template_invalid", path=f"config.signalTemplate.{section}.{key}")
            operands.append((f"{section}.{key}", operand))
    return operands


def _validate_template_side_coverage(
    template: Mapping[str, Any],
    *,
    direction: str,
    node_id: str | None,
) -> None:
    entry_price_by_side = template.get("entryPriceBySide")
    if not isinstance(entry_price_by_side, Mapping):
        return
    required_sides = {
        "long_only": {"long"},
        "short_only": {"short"},
        "long_short": {"long", "short"},
    }[direction]
    missing = sorted(required_sides - set(entry_price_by_side))
    if missing:
        _fail(
            "signalTemplate.entryPriceBySide must define every enabled direction: "
            + ", ".join(missing)
            + ".",
            code="signal_rule_template_invalid",
            path="config.signalTemplate.entryPriceBySide",
            node_id=node_id,
        )


def _materialize_signal_template(
    template: Mapping[str, Any],
    *,
    side: str,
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
    entry_price_by_side = template.get("entryPriceBySide")
    if isinstance(entry_price_by_side, Mapping):
        side_operand = entry_price_by_side.get(side)
        if isinstance(side_operand, Mapping):
            output["entryPrice"] = _operand_value(
                side_operand,
                index=index,
                rows=rows,
                bars=bars,
                parameters=parameters,
                node_id=node_id,
                rule_id="signalTemplate",
                path=f"config.signalTemplate.entryPriceBySide.{side}",
            )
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
    minimum_matches: int | None,
    must_rule_ids: Sequence[str],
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
        applicable_results: dict[str, bool] = {}
        required_applicable_results: dict[str, bool] = {}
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
            applicable_results[rule_id] = passed
            if rule.get("required", True) is False:
                optional_results.append(passed)
                if passed:
                    matched_ids.append(rule_id)
                else:
                    failed_optional_ids.append(rule_id)
            else:
                required_results.append(passed)
                required_applicable_results[rule_id] = passed
                if passed:
                    matched_ids.append(rule_id)
        if combine == "n_of_all":
            applicable_must = [rule_id for rule_id in must_rule_ids if rule_id in required_applicable_results]
            passed_count = sum(1 for passed in required_applicable_results.values() if passed)
            required_passed = not required_applicable_results or (
                minimum_matches is not None
                and passed_count >= minimum_matches
                and all(required_applicable_results[rule_id] for rule_id in applicable_must)
            )
            failed_optional_ids = [
                rule_id
                for rule_id, passed in applicable_results.items()
                if not passed and rule_id not in applicable_must
            ]
        else:
            required_passed = not required_results or (all(required_results) if combine == "all" else any(required_results))
        if applicable_results and required_passed:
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
        if isinstance(left, bool) and isinstance(previous, bool):
            return (left and not previous) if operator == "rising" else (previous and not left)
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
        return rows[index].get(_feature_reference_key(ref, rows[index]))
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
    value = (
        row.get("timestamp")
        or row.get("eventTime")
        or row.get("time")
        or row.get("end")
        or row.get("start")
    )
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
