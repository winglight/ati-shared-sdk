"""Strict, shared compilation of authoritative Strategy v3 runtime specs."""

from __future__ import annotations

import copy
from typing import Any, Mapping

from .schemas.strategy_spec import ExitEngineSpec
from .risk_ee_spec import (
    get_strategy_risk_rule_registry,
    normalize_strategy_risk_rule_params,
    require_executable_exit_engine_spec,
)
from .spec_layering import StrategyRiskOverlayV3, StrategyExitLifecycleV3


_EE_TYPES_BY_SEMANTIC = {
    "source_execution.pine_atr_bracket.v1": "sourceExecution",
    "source_execution.next_cash_close.v1": "sourceCashSessionHold",
    "hard_stop.fixed_points": "hardStop",
    "hard_stop.percent": "hardStop",
    "hard_stop.atr_multiple": "hardStop",
    "hard_stop.reference_price": "hardStop",
    "max_unrealized_loss.points": "maxUnrealizedLoss",
    "time_stop.not_profitable": "timeStop",
    "time_stop.mfe_below_rr": "timeStop",
    "time_stop.max_holding": "timeStop",
    "take_profit.rr": "takeProfit",
    "take_profit.percent": "takeProfit",
    "take_profit.fixed_points": "takeProfit",
    "take_profit.atr_multiple": "takeProfit",
    "take_profit.reference_price": "takeProfit",
    "partial_take_profit.reference_price": "partialTakeProfit",
    "partial_take_profit.rr_ladder": "partialTakeProfit",
    "break_even.after_rr": "breakEven",
    "trailing_stop.atr": "trailingStop",
    "protection.staged": "mainProtection",
    "profit_giveback.percent": "profitGiveback",
    "reverse_signal.reduce_then_close": "reverseSignal",
    "trend_invalidation.close_confirmed": "trendInvalidation",
}


