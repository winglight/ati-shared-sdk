"""Canonical normalization for every AI/manual Workflow generation path."""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import Any

from .risk_ee_spec import (
    get_strategy_risk_rule_registry,
    normalize_strategy_risk_rule_params,
    resolve_ee_rule_semantic,
)
from .spec_layering import validate_strategy_v3_specs
from .workflow_runtime.llm_contract import WORKFLOW_LLM_CONTRACT_VERSION


WORKFLOW_GENERATION_MODULE = "agents_strategy_studio_v2_workflow_generation"
STRATEGY_AUDIT_WORKFLOW_GENERATION_MODULE = "strategy_audit_workflow_generation"
WORKFLOW_GENERATION_TEMPLATE_ID = "agents-strategy-studio-v2-workflow-generation-default"
WORKFLOW_GENERATION_CONTRACT_VERSION = WORKFLOW_LLM_CONTRACT_VERSION

_EXIT_SEMANTIC_ALIASES = {
    # Early Strategy Audit recovery payloads used this narrower label for the
    # same close-only reverse-signal behavior. Runtime execution has one
    # canonical semantic, so normalize the alias before strict compilation.
    "reverse_signal.close": "reverse_signal.reduce_then_close",
    "reverse_signal.close_position": "reverse_signal.reduce_then_close",
}

_RISK_RULE_TYPE_ALIASES = {
    "timewindowgate": "time_window_gate",
    "tradingwindow": "time_window_gate",
    "cooldownafterrealizedloss": "cooldown_after_realized_loss",
    "dailytradelimit": "daily_trade_limit",
    "maxtradesperday": "daily_trade_limit",
    "maxorderquantity": "max_order_quantity",
    "maxnotional": "max_notional",
    "maxriskpertrade": "max_risk_per_trade",
    "riskpertrade": "max_risk_per_trade",
    "maxsymbolposition": "max_symbol_position",
    "positionsinglesymbolquantity": "max_symbol_position",
    "maxpositionage": "max_position_age",
    "maxunrealizedloss": "max_unrealized_loss",
}

_NON_EXECUTABLE_LEGACY_RISK_RULE_TYPES = {
    # These generated rules express sizing/advisory semantics that cannot be
    # converted to the registered absolute-amount or maximum-quantity rules
    # without changing their meaning.
    "orderquantityminimum",
    "orderriskpercentequity",
    "orderriskmaxaccountrisk",
    "orderriskfraction",
}

_LEGACY_RISK_SCHEMA_VERSIONS = {
    "",
    "risk.v2",
    # Early AI Workflow responses used this non-canonical label while still
    # emitting the bounded legacy type/enabled/params rule shape.
    "risk_management_spec.v3",
}


