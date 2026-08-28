"""Deterministic Risk/EE/Order template selection for Strategy v3 workflows."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any, Final

from .risk_ee_spec import (
    get_ee_requirement_materialization_contract,
    get_ee_template_registry,
    get_order_template_registry,
    get_strategy_risk_rule_registry,
    get_strategy_risk_template_registry,
    normalize_strategy_risk_rule_params,
    resolve_default_max_symbol_position,
)
from .spec_layering import validate_strategy_v3_specs
from .strategy_prompt_profiles import get_strategy_prompt_profile
from .workflow_generation import strategy_v3_workflow_runtime_defaults


RUNTIME_TEMPLATE_SELECTION_SCHEMA_VERSION: Final = "runtime-template-selection.v1"


def _first_registered(candidates: Sequence[str], registry: Mapping[str, object], fallback: str) -> str:
    return next((item for item in candidates if item in registry), fallback)


def _selection_item(
    template_id: str,
    *,
    match: str,
    reasons: Sequence[str],
    confidence: float,
    uncovered_goals: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "templateId": template_id,
        "match": match,
        "reasons": list(reasons),
        "confidence": confidence,
        "uncoveredGoals": list(uncovered_goals),
        "selectionMode": "auto",
    }


def select_runtime_templates(
    *,
    primary_mechanism: str,
    runtime_goals: Mapping[str, Sequence[str]] | None = None,
    timeframe: str | None = None,
    asset_class: str | None = None,
) -> dict[str, Any]:
    """Select only registered templates; strategy entry identity is never consulted or changed."""

    profile = get_strategy_prompt_profile(primary_mechanism)
    risk_id = _first_registered(
        profile.risk_template_candidates,
        get_strategy_risk_template_registry(),
        "risk_template.minimal_guardrails",
    )
    ee_id = _first_registered(
        profile.ee_template_candidates,
        get_ee_template_registry(),
        "ee_template.atr_rr",
    )
    order_id = _first_registered(
        profile.order_template_candidates,
        get_order_template_registry(),
        "order_template.market",
    )
    timeframe_token = str(timeframe or "unspecified timeframe").strip()
    asset_token = str(asset_class or "unspecified asset class").strip()
    goals = runtime_goals if isinstance(runtime_goals, Mapping) else {}
    unsupported_ee = set(
        get_ee_requirement_materialization_contract()["workflowUnsupportedSemantics"]
    )
    ee_template = get_ee_template_registry()[ee_id]
    omitted_template_semantics = sorted(set(ee_template.rules) & unsupported_ee)
    ee_uncovered = [str(item) for item in goals.get("exit", ())]
    ee_uncovered.extend(
        f"template behavior `{semantic}` belongs to asset/session policy and is not stored in Workflow EE"
        for semantic in omitted_template_semantics
    )
    return {
        "schemaVersion": RUNTIME_TEMPLATE_SELECTION_SCHEMA_VERSION,
        "strategyType": str(primary_mechanism or "COMPOSITE_UNCLEAR").strip().upper(),
        "promptProfileId": profile.profile_id,
        "context": {"timeframe": timeframe_token, "assetClass": asset_token},
        "risk": _selection_item(
            risk_id,
            match="mechanism_and_runtime_context",
            reasons=(profile.hypothesis_shape, timeframe_token, "No pyramid safety baseline"),
            confidence=0.86,
            uncovered_goals=tuple(str(item) for item in goals.get("risk", ())),
        ),
        "ee": _selection_item(
            ee_id,
            match="nearest_registered" if ee_uncovered else "mechanism_and_horizon",
            reasons=(profile.hypothesis_shape, timeframe_token),
            confidence=0.78 if ee_uncovered else 0.9,
            uncovered_goals=ee_uncovered,
        ),
        "order": _selection_item(
            order_id,
            match="execution_sensitivity",
            reasons=(asset_token, timeframe_token),
            confidence=0.8,
            uncovered_goals=tuple(str(item) for item in goals.get("order", ())),
        ),
    }


def _materialize_risk_v3(
    template_id: str,
    *,
    symbols: Sequence[str],
    asset_class: str | None,
) -> dict[str, Any]:
    template = get_strategy_risk_template_registry()[template_id]
    registry = get_strategy_risk_rule_registry()
    enabled = list(template.enabled_rules)
    if "max_open_positions" not in enabled:
        enabled.append("max_open_positions")
    rules: list[dict[str, Any]] = []
    for rule_type in enabled:
        contract = registry[rule_type]
        params = {
            **copy.deepcopy(dict(contract["params"])),
            **copy.deepcopy(dict(template.params.get(rule_type, {}))),
        }
        if rule_type == "max_open_positions":
            params["maxOpenPositions"] = 1
        if rule_type == "max_symbol_position":
            params["maxSymbolPosition"] = resolve_default_max_symbol_position(
                asset_class=asset_class,
                symbols=list(symbols),
            )
        params = normalize_strategy_risk_rule_params(rule_type, params)
        rules.append(
            {
                "ruleId": rule_type,
                "ruleType": rule_type,
                "subjectScope": contract["subjectScope"],
                "phase": contract["phase"],
                "action": "block",
                "hardConstraint": True,
                "params": params,
            }
        )
    return {"schemaVersion": "strategy-risk-overlay.v3", "rules": rules}


def _ee_trigger_params(semantic: str, params: Mapping[str, Any]) -> dict[str, Any]:
    if semantic == "hard_stop.fixed_points":
        return {"mode": "fixed_points", "unit": "points", "value": float(params.get("hardStopPoints", params.get("fixedStopPoints", 10)))}
    if semantic == "hard_stop.atr_multiple":
        return {"mode": "atr_multiple", "unit": "atr", "value": float(params.get("hardStopAtr", params.get("atrMultiple", 1))), "atrPeriod": int(params.get("atrPeriod", 14))}
    if semantic == "take_profit.rr":
        return {"mode": "risk_reward", "rr": float(params.get("takeProfitRR", params.get("riskRatio", 2)))}
    if semantic == "partial_take_profit.rr_ladder":
        return {"levels": copy.deepcopy(params.get("partialLevels", [{"atRR": 1.25, "closePercent": 0.33}]))}
    if semantic == "break_even.after_rr":
        return {"activateAtRR": float(params.get("breakEvenAtRR", 1)), "offset": 0}
    if semantic == "trailing_stop.atr":
        return {"activateAtRR": float(params.get("trailActivateAtRR", params.get("activateAtRR", 0))), "atrMultiple": float(params.get("trailAtr", params.get("atrMultiple", 1))), "atrPeriod": int(params.get("atrPeriod", 14)), "monotonic": True}
    if semantic == "time_stop.not_profitable":
        return {"maxHoldingBars": int(params.get("maxHoldingBars", 8)), "onlyWhenNotProfitable": True}
    if semantic == "max_unrealized_loss.points":
        return {"value": float(params.get("maxLossPoints", 30)), "unit": "points"}
    if semantic == "profit_giveback.percent":
        return {"maxGivebackPercent": float(params.get("maxGivebackPercent", 45)), "minMfeAtrMultiple": float(params.get("minMfeAtrMultiple", 1))}
    return {}


def _materialize_ee_v3(template_id: str) -> tuple[dict[str, Any], list[str]]:
    template = get_ee_template_registry()[template_id]
    unsupported = set(
        get_ee_requirement_materialization_contract()["workflowUnsupportedSemantics"]
    )
    omitted = sorted(set(template.rules) & unsupported)
    rules = [
        {
            "ruleId": semantic,
            "layer": (
                "risk"
                if semantic.startswith(("hard_stop.", "time_stop.", "max_unrealized_loss."))
                else "state"
                if semantic.startswith(("reverse_signal.", "trend_invalidation."))
                else "profit"
            ),
            "semantic": semantic,
            "enabled": True,
            "triggerParams": _ee_trigger_params(semantic, template.params),
        }
        for semantic in template.rules
        if semantic not in unsupported
    ]
    if not any(item["semantic"].startswith("hard_stop.") for item in rules):
        baseline = strategy_v3_workflow_runtime_defaults()["runtimeSpecs"]["eeSpec"]["rules"]
        rules = [copy.deepcopy(baseline[0]), *rules]
    if not rules:
        rules = copy.deepcopy(
            strategy_v3_workflow_runtime_defaults()["runtimeSpecs"]["eeSpec"]["rules"]
        )
    return {"schemaVersion": "strategy-exit-lifecycle.v3", "rules": rules}, omitted


def _materialize_order_v3(template_id: str) -> dict[str, Any]:
    template = get_order_template_registry()[template_id]
    return {
        "schemaVersion": "strategy-execution-preference.v3",
        "preferences": [
            {"preferenceType": "order_style", "sourcePath": "orderSpec.defaults.orderType", "value": template.order_style},
            {"preferenceType": "time_in_force", "sourcePath": "orderSpec.defaults.timeInForce", "value": "DAY"},
            {"preferenceType": "order_style", "sourcePath": "orderSpec.entry.mode", "value": template.entry_mode},
            {"preferenceType": "order_style", "sourcePath": "orderSpec.exit.mode", "value": template.exit_mode},
        ],
    }


def materialize_runtime_template_selection(
    selection: Mapping[str, Any],
    *,
    symbols: Sequence[str] = (),
    asset_class: str | None = None,
) -> dict[str, Any]:
    risk_id = str(selection["risk"]["templateId"])
    ee_id = str(selection["ee"]["templateId"])
    order_id = str(selection["order"]["templateId"])
    ee_spec, omitted_ee = _materialize_ee_v3(ee_id)
    runtime_specs = {
        "riskSpec": _materialize_risk_v3(risk_id, symbols=symbols, asset_class=asset_class),
        "eeSpec": ee_spec,
        "orderSpec": _materialize_order_v3(order_id),
    }
    simulation_spec = copy.deepcopy(
        strategy_v3_workflow_runtime_defaults()["simulationSpec"]
    )
    validate_strategy_v3_specs(
        risk_spec=runtime_specs["riskSpec"],
        ee_spec=runtime_specs["eeSpec"],
        order_spec=runtime_specs["orderSpec"],
        simulation_spec=simulation_spec,
    )
    materialized_selection = copy.deepcopy(dict(selection))
    if omitted_ee:
        materialized_selection["ee"]["omittedTemplateSemantics"] = omitted_ee
    materialized_selection["registryDigest"] = runtime_template_registry_digest()
    return {
        "runtimeSpecs": runtime_specs,
        "simulationSpec": simulation_spec,
        "selection": materialized_selection,
    }


def runtime_template_registry_digest() -> str:
    payload = {
        "risk": sorted(get_strategy_risk_template_registry()),
        "ee": sorted(get_ee_template_registry()),
        "order": {
            key: asdict(value)
            for key, value in sorted(get_order_template_registry().items())
        },
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


__all__ = [
    "RUNTIME_TEMPLATE_SELECTION_SCHEMA_VERSION",
    "materialize_runtime_template_selection",
    "runtime_template_registry_digest",
    "select_runtime_templates",
]