def normalize_persisted_strategy_v3_risk_overlay(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Upgrade known persisted V3 risk bindings before strict validation.

    Early ``strategy-risk-overlay.v3`` records preserved the right rule type and
    parameters but could carry the pre-registry subject/phase binding.  Current
    save boundaries reject those bindings.  Read/execution boundaries use this
    narrow migration so historical records resolve through the same registry
    contract without accepting or discarding unknown rule types.
    """

    normalized = copy.deepcopy(dict(raw))
    if normalized.get("schemaVersion") != "strategy-risk-overlay.v3":
        return normalized
    rows = normalized.get("rules")
    if not isinstance(rows, list):
        return normalized
    registry = get_strategy_risk_rule_registry()
    next_rows: list[Any] = []
    for row in rows:
        if not isinstance(row, Mapping):
            next_rows.append(copy.deepcopy(row))
            continue
        next_row = copy.deepcopy(dict(row))
        rule_type = str(next_row.get("ruleType") or "").strip()
        contract = registry.get(rule_type)
        if contract is not None:
            next_row["subjectScope"] = contract["subjectScope"]
            next_row["phase"] = contract["phase"]
            if next_row.get("enabled") is not False:
                next_row["params"] = normalize_strategy_risk_rule_params(
                    rule_type,
                    copy.deepcopy(dict(next_row.get("params") or {})),
                )
        next_rows.append(next_row)
    normalized["rules"] = next_rows
    return normalized


def compile_strategy_v3_risk(raw: Mapping[str, Any]) -> dict[str, Any]:
    if not raw:
        return {
            "schemaVersion": "strategy-risk-runtime.v3",
            "enabled": True,
            "rules": {
                "preEntry": [],
                "order": [],
                "pendingOrder": [],
                "position": [],
                "account": [],
                "global": [],
            },
        }
    if raw.get("schemaVersion") != "strategy-risk-overlay.v3":
        raise ValueError("Risk execution requires strategy-risk-overlay.v3.")
    # Compilation is an execution boundary, so it must not rely on callers
    # having already run the Workflow-level projection validator.
    StrategyRiskOverlayV3.model_validate(
        raw,
        context={"strict_risk_contract": True},
    )
    groups: dict[str, list[dict[str, Any]]] = {
        "preEntry": [],
        "order": [],
        "pendingOrder": [],
        "position": [],
        "account": [],
        "global": [],
    }
    rows = raw.get("rules")
    if not isinstance(rows, list):
        raise ValueError("strategy-risk-overlay.v3 rules must be an array.")
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("strategy-risk-overlay.v3 contains a non-object rule.")
        subject = str(row.get("subjectScope") or "")
        phase = str(row.get("phase") or "")
        if phase == "pre_trade" and subject == "order_intent":
            scope = "order"
        elif phase == "pending_order" and subject == "order_intent":
            scope = "pendingOrder"
        elif phase == "continuous" and subject == "position_group":
            scope = "position"
        elif phase == "pre_trade" and subject == "position_group":
            # Position limits are evaluated against the current position before
            # accepting a new order, but execute in the legacy position group.
            scope = "position"
        elif subject == "strategy_portfolio":
            scope = "preEntry" if phase == "pre_trade" else "position"
        else:
            raise ValueError(
                "Unsupported Strategy v3 Risk execution binding: "
                f"{subject or '<missing subjectScope>'}/{phase or '<missing phase>'}."
            )
        groups[scope].append(
            {
                "ruleId": row.get("ruleId"),
                "type": row.get("ruleType"),
                "enabled": row.get("enabled", True),
                "action": row.get("action", "block"),
                "hardConstraint": row.get("hardConstraint", True),
                "params": (
                    copy.deepcopy(dict(row.get("params") or {}))
                    if row.get("enabled") is False
                    else normalize_strategy_risk_rule_params(
                        str(row.get("ruleType") or ""),
                        copy.deepcopy(dict(row.get("params") or {})),
                    )
                ),
            }
        )
    return {"schemaVersion": "strategy-risk-runtime.v3", "enabled": True, "rules": groups}


def compile_strategy_v3_exit(raw: Mapping[str, Any], *, timeframe: str) -> ExitEngineSpec:
    if not raw:
        raise ValueError("Exit execution requires runtimeSpecs.eeSpec.")
    if raw.get("schemaVersion") != "strategy-exit-lifecycle.v3":
        raise ValueError("Exit execution requires strategy-exit-lifecycle.v3.")
    StrategyExitLifecycleV3.model_validate(raw, context={"strict_exit_contract": True})
    layers: dict[str, list[dict[str, Any]]] = {"risk": [], "profit": [], "state": []}
    rows = raw.get("rules")
    if not isinstance(rows, list):
        raise ValueError("strategy-exit-lifecycle.v3 rules must be an array.")
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("strategy-exit-lifecycle.v3 contains a non-object rule.")
        semantic = str(row.get("semantic") or "")
        rule_type = _EE_TYPES_BY_SEMANTIC.get(semantic)
        if rule_type is None:
            raise ValueError(f"Unsupported Strategy v3 Exit semantic: {semantic or '<missing>'}.")
        layer = str(row.get("layer") or "")
        if layer not in layers:
            raise ValueError(f"Unsupported Strategy v3 Exit layer: {layer or '<missing>'}.")
        layers[layer].append(
            {
                "ruleId": row.get("ruleId"),
                "layer": layer,
                "type": rule_type,
                "enabled": row.get("enabled", True),
                "params": copy.deepcopy(dict(row.get("triggerParams") or {})),
            }
        )
    return require_executable_exit_engine_spec(ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "enabled": True,
            "mode": "strategy_first",
            "strategyEESpec": {
                "scope": "strategy_position",
                "runtime": {
                    "timeframe": timeframe,
                    "evaluationFrequency": "on_bar_close",
                    "priceSource": "last",
                    "allowIntrabarRiskExit": True,
                    "allowIntrabarProfitUpdate": False,
                },
                "layers": layers,
                "arbitration": {
                    "decisionPolicy": "highest_priority",
                    "profitLayerMayOnlyTightenRisk": True,
                    "oneCloseActionPerEvaluation": True,
                },
                "telemetry": {"emitDecisionTrace": True, "emitStateSnapshot": True},
            },
        }
    ))


def compile_strategy_v3_order(raw: Mapping[str, Any]) -> dict[str, Any]:
    if not raw:
        return {"schemaVersion": "strategy-order-runtime.v3"}
    if raw.get("schemaVersion") != "strategy-execution-preference.v3":
        raise ValueError("Order execution requires strategy-execution-preference.v3.")
    rows = raw.get("preferences")
    if not isinstance(rows, list):
        raise ValueError("strategy-execution-preference.v3 preferences must be an array.")
    compiled: dict[str, Any] = {"schemaVersion": "strategy-order-runtime.v3"}
    allowed_roots = {"defaults", "entry", "exit"}
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("strategy-execution-preference.v3 contains a non-object preference.")
        path = str(row.get("sourcePath") or "")
        parts = path.split(".")
        if len(parts) != 3 or parts[0] != "orderSpec" or parts[1] not in allowed_roots:
            raise ValueError(f"Unsupported Strategy v3 Order preference path: {path or '<missing>'}.")
        target = compiled.setdefault(parts[1], {})
        if not isinstance(target, dict):
            raise ValueError(f"Conflicting Strategy v3 Order preference path: {path}.")
        if parts[2] in target:
            raise ValueError(f"Duplicate Strategy v3 Order preference path: {path}.")
        target[parts[2]] = copy.deepcopy(row.get("value"))
    return compiled


def merge_effective_risk_specs(*specs: Mapping[str, Any]) -> dict[str, Any]:
    groups = {
        "preEntry": [],
        "order": [],
        "pendingOrder": [],
        "position": [],
        "account": [],
        "global": [],
    }
    for spec in specs:
        if not spec:
            continue
        source_groups = spec.get("rules")
        if not isinstance(source_groups, Mapping):
            raise ValueError("Effective Risk policy must expose phase-grouped rules.")
        for scope in groups:
            rows = source_groups.get(scope)
            if rows is None:
                continue
            if not isinstance(rows, list):
                raise ValueError(f"Effective Risk rules.{scope} must be an array.")
            # A task merge must not reactivate a disabled strategy preference.
            # Preserve legacy merge behavior for pre-existing Risk types.
            groups[scope].extend(copy.deepcopy(row) for row in rows
                if not (spec.get("enabled") is False
                    and (row.get("type") or row.get("ruleType")) == "no_overnight_positions"))
    return {"schemaVersion": "effective-risk-runtime.v3", "enabled": True, "rules": groups}


def strategy_v3_from_effective_runtime(risk, exits, *, timeframe):
    """Project an effective runtime for new research, proving phase preservation.

    Uses the same registry and compilers as Trading. Unknown rules, account-only
    policies and unsupported exits fail explicitly; no legacy records are edited.
    """
    from ati_shared_sdk.common.risk_ee_spec import resolve_ee_rule_semantic
    registry = get_strategy_risk_rule_registry()
    rows = []
    for scope, rules in risk.get('rules', {}).items():
        for row in rules:
            kind = row.get('type') or row.get('ruleType')
            contract = registry.get(kind)
            if contract is None:
                raise ValueError('unprojectable_effective_risk:' + str(kind))
            value = {'ruleId':row['ruleId'], 'ruleType':kind, 'subjectScope':contract['subjectScope'],
                     'phase':contract['phase'], 'enabled':row.get('enabled',True),
                     'action':row.get('action','block'), 'hardConstraint':row.get('hardConstraint',True),
                     'params':copy.deepcopy(row.get('params',{}))}
            probe = compile_strategy_v3_risk({'schemaVersion':'strategy-risk-overlay.v3','rules':[value]})
            if not probe['rules'].get(scope):
                raise ValueError('effective_risk_phase_changed:' + str(kind))
            rows.append(value)
    if risk.get('enabled') is False and rows:
        raise ValueError('disabled_effective_risk_requires_explicit_protocol')
    exit_rows=[]
    strategy=exits.get('strategyEESpec') or {}
    if exits.get('enabled') is False or exits.get('legacyAssetEESpec'):
        raise ValueError('unprojectable_effective_exit')
    for layer,rules in strategy.get('layers',{}).items():
        for row in rules:
            params=copy.deepcopy(row.get('params',{}))
            semantic=resolve_ee_rule_semantic(row.get('type'),params)
            if semantic is None: raise ValueError('unprojectable_effective_exit_rule')
            exit_rows.append({'ruleId':row['ruleId'],'layer':layer,'semantic':semantic,
                'enabled':row.get('enabled',True),'triggerParams':params})
    result={'riskSpec':{'schemaVersion':'strategy-risk-overlay.v3','rules':rows},
            'eeSpec':{'schemaVersion':'strategy-exit-lifecycle.v3','rules':exit_rows}}
    compile_strategy_v3_risk(result['riskSpec'])
    compile_strategy_v3_exit(result['eeSpec'],timeframe=timeframe)
    return result