def _risk_token(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").strip().lower())


def _legacy_risk_rule_type(rule: Mapping[str, Any]) -> str:
    raw_type = str(rule.get("ruleType") or rule.get("type") or "").strip()
    token = _risk_token(raw_type)
    registry = get_strategy_risk_rule_registry()
    canonical_by_token = {_risk_token(key): key for key in registry}
    if token in canonical_by_token:
        return canonical_by_token[token]
    if all(marker in token for marker in ("symbol", "position", "quantity")) and (
        "single" in token or "max" in token
    ):
        return "max_symbol_position"
    if token == "quantitylessthan":
        hint = _risk_token(
            " ".join(
                str(rule.get(key) or "")
                for key in ("ruleId", "name", "appliesTo", "subjectScope", "scope")
            )
        )
        if any(marker in hint for marker in ("position", "singleopen", "alreadyopen")):
            return "max_symbol_position"
        return "max_order_quantity"
    resolved = _RISK_RULE_TYPE_ALIASES.get(token)
    if resolved is None:
        raise ValueError(
            "Legacy riskSpec rule cannot be migrated because its executable type is unknown: "
            f"{raw_type or '<missing>'}."
        )
    return resolved


def _legacy_risk_params(rule_type: str, rule: Mapping[str, Any]) -> dict[str, Any]:
    registry = get_strategy_risk_rule_registry()
    contract = registry[rule_type]
    raw_params = rule.get("params")
    params = copy.deepcopy(dict(raw_params)) if isinstance(raw_params, Mapping) else {}
    required_param = str(contract["requiredParam"])
    if required_param not in params:
        aliases = {
            "maxTradesPerDay": ("maxTrades", "tradesPerDay", "value", "limit", "threshold"),
            "maxQuantity": (
                "quantityLessThan",
                "maxOrderQuantity",
                "quantity",
                "value",
                "limit",
                "threshold",
            ),
            "maxNotional": ("notional", "value", "limit", "threshold"),
            "maxRiskPerTrade": ("riskPerTrade", "riskAmount", "value", "limit", "threshold"),
            "maxSymbolPosition": (
                "quantityLessThan",
                "maxPosition",
                "maxQuantity",
                "quantity",
                "value",
                "limit",
                "threshold",
            ),
            "maxAgeSeconds": (
                "maxPositionAgeSeconds",
                "maxAge",
                "seconds",
                "value",
                "limit",
                "threshold",
            ),
            "maxUnrealizedLoss": ("maxLoss", "unrealizedLoss", "value", "limit", "threshold"),
            "cooldownSeconds": ("seconds", "cooldown", "value"),
        }.get(required_param, ())
        lookup = {
            _risk_token(key): value for source in (params, rule) for key, value in source.items()
        }
        for alias in aliases:
            if _risk_token(alias) in lookup:
                params[required_param] = lookup[_risk_token(alias)]
                for key in tuple(params):
                    if key != required_param and _risk_token(key) == _risk_token(alias):
                        params.pop(key, None)
                break
    params = normalize_strategy_risk_rule_params(rule_type, params)
    required_value = params.get(required_param)
    if rule_type == "time_window_gate":
        if not isinstance(required_value, list) or not required_value:
            raise ValueError("Legacy time_window_gate requires at least one executable window.")
    elif (
        isinstance(required_value, bool)
        or not isinstance(required_value, (int, float))
        or required_value <= 0
    ):
        raise ValueError(
            f"Legacy {rule_type} requires a positive {required_param} before migration."
        )
    return params


def migrate_risk_overlay_to_v3(
    value: Mapping[str, Any],
    *,
    migration_warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Migrate the bounded legacy Risk shape emitted by older Workflow prompts."""

    payload = copy.deepcopy(dict(value))
    schema_version = str(payload.get("schemaVersion") or "").strip()
    if schema_version == "strategy-risk-overlay.v3":
        # V3 is a strict contract, not a migration hint. A document that
        # advertises V3 but contains legacy type/enabled rules must fail V3
        # validation so new LLM generation cannot rely on post-hoc repair.
        return payload
    if schema_version not in _LEGACY_RISK_SCHEMA_VERSIONS:
        return payload
    rules = payload.get("rules")
    if not isinstance(rules, list):
        raise ValueError(
            "Legacy riskSpec.rules must be an array before migration to strategy-risk-overlay.v3."
        )

    migrated_rules: list[dict[str, Any]] = []
    for index, item in enumerate(rules):
        if not isinstance(item, Mapping):
            raise ValueError(f"Legacy riskSpec.rules[{index}] must be an object.")
        if item.get("enabled") is False:
            continue
        rule = dict(item)
        raw_type = str(rule.get("ruleType") or rule.get("type") or "").strip()
        if _risk_token(raw_type) in _NON_EXECUTABLE_LEGACY_RISK_RULE_TYPES:
            if migration_warnings is not None:
                migration_warnings.append(
                    "Omitted non-executable legacy risk rule "
                    f"{raw_type}: no semantics-preserving Strategy Risk V3 mapping exists."
                )
            continue
        rule_type = _legacy_risk_rule_type(rule)
        contract = get_strategy_risk_rule_registry()[rule_type]
        migrated_rules.append(
            {
                "ruleId": str(rule.get("ruleId") or rule_type).strip(),
                "ruleType": rule_type,
                "subjectScope": contract["subjectScope"],
                "phase": contract["phase"],
                "action": "block",
                "hardConstraint": True,
                "params": _legacy_risk_params(rule_type, rule),
            }
        )
    return {"schemaVersion": "strategy-risk-overlay.v3", "rules": migrated_rules}


def strategy_v3_workflow_runtime_defaults() -> dict[str, Any]:
    """Return the one canonical safe baseline used when generation omits a SPEC."""

    return {
        "runtimeSpecs": {
            "riskSpec": {
                "schemaVersion": "strategy-risk-overlay.v3",
                "rules": [
                    {
                        "ruleId": "daily_trade_limit",
                        "ruleType": "daily_trade_limit",
                        "subjectScope": "strategy_portfolio",
                        "phase": "pre_trade",
                        "action": "block",
                        "hardConstraint": True,
                        "params": {"maxTradesPerDay": 5},
                    },
                    {
                        "ruleId": "max_order_quantity",
                        "ruleType": "max_order_quantity",
                        "subjectScope": "order_intent",
                        "phase": "pre_trade",
                        "action": "block",
                        "hardConstraint": True,
                        "params": {"maxQuantity": 1},
                    },
                    {
                        "ruleId": "max_symbol_position",
                        "ruleType": "max_symbol_position",
                        "subjectScope": "position_group",
                        "phase": "pre_trade",
                        "action": "block",
                        "hardConstraint": True,
                        "params": {"maxSymbolPosition": 2},
                    },
                ],
            },
            "eeSpec": {
                "schemaVersion": "strategy-exit-lifecycle.v3",
                "rules": [
                    {
                        "ruleId": "hard_stop.atr_multiple",
                        "layer": "risk",
                        "semantic": "hard_stop.atr_multiple",
                        "enabled": True,
                        "triggerParams": {
                            "mode": "atr_multiple",
                            "unit": "atr",
                            "value": 1.0,
                            "atrPeriod": 14,
                        },
                    },
                    {
                        "ruleId": "take_profit.rr",
                        "layer": "profit",
                        "semantic": "take_profit.rr",
                        "enabled": True,
                        "triggerParams": {"mode": "risk_reward", "rr": 2.0},
                    },
                ],
            },
            "orderSpec": {
                "schemaVersion": "strategy-execution-preference.v3",
                "preferences": [
                    {
                        "preferenceType": "order_style",
                        "sourcePath": "orderSpec.defaults.orderType",
                        "value": "market",
                    },
                    {
                        "preferenceType": "time_in_force",
                        "sourcePath": "orderSpec.defaults.timeInForce",
                        "value": "DAY",
                    },
                    {
                        "preferenceType": "order_style",
                        "sourcePath": "orderSpec.entry.mode",
                        "value": "MARKET",
                    },
                    {
                        "preferenceType": "order_style",
                        "sourcePath": "orderSpec.exit.mode",
                        "value": "MARKET",
                    },
                ],
            },
        },
        "simulationSpec": {
            "schemaVersion": "strategy-validation-requirements.v3",
            "requirements": [],
        },
    }


def _exit_layer(semantic: str) -> str:
    if semantic.startswith(
        (
            "take_profit.",
            "partial_take_profit.",
            "break_even.",
            "trailing_stop.",
            "profit_giveback.",
        )
    ):
        return "profit"
    if semantic.startswith(
        ("reverse_signal.", "trend_invalidation.", "emergency_exit.", "session_close.")
    ):
        return "state"
    return "risk"


def migrate_exit_lifecycle_to_v3(value: Mapping[str, Any]) -> dict[str, Any]:
    """Migrate known EE shapes and aliases without inventing semantics."""

    payload = copy.deepcopy(dict(value))
    rules = payload.get("rules")
    if not isinstance(rules, list):
        raise ValueError(
            "Legacy eeSpec.rules must be an array before migration to strategy-exit-lifecycle.v3."
        )

    migrated_rules: list[dict[str, Any]] = []
    for index, item in enumerate(rules):
        if not isinstance(item, Mapping):
            raise ValueError(f"Legacy eeSpec.rules[{index}] must be an object.")
        rule = dict(item)
        raw_type = str(rule.get("semantic") or rule.get("type") or "").strip()
        semantic = (
            raw_type if "." in raw_type else resolve_ee_rule_semantic(raw_type, rule.get("params"))
        )
        semantic = _EXIT_SEMANTIC_ALIASES.get(semantic, semantic)
        if not semantic:
            raise ValueError(
                f"Legacy eeSpec.rules[{index}] cannot be migrated because its executable semantic is unknown."
            )
        params = rule.get("triggerParams")
        if not isinstance(params, Mapping):
            params = rule.get("params")
        trigger_params = copy.deepcopy(dict(params)) if isinstance(params, Mapping) else {}
        if semantic == "trailing_stop.atr" and "atrMultiple" not in trigger_params:
            for alias in ("atrMultiplier", "atr_multiplier", "multiplier"):
                if alias in trigger_params:
                    trigger_params["atrMultiple"] = trigger_params.pop(alias)
                    break
        if semantic == "hard_stop.reference_price":
            offset_feature = _risk_token(trigger_params.get("offsetFeature"))
            offset_multiplier = trigger_params.get("offsetMultiplier")
            if (
                offset_feature.startswith("atr")
                and isinstance(offset_multiplier, (int, float))
                and not isinstance(offset_multiplier, bool)
                and offset_multiplier > 0
            ):
                atr_period_match = re.search(r"(\d+)", offset_feature)
                semantic = "hard_stop.atr_multiple"
                trigger_params = {
                    "mode": "atr_multiple",
                    "unit": "atr",
                    "value": offset_multiplier,
                    "atrPeriod": int(atr_period_match.group(1)) if atr_period_match else 14,
                    "orderType": trigger_params.get("trigger", "stop_market"),
                }
        migrated_rules.append(
            {
                "ruleId": str(rule.get("ruleId") or semantic).strip(),
                "layer": str(rule.get("layer") or _exit_layer(semantic)).strip(),
                "semantic": semantic,
                "enabled": rule.get("enabled", True) is not False,
                "triggerParams": trigger_params,
            }
        )
    return {
        "schemaVersion": "strategy-exit-lifecycle.v3",
        "rules": migrated_rules,
    }


def migrate_order_preference_to_v3(
    value: Mapping[str, Any],
    *,
    migration_warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Migrate bounded legacy entry/exit order shapes emitted by prompts."""

    payload = copy.deepcopy(dict(value))
    schema_version = str(payload.get("schemaVersion") or "").strip()
    if schema_version == "strategy-execution-preference.v3":
        return payload
    if schema_version not in {
        "",
        "order.v2",
        "order_spec.v3",
        "strategy-order-policy.v1",
    }:
        return payload

    preferences: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    def add(preference_type: str, source_path: str, raw_value: Any) -> None:
        if raw_value in (None, "") or source_path in seen_paths:
            return
        seen_paths.add(source_path)
        preferences.append(
            {
                "preferenceType": preference_type,
                "sourcePath": source_path,
                "value": raw_value,
            }
        )

    defaults = payload.get("defaults")
    if isinstance(defaults, Mapping):
        add("order_style", "orderSpec.defaults.orderType", defaults.get("orderType"))
        add("time_in_force", "orderSpec.defaults.timeInForce", defaults.get("timeInForce"))
    for section_name in ("entry", "exit"):
        section = payload.get(section_name)
        if not isinstance(section, Mapping):
            continue
        add(
            "order_style",
            f"orderSpec.{section_name}.mode",
            section.get("mode", section.get("orderType")),
        )
        add(
            "time_in_force",
            f"orderSpec.{section_name}.timeInForce",
            section.get("timeInForce"),
        )
    if migration_warnings is not None:
        migration_warnings.append(
            f"Migrated legacy {schema_version or 'unversioned'} order settings; "
            "non-execution metadata was omitted."
        )
    return {
        "schemaVersion": "strategy-execution-preference.v3",
        "preferences": preferences,
    }


def migrate_validation_requirements_to_v3(
    value: Mapping[str, Any],
    *,
    migration_warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Normalize early generated simulation metadata to the v3 requirement envelope."""

    payload = copy.deepcopy(dict(value))
    schema_version = str(payload.get("schemaVersion") or "").strip()
    if schema_version == "strategy-validation-requirements.v3":
        return payload
    if schema_version not in {"", "simulation.v2", "simulation_spec.v3"}:
        return payload
    if migration_warnings is not None:
        migration_warnings.append(
            f"Migrated legacy {schema_version or 'unversioned'} simulation settings; "
            "the registered Research Plan remains authoritative."
        )
    return {
        "schemaVersion": "strategy-validation-requirements.v3",
        "requirements": [],
    }


def materialize_strategy_v3_runtime_specs(
    workflow: Mapping[str, Any],
    *,
    defaults: Mapping[str, Any],
) -> dict[str, Any]:
    """Preserve generated settings, fill only missing specs, migrate, then validate."""

    materialized = copy.deepcopy(dict(workflow))
    if str(materialized.get("specLayeringMode") or "").strip() != "strategy_v3":
        return materialized

    metadata = materialized.get("metadata")
    normalized_metadata = copy.deepcopy(dict(metadata)) if isinstance(metadata, Mapping) else {}
    normalized_metadata["workflowGenerationContractVersion"] = WORKFLOW_GENERATION_CONTRACT_VERSION
    materialized["metadata"] = normalized_metadata

    default_runtime = defaults.get("runtimeSpecs")
    if not isinstance(default_runtime, Mapping):
        raise ValueError("Canonical Workflow defaults are missing runtimeSpecs.")
    supplied_runtime = materialized.get("runtimeSpecs")
    runtime = copy.deepcopy(dict(supplied_runtime)) if isinstance(supplied_runtime, Mapping) else {}
    for key in ("riskSpec", "eeSpec", "orderSpec"):
        supplied = runtime.get(key)
        if not isinstance(supplied, Mapping) or not supplied:
            fallback = default_runtime.get(key)
            if not isinstance(fallback, Mapping) or not fallback:
                raise ValueError(f"Canonical Workflow defaults are missing runtimeSpecs.{key}.")
            runtime[key] = copy.deepcopy(dict(fallback))
    migration_warnings: list[str] = []
    runtime["riskSpec"] = migrate_risk_overlay_to_v3(
        runtime["riskSpec"], migration_warnings=migration_warnings
    )
    if migration_warnings and not runtime["riskSpec"]["rules"]:
        runtime["riskSpec"] = copy.deepcopy(dict(default_runtime["riskSpec"]))
    if migration_warnings:
        normalized_metadata["workflowGenerationMigrationWarnings"] = migration_warnings
    runtime["eeSpec"] = migrate_exit_lifecycle_to_v3(runtime["eeSpec"])
    runtime["orderSpec"] = migrate_order_preference_to_v3(
        runtime["orderSpec"], migration_warnings=migration_warnings
    )
    materialized["runtimeSpecs"] = runtime

    simulation = materialized.get("simulationSpec")
    if not isinstance(simulation, Mapping) or not simulation:
        default_simulation = defaults.get("simulationSpec")
        if not isinstance(default_simulation, Mapping) or not default_simulation:
            raise ValueError("Canonical Workflow defaults are missing simulationSpec.")
        materialized["simulationSpec"] = copy.deepcopy(dict(default_simulation))
    else:
        materialized["simulationSpec"] = migrate_validation_requirements_to_v3(
            simulation, migration_warnings=migration_warnings
        )
    if migration_warnings:
        normalized_metadata["workflowGenerationMigrationWarnings"] = migration_warnings

    validate_strategy_v3_specs(
        risk_spec=runtime["riskSpec"],
        ee_spec=runtime["eeSpec"],
        order_spec=runtime["orderSpec"],
        simulation_spec=materialized["simulationSpec"],
    )
    return materialized


def merge_generated_workflow_with_template(
    workflow: Mapping[str, Any],
    *,
    template: Mapping[str, Any],
    workflow_id: str,
    workflow_name: str,
) -> dict[str, Any]:
    """Merge one generated Workflow using the latest shared generation contract."""

    merged = copy.deepcopy(dict(template))
    for key, value in workflow.items():
        merged[key] = copy.deepcopy(value)
    merged["workflowId"] = workflow_id
    merged["name"] = workflow_name
    # Risk/EE/Order are server-owned for a new Workflow.  The LLM emits the core
    # graph only; accepting same-named generated fields would reintroduce schema
    # drift and make prompt text an undeclared runtime authority.
    merged["runtimeSpecs"] = copy.deepcopy(dict(template["runtimeSpecs"]))
    merged["simulationSpec"] = copy.deepcopy(dict(template["simulationSpec"]))
    return materialize_strategy_v3_runtime_specs(merged, defaults=template)


__all__ = [
    "STRATEGY_AUDIT_WORKFLOW_GENERATION_MODULE",
    "WORKFLOW_GENERATION_CONTRACT_VERSION",
    "WORKFLOW_GENERATION_MODULE",
    "WORKFLOW_GENERATION_TEMPLATE_ID",
    "materialize_strategy_v3_runtime_specs",
    "merge_generated_workflow_with_template",
    "migrate_exit_lifecycle_to_v3",
    "migrate_order_preference_to_v3",
    "migrate_risk_overlay_to_v3",
    "migrate_validation_requirements_to_v3",
    "strategy_v3_workflow_runtime_defaults",
]
