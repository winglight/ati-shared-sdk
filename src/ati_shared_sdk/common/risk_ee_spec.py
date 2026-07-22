"""Risk/Exit Engine SPEC V2 template registry and validation helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field

from ati_shared_sdk.common.risk_runtime import SUPPORTED_RUNTIME_RISK_RULE_TYPES
from ati_shared_sdk.common.schemas.strategy_spec import EERuleSpec, ExitEngineSpec, StrategySpecDocument


_EE_RULES: dict[str, dict[str, Any]] = {
    "hard_stop.fixed_points": {"layer": "risk", "type": "hardStop"},
    "hard_stop.percent": {"layer": "risk", "type": "hardStop"},
    "hard_stop.atr_multiple": {"layer": "risk", "type": "hardStop"},
    "hard_stop.reference_price": {"layer": "risk", "type": "hardStop"},
    "max_unrealized_loss.points": {"layer": "risk", "type": "maxUnrealizedLoss"},
    "time_stop.not_profitable": {"layer": "risk", "type": "timeStop"},
    "time_stop.mfe_below_rr": {"layer": "risk", "type": "timeStop"},
    "time_stop.max_holding": {"layer": "risk", "type": "timeStop"},
    "stale_data.freeze_or_exit": {"layer": "risk", "type": "staleDataExit"},
    "take_profit.rr": {"layer": "profit", "type": "takeProfit"},
    "take_profit.percent": {"layer": "profit", "type": "takeProfit"},
    "partial_take_profit.rr_ladder": {"layer": "profit", "type": "partialTakeProfit"},
    "break_even.after_rr": {"layer": "profit", "type": "breakEven"},
    "trailing_stop.atr": {"layer": "profit", "type": "trailingStop"},
    "profit_giveback.percent": {"layer": "profit", "type": "profitGiveback"},
    "reverse_signal.reduce_then_close": {"layer": "state", "type": "reverseSignal"},
    "trend_invalidation.close_confirmed": {"layer": "state", "type": "trendInvalidation"},
    "emergency_exit.engine_or_order_error": {"layer": "state", "type": "emergencyExit"},
    "emergency_exit.account_risk_intent": {"layer": "state", "type": "emergencyExit"},
    "session_close.flatten": {"layer": "state", "type": "sessionClose"},
}

_RISK_RULES: set[str] = set(SUPPORTED_RUNTIME_RISK_RULE_TYPES)
_FUTURE_ASSET_CLASS_MARKERS = frozenset({"FUT", "FUTURE", "FUTURES", "FOP", "FUTOPT"})
_STOCK_ASSET_CLASS_MARKERS = frozenset({"STK", "STOCK", "STOCKS", "EQUITY", "EQUITIES", "ETF"})
_INDEX_FUTURE_ROOTS = frozenset({"ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K"})

_HARD_STOP_RULE_IDS = frozenset(
    {"hard_stop.fixed_points", "hard_stop.percent", "hard_stop.atr_multiple"}
)
_HARD_STOP_MODE_RULE_IDS = {
    "fixed": "hard_stop.fixed_points",
    "fixed_point": "hard_stop.fixed_points",
    "fixed_points": "hard_stop.fixed_points",
    "point": "hard_stop.fixed_points",
    "points": "hard_stop.fixed_points",
    "atr": "hard_stop.atr_multiple",
    "atr_multiple": "hard_stop.atr_multiple",
    "percent": "hard_stop.percent",
    "percentage": "hard_stop.percent",
    "pct": "hard_stop.percent",
}
_HARD_STOP_UNIT_RULE_IDS = {
    "point": "hard_stop.fixed_points",
    "points": "hard_stop.fixed_points",
    "atr": "hard_stop.atr_multiple",
    "percent": "hard_stop.percent",
    "percentage": "hard_stop.percent",
    "pct": "hard_stop.percent",
}


def resolve_hard_stop_rule_id(
    rule_id: Any,
    params: Mapping[str, Any] | None,
) -> str | None:
    """Resolve explicit hard-stop distance semantics.

    Older stored specs can contain a canonical ``ruleId`` that disagrees with
    their explicit ``mode``/``unit`` fields.  A coherent explicit distance
    contract wins so execution never interprets an ATR multiple as raw points.
    Conflicting explicit fields return ``None`` and must not be executed.
    """

    declared = str(rule_id or "").strip()
    if declared not in _HARD_STOP_RULE_IDS:
        return declared
    values = dict(params or {})
    mode = str(values.get("mode") or "").strip().lower()
    unit = str(values.get("unit") or "").strip().lower()
    explicit = {
        candidate
        for candidate in (
            _HARD_STOP_MODE_RULE_IDS.get(mode) if mode else None,
            _HARD_STOP_UNIT_RULE_IDS.get(unit) if unit else None,
        )
        if candidate is not None
    }
    if len(explicit) > 1:
        return None
    return next(iter(explicit)) if explicit else declared


class SpecValidationIssue(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    severity: Literal["error", "warning"]
    path: str
    message: str


@dataclass(frozen=True)
class EETemplate:
    template_id: str
    rules: tuple[str, ...]
    params: dict[str, Any]


EE_TEMPLATE_REGISTRY: dict[str, EETemplate] = {
    "ee_template.fixed_rr": EETemplate(
        template_id="ee_template.fixed_rr",
        rules=("hard_stop.fixed_points", "take_profit.rr"),
        params={"fixedStopPoints": 40.0, "riskRatio": 2.0},
    ),
    "ee_template.atr_rr": EETemplate(
        template_id="ee_template.atr_rr",
        rules=("hard_stop.atr_multiple", "take_profit.rr"),
        params={"atrPeriod": 14, "atrMultiple": 2.0, "riskRatio": 2.0},
    ),
    "ee_template.trail_atr_rr": EETemplate(
        template_id="ee_template.trail_atr_rr",
        rules=("hard_stop.atr_multiple", "take_profit.rr", "trailing_stop.atr"),
        params={"atrPeriod": 14, "atrMultiple": 2.0, "riskRatio": 2.0, "activateAtRR": 1.0},
    ),
    "ee_template.scalping_fixed_rr": EETemplate(
        template_id="ee_template.scalping_fixed_rr",
        rules=("hard_stop.fixed_points", "take_profit.rr", "time_stop.not_profitable", "stale_data.freeze_or_exit"),
        params={"timeframe": "1m", "hardStopPoints": 8, "takeProfitRR": 1.5, "maxHoldingBars": 8},
    ),
    "ee_template.intraday_trend_atr_trailing": EETemplate(
        template_id="ee_template.intraday_trend_atr_trailing",
        rules=(
            "hard_stop.atr_multiple",
            "take_profit.rr",
            "break_even.after_rr",
            "trailing_stop.atr",
            "profit_giveback.percent",
            "stale_data.freeze_or_exit",
        ),
        params={
            "timeframe": "5m",
            "atrPeriod": 14,
            "hardStopAtr": 2.0,
            "takeProfitRR": 2.0,
            "breakEvenAtRR": 1.0,
            "trailActivateAtRR": 1.5,
            "trailAtr": 2.0,
            "maxGivebackPercent": 45,
            "minMfeAtrMultiple": 1.0,
        },
    ),
    "ee_template.breakout_partial_profit": EETemplate(
        template_id="ee_template.breakout_partial_profit",
        rules=("hard_stop.atr_multiple", "take_profit.rr", "partial_take_profit.rr_ladder", "break_even.after_rr", "trailing_stop.atr"),
        params={
            "hardStopAtr": 1.8,
            "takeProfitRR": 2.0,
            "partialLevels": [{"atRR": 1.25, "closePercent": 0.33}, {"atRR": 2.0, "closePercent": 0.33}],
            "breakEvenAtRR": 1.0,
            "trailActivateAtRR": 2.0,
            "trailAtr": 2.5,
        },
    ),
    "ee_template.mean_reversion_time_stop": EETemplate(
        template_id="ee_template.mean_reversion_time_stop",
        rules=("hard_stop.fixed_points", "take_profit.rr", "time_stop.not_profitable", "profit_giveback.percent"),
        params={
            "hardStopPoints": 15,
            "takeProfitRR": 1.2,
            "maxHoldingBars": 10,
            "maxGivebackPercent": 35,
            "minMfeAtrMultiple": 1.0,
        },
    ),
    "ee_template.news_event_emergency": EETemplate(
        template_id="ee_template.news_event_emergency",
        rules=(
            "hard_stop.fixed_points",
            "max_unrealized_loss.points",
            "stale_data.freeze_or_exit",
            "emergency_exit.engine_or_order_error",
        ),
        params={"hardStopPoints": 20, "maxLossPoints": 30, "maxDataAgeSeconds": 10},
    ),
}


def get_ee_template_registry() -> dict[str, EETemplate]:
    return dict(EE_TEMPLATE_REGISTRY)


def get_ee_rule_registry() -> dict[str, dict[str, Any]]:
    return {rule_id: dict(metadata) for rule_id, metadata in _EE_RULES.items()}


def get_risk_rule_registry() -> set[str]:
    return set(_RISK_RULES)


def resolve_default_max_symbol_position(*, asset_class: str | None = None, symbols: list[str] | None = None) -> int:
    normalized_asset_class = str(asset_class or "").strip().upper()
    asset_tokens = {item for item in normalized_asset_class.replace("-", "_").replace("/", "_").split("_") if item}
    if normalized_asset_class in _FUTURE_ASSET_CLASS_MARKERS or asset_tokens.intersection(_FUTURE_ASSET_CLASS_MARKERS):
        return 2
    if normalized_asset_class in _STOCK_ASSET_CLASS_MARKERS or asset_tokens.intersection(_STOCK_ASSET_CLASS_MARKERS):
        return 100
    normalized_symbols = [str(item).strip().upper() for item in symbols or [] if str(item).strip()]
    sorted_future_roots = sorted(_INDEX_FUTURE_ROOTS, key=len, reverse=True)
    if any(any(symbol == root or symbol.startswith(root) for root in sorted_future_roots) for symbol in normalized_symbols):
        return 2
    return 100


def build_minimal_risk_management_spec(
    *,
    workflow_id: str | None = None,
    strategy_id: str | None = None,
    symbols: list[str] | None = None,
    asset_class: str | None = None,
) -> dict[str, Any]:
    normalized_symbols = [str(item).strip().upper() for item in symbols or [] if str(item).strip()]
    max_symbol_position = resolve_default_max_symbol_position(asset_class=asset_class, symbols=normalized_symbols)
    return {
        "schemaVersion": "risk.v2",
        "riskSpecId": f"risk.{strategy_id or workflow_id or 'workflow'}.minimal_guardrails",
        "enabled": True,
        "mode": "strategy_first",
        "scope": "strategy",
        "target": {
            "workflowId": workflow_id,
            "strategyId": strategy_id or workflow_id,
            "symbols": normalized_symbols,
            "assetClass": asset_class,
        },
        "rules": {
            "preEntry": [
                {
                    "ruleId": "daily_trade_limit.default",
                    "type": "daily_trade_limit",
                    "enabled": True,
                    "params": {"maxTradesPerDay": 5},
                },
                {
                    "ruleId": "market_close_protection.default",
                    "type": "market_close_protection",
                    "enabled": False,
                    "params": {
                        "sessions": [],
                        "timezone": "",
                        "marketCloseTime": "",
                        "marketReopenTime": "",
                        "noEntryBeforeCloseMinutes": 60,
                        "forceCloseBeforeCloseMinutes": 30,
                        "forceClosePosition": True,
                    },
                }
            ],
            "order": [
                {
                    "ruleId": "max_order_quantity.default",
                    "type": "max_order_quantity",
                    "enabled": True,
                    "params": {"maxQuantity": 1},
                }
            ],
            "position": [
                {
                    "ruleId": "max_symbol_position.default",
                    "type": "max_symbol_position",
                    "enabled": True,
                    "params": {"maxSymbolPosition": max_symbol_position},
                }
            ],
            "account": [],
        },
        "arbitration": {"decisionPolicy": "most_restrictive", "blockOnCritical": True},
        "telemetry": {"emitDecisionTrace": True, "emitRuleBreakdown": True},
    }


def build_default_order_spec() -> dict[str, Any]:
    return {
        "schemaVersion": "order.v2",
        "enabled": True,
        "mode": "paper_or_research_only",
        "defaults": {
            "orderType": "limit",
            "timeInForce": "DAY",
            "allowLiveOrders": False,
            "requiresHumanReview": True,
        },
        "capabilities": {
            "allowedOrderTypes": ["MKT", "LMT"],
            "brokerSupportsStopOrders": False,
            "brokerSupportsTakeProfitOrders": False,
        },
        "riskGuards": {"maxSlippageTicks": 1, "rejectIfStaleQuoteSeconds": 10},
        "exitProtection": {
            "enabled": True,
            "scope": "strategy_symbol_position",
            "tickSize": 0.25,
            "trigger": {
                "mode": "pre_cross",
                "priceSource": "bid_ask",
                "preExitTicks": 4,
                "staleQuoteRejectMs": 1000,
            },
            "execution": {
                "primaryOrderType": "LMT",
                "limitPolicy": "marketable_limit",
                "maxInitialSlippageTicks": 8,
                "retry": {
                    "enabled": True,
                    "timeoutMs": 400,
                    "maxAttempts": 3,
                    "widenTicksPerAttempt": 4,
                    "cancelBeforeReplace": True,
                },
                "marketFallback": {
                    "enabled": False,
                    "requiresHumanReview": False,
                    "afterAttempts": 3,
                    "afterElapsedMs": 1500,
                },
            },
            "failurePolicy": {
                "freezeNewEntriesUntilFlat": True,
                "emitAuditEvent": True,
                "blockOnMissingQuote": True,
                "blockOnUnsupportedOrderType": True,
            },
            "telemetry": {"emitExecutionTrace": True, "emitAttemptEvents": True},
        },
    }


def build_strategy_exit_engine_spec(
    *,
    workflow_id: str | None = None,
    strategy_id: str | None = None,
    symbols: list[str] | None = None,
    timeframe: str | None = None,
    hard_stop_points: float | None = 10,
    take_profit_rr: float | None = 2.0,
) -> ExitEngineSpec:
    normalized_symbols = [str(item).strip().upper() for item in symbols or [] if str(item).strip()]
    rules: dict[str, list[dict[str, Any]]] = {
        "risk": [
            {
                "ruleId": "hard_stop.fixed_points",
                "layer": "risk",
                "type": "hardStop",
                "enabled": True,
                "params": {"mode": "fixed_points", "value": hard_stop_points or 10, "unit": "points", "orderType": "stop_market", "triggerMode": "realtime_price", "orderLink": "broker_side_oco_preferred"},
            }
        ],
        "profit": [
            {
                "ruleId": "take_profit.rr",
                "layer": "profit",
                "type": "takeProfit",
                "enabled": True,
                "params": {"mode": "risk_reward", "rr": take_profit_rr or 2.0, "action": "exit_position", "orderType": "limit", "triggerMode": "realtime_price", "orderLink": "broker_side_oco_preferred"},
            }
        ],
        "state": [],
    }
    return ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": f"ee.{strategy_id or workflow_id or 'workflow'}.layered_v2",
            "enabled": True,
            "mode": "strategy_first",
            "strategyEESpec": {
                "scope": "strategy_position",
                "target": {
                    "workflowId": workflow_id,
                    "strategyId": strategy_id or workflow_id,
                    "symbols": normalized_symbols,
                    "positionScope": "strategy_symbol_position",
                },
                "runtime": {
                    "evaluationFrequency": "on_bar_close",
                    "timeframe": timeframe,
                    "priceSource": "last",
                    "allowIntrabarRiskExit": True,
                    "allowIntrabarProfitUpdate": False,
                },
                "layers": rules,
                "arbitration": {
                    "decisionPolicy": "highest_priority",
                    "profitLayerMayOnlyTightenRisk": True,
                    "oneCloseActionPerEvaluation": True,
                },
                "telemetry": {"emitDecisionTrace": True, "emitStateSnapshot": True},
            },
        }
    )


def build_exit_scenario_ee_spec(
    scenario_type: str,
    *,
    workflow_id: str,
    symbols: list[str],
    timeframe: str,
    fixed_stop_points: float = 40.0,
    risk_ratio: float = 2.0,
    atr_period: int = 14,
    atr_multiple: float = 2.0,
    activate_at_rr: float = 1.0,
) -> ExitEngineSpec:
    """Compile a built-in research exit scenario into the canonical EE V2 contract."""

    scenario = str(scenario_type or "").strip().lower()
    if scenario not in {"fixed", "atr", "trail_atr"}:
        raise ValueError(f"unsupported exit scenario: {scenario_type}")
    if fixed_stop_points <= 0:
        raise ValueError("fixedStopPoints must be greater than 0")
    if risk_ratio <= 0:
        raise ValueError("riskRatio must be greater than 0")
    if atr_period <= 0:
        raise ValueError("atrPeriod must be greater than 0")
    if atr_multiple <= 0:
        raise ValueError("atrMultiple must be greater than 0")
    if activate_at_rr < 0:
        raise ValueError("activateAtRR must be greater than or equal to 0")

    normalized_symbols = [str(item).strip().upper() for item in symbols if str(item).strip()]
    risk_rule = (
        {
            "ruleId": "hard_stop.fixed_points",
            "layer": "risk",
            "type": "hardStop",
            "enabled": True,
            "params": {
                "value": float(fixed_stop_points),
                "orderType": "stop_market",
                "triggerMode": "realtime_price",
            },
        }
        if scenario == "fixed"
        else {
            "ruleId": "hard_stop.atr_multiple",
            "layer": "risk",
            "type": "hardStop",
            "enabled": True,
            "params": {
                "value": float(atr_multiple),
                "atrPeriod": int(atr_period),
                "orderType": "stop_market",
                "triggerMode": "realtime_price",
            },
        }
    )
    profit_rules: list[dict[str, Any]] = [
        {
            "ruleId": "take_profit.rr",
            "layer": "profit",
            "type": "takeProfit",
            "enabled": True,
            "params": {
                "rr": float(risk_ratio),
                "action": "exit_position",
                "orderType": "limit",
                "triggerMode": "realtime_price",
            },
        }
    ]
    if scenario == "trail_atr":
        profit_rules.append(
            {
                "ruleId": "trailing_stop.atr",
                "layer": "profit",
                "type": "trailingStop",
                "enabled": True,
                "params": {
                    "atrPeriod": int(atr_period),
                    "atrMultiple": float(atr_multiple),
                    "activateAtRR": float(activate_at_rr),
                    "monotonic": True,
                    "triggerMode": "bar_close_confirmed",
                    "monitorTimeframe": timeframe,
                },
            }
        )
    return ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": f"ee.{workflow_id}.{scenario}",
            "enabled": True,
            "mode": "strategy_first",
            "strategyEESpec": {
                "templateId": f"ee_template.{scenario if scenario != 'trail_atr' else 'trail_atr'}_rr",
                "scope": "strategy_position",
                "target": {
                    "workflowId": workflow_id,
                    "strategyId": workflow_id,
                    "symbols": normalized_symbols,
                    "positionScope": "strategy_symbol_position",
                },
                "runtime": {
                    "evaluationFrequency": "on_bar_close",
                    "timeframe": timeframe,
                    "priceSource": "close",
                    "allowIntrabarRiskExit": True,
                    "allowIntrabarProfitUpdate": False,
                },
                "layers": {"risk": [risk_rule], "profit": profit_rules, "state": []},
                "arbitration": {
                    "decisionPolicy": "highest_priority",
                    "profitLayerMayOnlyTightenRisk": True,
                    "oneCloseActionPerEvaluation": True,
                },
                "telemetry": {"emitDecisionTrace": True, "emitStateSnapshot": True},
            },
        }
    )


def build_percent_exit_engine_spec(
    *,
    workflow_id: str | None = None,
    strategy_id: str | None = None,
    symbols: list[str] | None = None,
    timeframe: str | None = None,
    stop_loss_pct: float | None = None,
    take_profit_pct: float | None = None,
) -> ExitEngineSpec:
    normalized_symbols = [str(item).strip().upper() for item in symbols or [] if str(item).strip()]
    return ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": f"ee.{strategy_id or workflow_id or 'workflow'}.fixed_percent_v2",
            "enabled": True,
            "mode": "strategy_first",
            "strategyEESpec": {
                "scope": "strategy_position",
                "target": {
                    "workflowId": workflow_id,
                    "strategyId": strategy_id or workflow_id,
                    "symbols": normalized_symbols,
                    "positionScope": "strategy_symbol_position",
                },
                "runtime": {
                    "evaluationFrequency": "on_bar_close",
                    "timeframe": timeframe,
                    "priceSource": "last",
                    "allowIntrabarRiskExit": True,
                    "allowIntrabarProfitUpdate": False,
                },
                "layers": {
                    "risk": [
                        {
                            "ruleId": "hard_stop.percent",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"mode": "percent", "value": stop_loss_pct or 0.005, "unit": "pct", "orderType": "stop_market", "triggerMode": "realtime_price", "orderLink": "broker_side_oco_preferred"},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "take_profit.percent",
                            "layer": "profit",
                            "type": "takeProfit",
                            "enabled": True,
                            "params": {"mode": "percent", "value": take_profit_pct or 0.01, "action": "exit_position", "orderType": "limit", "triggerMode": "realtime_price", "orderLink": "broker_side_oco_preferred"},
                        }
                    ],
                    "state": [],
                },
                "arbitration": {
                    "decisionPolicy": "highest_priority",
                    "profitLayerMayOnlyTightenRisk": True,
                    "oneCloseActionPerEvaluation": True,
                },
                "telemetry": {"emitDecisionTrace": True, "emitStateSnapshot": True},
            },
        }
    )


def validate_strategy_spec_risk_ee(spec: StrategySpecDocument) -> list[SpecValidationIssue]:
    issues: list[SpecValidationIssue] = []
    _validate_risk_spec(spec, issues)
    _validate_exit_engine_spec(spec, issues)
    return issues


def _validate_risk_spec(spec: StrategySpecDocument, issues: list[SpecValidationIssue]) -> None:
    risk = spec.risk_management_spec
    if risk.schema_version and risk.schema_version != "risk.v2":
        issues.append(SpecValidationIssue(severity="error", path="riskManagementSpec.schemaVersion", message="unsupported risk schemaVersion"))
    for group, rules in risk.rules.items():
        for index, rule in enumerate(rules):
            rule_type = str(rule.get("type") or rule.get("ruleType") or rule.get("ruleId") or "")
            if rule_type and rule_type not in _RISK_RULES:
                issues.append(SpecValidationIssue(severity="error", path=f"riskManagementSpec.rules.{group}[{index}]", message=f"unsupported risk rule: {rule_type}"))


def _validate_exit_engine_spec(spec: StrategySpecDocument, issues: list[SpecValidationIssue]) -> None:
    ee = spec.exit_engine_spec
    if ee is None:
        return
    if ee.schema_version != "ee.v2":
        issues.append(SpecValidationIssue(severity="error", path="exitEngineSpec.schemaVersion", message="unsupported exit engine schemaVersion"))
    rules = _iter_ee_rules(ee)
    _validate_supported_ee_rules(rules, issues)
    _validate_canonical_ee_rule_params(rules, issues)
    _validate_timeframes(spec, ee, rules, issues)
    _validate_initial_risk(rules, issues)
    _validate_profit_monotonic(ee, rules, issues)
    _validate_trailing_atr_take_profit_dependency(rules, issues)


def _iter_ee_rules(ee: ExitEngineSpec) -> list[EERuleSpec]:
    if ee.strategy_ee_spec is None:
        return []
    layers = ee.strategy_ee_spec.layers
    return [*layers.risk, *layers.profit, *layers.state]


def _validate_supported_ee_rules(rules: list[EERuleSpec], issues: list[SpecValidationIssue]) -> None:
    for rule in rules:
        template = _EE_RULES.get(rule.rule_id)
        if template is None:
            issues.append(SpecValidationIssue(severity="error", path=f"exitEngineSpec.strategyEESpec.layers.{rule.layer}.{rule.rule_id}", message=f"unsupported EE rule: {rule.rule_id}"))
            continue
        if template["layer"] != rule.layer:
            issues.append(SpecValidationIssue(severity="error", path=f"exitEngineSpec.strategyEESpec.layers.{rule.layer}.{rule.rule_id}", message=f"EE rule belongs to {template['layer']} layer"))


def _validate_canonical_ee_rule_params(rules: list[EERuleSpec], issues: list[SpecValidationIssue]) -> None:
    semantic_aliases = {
        "hard_stop.fixed_points": {"points", "stopDistancePoints", "hardStopPoints"},
        "hard_stop.atr_multiple": {"atrMultiplier", "atr_multiple", "multiplier"},
        "take_profit.rr": {"riskRatio", "riskRewardRatio", "risk_reward_ratio", "rMultiple", "r_multiple"},
        "trailing_stop.atr": {"atrMultiplier", "atr_multiplier", "multiplier"},
    }
    required_positive = {
        "hard_stop.fixed_points": "value",
        "hard_stop.percent": "value",
        "hard_stop.atr_multiple": "value",
        "take_profit.rr": "rr",
        "trailing_stop.atr": "atrMultiple",
    }
    for rule in (item for item in rules if item.enabled):
        path = f"exitEngineSpec.strategyEESpec.layers.{rule.layer}.{rule.rule_id}.params"
        if rule.rule_id in _HARD_STOP_RULE_IDS:
            resolved_rule_id = resolve_hard_stop_rule_id(rule.rule_id, rule.params)
            if resolved_rule_id is None:
                issues.append(
                    SpecValidationIssue(
                        severity="error",
                        path=path,
                        message="hard-stop mode and unit describe conflicting distance semantics",
                    )
                )
            elif resolved_rule_id != rule.rule_id:
                issues.append(
                    SpecValidationIssue(
                        severity="error",
                        path=path,
                        message=(
                            f"{rule.rule_id} conflicts with explicit mode/unit semantics; "
                            f"use {resolved_rule_id}"
                        ),
                    )
                )
        aliases = sorted(key for key in semantic_aliases.get(rule.rule_id, set()) if key in rule.params)
        if aliases:
            issues.append(
                SpecValidationIssue(
                    severity="error",
                    path=path,
                    message=f"non-canonical EE parameter(s): {', '.join(aliases)}",
                )
            )
        required_key = required_positive.get(rule.rule_id)
        if required_key is None:
            continue
        try:
            value = float(rule.params.get(required_key))
        except (TypeError, ValueError):
            value = 0.0
        if value <= 0:
            issues.append(
                SpecValidationIssue(
                    severity="error",
                    path=f"{path}.{required_key}",
                    message=f"{rule.rule_id} requires positive canonical parameter {required_key}",
                )
            )
        if rule.rule_id == "trailing_stop.atr":
            try:
                activate_at_rr = float(rule.params.get("activateAtRR"))
            except (TypeError, ValueError):
                activate_at_rr = -1.0
            if activate_at_rr < 0:
                issues.append(
                    SpecValidationIssue(
                        severity="error",
                        path=f"{path}.activateAtRR",
                        message="trailing_stop.atr requires canonical activateAtRR greater than or equal to 0",
                    )
                )


def _validate_timeframes(spec: StrategySpecDocument, ee: ExitEngineSpec, rules: list[EERuleSpec], issues: list[SpecValidationIssue]) -> None:
    subscribed = {
        str(item.timeframe).strip().lower().removeprefix("bar_")
        for item in spec.data_subscription_spec.subscriptions
        if item.stream == "bars" and item.timeframe
    }
    runtime_timeframe = ee.strategy_ee_spec.runtime.timeframe if ee.strategy_ee_spec else None
    required = {str(runtime_timeframe).strip().lower().removeprefix("bar_")} if runtime_timeframe else set()
    for rule in rules:
        for key in ("timeframe", "monitorTimeframe", "monitor_timeframe"):
            timeframe = rule.params.get(key)
            if timeframe:
                required.add(str(timeframe).strip().lower().removeprefix("bar_"))
    for timeframe in sorted(item for item in required if item):
        if subscribed and timeframe not in subscribed:
            issues.append(SpecValidationIssue(severity="error", path="exitEngineSpec.strategyEESpec.runtime.timeframe", message=f"EE timeframe {timeframe} is not present in dataSubscriptionSpec"))


def _validate_initial_risk(rules: list[EERuleSpec], issues: list[SpecValidationIssue]) -> None:
    needs_risk = any(rule.enabled and rule.rule_id in {"take_profit.rr", "take_profit.percent", "partial_take_profit.rr_ladder", "break_even.after_rr", "trailing_stop.atr", "profit_giveback.percent"} for rule in rules)
    has_risk = any(
        rule.enabled
        and (
            rule.rule_id in {"hard_stop.fixed_points", "hard_stop.atr_multiple", "hard_stop.percent"}
            or rule.params.get("initialRiskPoints") is not None
        )
        for rule in rules
    )
    if needs_risk and not has_risk:
        issues.append(SpecValidationIssue(severity="error", path="exitEngineSpec.strategyEESpec.layers", message="profit-layer RR rules require a hard stop or explicit initialRiskPoints"))


def _validate_profit_monotonic(ee: ExitEngineSpec, rules: list[EERuleSpec], issues: list[SpecValidationIssue]) -> None:
    if ee.strategy_ee_spec is None:
        return
    arbitration = ee.strategy_ee_spec.arbitration
    if arbitration.get("profitLayerMayOnlyTightenRisk") is not True:
        issues.append(SpecValidationIssue(severity="error", path="exitEngineSpec.strategyEESpec.arbitration.profitLayerMayOnlyTightenRisk", message="profit layer must explicitly be constrained to only tighten risk"))
    for rule in rules:
        if rule.rule_id == "trailing_stop.atr" and rule.params.get("monotonic") is False:
            issues.append(SpecValidationIssue(severity="error", path=f"exitEngineSpec.strategyEESpec.layers.profit.{rule.rule_id}.params.monotonic", message="trailing stop must be monotonic"))


def _validate_trailing_atr_take_profit_dependency(rules: list[EERuleSpec], issues: list[SpecValidationIssue]) -> None:
    has_trailing_atr = any(rule.enabled and rule.rule_id == "trailing_stop.atr" for rule in rules)
    if not has_trailing_atr:
        return
    has_take_profit = any(
        rule.enabled and rule.rule_id in {"take_profit.rr", "take_profit.percent"}
        for rule in rules
    )
    if not has_take_profit:
        issues.append(
            SpecValidationIssue(
                severity="error",
                path="exitEngineSpec.strategyEESpec.layers.profit.trailing_stop.atr",
                message="trailing ATR requires an enabled take profit rule to define the initial TP target",
            )
        )
