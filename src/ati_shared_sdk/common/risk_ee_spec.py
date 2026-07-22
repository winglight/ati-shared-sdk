"""Risk/Exit Engine SPEC V2 template registry and validation helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Mapping
from uuid import NAMESPACE_URL, uuid4, uuid5

from pydantic import BaseModel, ConfigDict

from ati_shared_sdk.common.risk_runtime import SUPPORTED_RUNTIME_RISK_RULE_TYPES
from ati_shared_sdk.common.schemas.strategy_spec import (
    EERuleSpec,
    ExitEngineSpec,
    StrategySpecDocument,
    build_strategy_spec_identity,
)


def _spec_identity(kind: str, workflow_id: str | None, strategy_id: str | None = None) -> str:
    owner_id = str(strategy_id or workflow_id or "").strip()
    return build_strategy_spec_identity(owner_id, kind) if owner_id else f"{kind}-spec-{uuid4()}"


def _rule_identity(owner_id: str | None, collection: str, slot: int) -> str:
    owner = str(owner_id or "").strip()
    value = uuid5(NAMESPACE_URL, f"algo-trader:strategy-rule:{owner}:{collection}:{slot}") if owner else uuid4()
    return f"rule-{value}"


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

def resolve_ee_rule_semantic(
    rule_type: Any,
    params: Mapping[str, Any] | None,
) -> str | None:
    """Resolve executable EE behavior without consulting ``ruleId``."""

    values = dict(params or {})
    type_token = str(rule_type or "").strip().replace("_", "").lower()
    mode = str(values.get("mode") or "").strip().lower()
    unit = str(values.get("unit") or "").strip().lower()
    if type_token == "hardstop":
        candidates = {
            candidate
            for candidate in (
                {
                    "fixed": "hard_stop.fixed_points",
                    "fixed_point": "hard_stop.fixed_points",
                    "fixed_points": "hard_stop.fixed_points",
                    "points": "hard_stop.fixed_points",
                    "atr": "hard_stop.atr_multiple",
                    "atr_multiple": "hard_stop.atr_multiple",
                    "percent": "hard_stop.percent",
                    "percentage": "hard_stop.percent",
                    "pct": "hard_stop.percent",
                    "reference": "hard_stop.reference_price",
                    "reference_price": "hard_stop.reference_price",
                }.get(mode),
                {
                    "point": "hard_stop.fixed_points",
                    "points": "hard_stop.fixed_points",
                    "atr": "hard_stop.atr_multiple",
                    "percent": "hard_stop.percent",
                    "percentage": "hard_stop.percent",
                    "pct": "hard_stop.percent",
                }.get(unit),
            )
            if candidate is not None
        }
        if len(candidates) > 1:
            return None
        if candidates:
            return next(iter(candidates))
        if values.get("reference") is not None:
            return "hard_stop.reference_price"
        return None
    if type_token == "takeprofit":
        if mode in {"percent", "percentage", "pct"}:
            return "take_profit.percent"
        if mode in {"risk_reward", "rr", "r_multiple"} or values.get("rr") is not None:
            return "take_profit.rr"
        return None
    if type_token == "timestop":
        if values.get("minMfeRR") is not None or values.get("min_mfe_rr") is not None:
            return "time_stop.mfe_below_rr"
        if values.get("onlyWhenNotProfitable") is True or values.get("only_when_not_profitable") is True:
            return "time_stop.not_profitable"
        return "time_stop.max_holding"
    return {
        "maxunrealizedloss": "max_unrealized_loss.points",
        "staledataexit": "stale_data.freeze_or_exit",
        "partialtakeprofit": "partial_take_profit.rr_ladder",
        "breakeven": "break_even.after_rr",
        "trailingstop": "trailing_stop.atr",
        "profitgiveback": "profit_giveback.percent",
        "reversesignal": "reverse_signal.reduce_then_close",
        "trendinvalidation": "trend_invalidation.close_confirmed",
        "emergencyexit": "emergency_exit.engine_or_order_error",
        "sessionclose": "session_close.flatten",
    }.get(type_token)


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
            "hardStopAtr": 2.5,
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
        "riskSpecId": _spec_identity("risk", workflow_id, strategy_id),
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
                    "ruleId": _rule_identity(strategy_id or workflow_id, "risk", 1),
                    "type": "daily_trade_limit",
                    "enabled": True,
                    "params": {"maxTradesPerDay": 5},
                },
                {
                    "ruleId": _rule_identity(strategy_id or workflow_id, "risk", 2),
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
                    "ruleId": _rule_identity(strategy_id or workflow_id, "risk", 3),
                    "type": "max_order_quantity",
                    "enabled": True,
                    "params": {"maxQuantity": 1},
                }
            ],
            "position": [
                {
                    "ruleId": _rule_identity(strategy_id or workflow_id, "risk", 4),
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


def build_default_order_spec(*, workflow_id: str | None = None, strategy_id: str | None = None) -> dict[str, Any]:
    spec = {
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
    spec["orderSpecId"] = _spec_identity("order", workflow_id, strategy_id)
    return spec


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
                "ruleId": _rule_identity(strategy_id or workflow_id, "ee", 1),
                "layer": "risk",
                "type": "hardStop",
                "enabled": True,
                "params": {"mode": "fixed_points", "value": hard_stop_points or 10, "unit": "points", "orderType": "stop_market", "triggerMode": "realtime_price", "orderLink": "broker_side_oco_preferred"},
            }
        ],
        "profit": [
            {
                "ruleId": _rule_identity(strategy_id or workflow_id, "ee", 2),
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
            "eeSpecId": _spec_identity("ee", workflow_id, strategy_id),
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
            "ruleId": _rule_identity(workflow_id, "ee", 1),
            "layer": "risk",
            "type": "hardStop",
            "enabled": True,
            "params": {
                "mode": "fixed_points",
                "unit": "points",
                "value": float(fixed_stop_points),
                "orderType": "stop_market",
                "triggerMode": "realtime_price",
            },
        }
        if scenario == "fixed"
        else {
            "ruleId": _rule_identity(workflow_id, "ee", 1),
            "layer": "risk",
            "type": "hardStop",
            "enabled": True,
            "params": {
                "mode": "atr_multiple",
                "unit": "atr",
                "value": float(atr_multiple),
                "atrPeriod": int(atr_period),
                "orderType": "stop_market",
                "triggerMode": "realtime_price",
            },
        }
    )
    profit_rules: list[dict[str, Any]] = [
        {
            "ruleId": _rule_identity(workflow_id, "ee", 2),
            "layer": "profit",
            "type": "takeProfit",
            "enabled": True,
            "params": {
                "mode": "risk_reward",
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
                "ruleId": _rule_identity(workflow_id, "ee", 3),
                "layer": "profit",
                "type": "trailingStop",
                "enabled": True,
                "params": {
                    "atrPeriod": int(atr_period),
                    "atrMultiple": float(atr_multiple),
                    "riskRatio": float(risk_ratio),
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
            "eeSpecId": _spec_identity("ee", workflow_id),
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
            "eeSpecId": _spec_identity("ee", workflow_id, strategy_id),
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
                            "ruleId": _rule_identity(strategy_id or workflow_id, "ee", 1),
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {"mode": "percent", "value": stop_loss_pct or 0.005, "unit": "pct", "orderType": "stop_market", "triggerMode": "realtime_price", "orderLink": "broker_side_oco_preferred"},
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": _rule_identity(strategy_id or workflow_id, "ee", 2),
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
    """Validate runtime contracts for all four strategy SPEC sections."""
    issues: list[SpecValidationIssue] = []
    _validate_risk_spec(spec, issues)
    _validate_exit_engine_spec(spec, issues)
    _validate_order_spec(spec, issues)
    _validate_simulation_spec(spec, issues)
    return issues


def _validate_risk_spec(spec: StrategySpecDocument, issues: list[SpecValidationIssue]) -> None:
    risk = spec.risk_management_spec
    if not str(risk.risk_spec_id or "").strip():
        issues.append(SpecValidationIssue(severity="error", path="riskManagementSpec.riskSpecId", message="risk SPEC requires a stable riskSpecId"))
    if risk.schema_version and risk.schema_version != "risk.v2":
        issues.append(SpecValidationIssue(severity="error", path="riskManagementSpec.schemaVersion", message="unsupported risk schemaVersion"))
    seen_rule_ids: set[str] = set()
    for group, rules in risk.rules.items():
        for index, rule in enumerate(rules):
            path = f"riskManagementSpec.rules.{group}[{index}]"
            rule_id = str(rule.get("ruleId") or rule.get("rule_id") or "").strip()
            if not rule_id:
                issues.append(SpecValidationIssue(severity="error", path=path, message="risk rule requires a stable ruleId"))
            elif rule_id in seen_rule_ids:
                issues.append(SpecValidationIssue(severity="error", path=path, message="duplicate risk ruleId"))
            else:
                seen_rule_ids.add(rule_id)
            rule_type = str(rule.get("type") or rule.get("ruleType") or "")
            if not rule_type:
                issues.append(SpecValidationIssue(severity="error", path=path, message="risk rule requires type"))
            elif rule_type not in _RISK_RULES:
                issues.append(SpecValidationIssue(severity="error", path=path, message=f"unsupported risk rule: {rule_type}"))


def _validate_exit_engine_spec(spec: StrategySpecDocument, issues: list[SpecValidationIssue]) -> None:
    ee = spec.exit_engine_spec
    if ee is None:
        return
    if not str(ee.ee_spec_id or "").strip():
        issues.append(SpecValidationIssue(severity="error", path="exitEngineSpec.eeSpecId", message="exit engine SPEC requires a stable eeSpecId"))
    if ee.schema_version != "ee.v2":
        issues.append(SpecValidationIssue(severity="error", path="exitEngineSpec.schemaVersion", message="unsupported exit engine schemaVersion"))
    rules = _iter_ee_rules(ee)
    _validate_supported_ee_rules(rules, issues)
    _validate_canonical_ee_rule_params(rules, issues)
    _validate_timeframes(spec, ee, rules, issues)
    _validate_initial_risk(rules, issues)
    _validate_profit_monotonic(ee, rules, issues)
    _validate_trailing_atr_rr_contract(rules, issues)


def _validate_order_spec(spec: StrategySpecDocument, issues: list[SpecValidationIssue]) -> None:
    order = spec.order_spec
    if order.schema_version and order.schema_version != "order.v2":
        issues.append(SpecValidationIssue(severity="error", path="orderSpec.schemaVersion", message="unsupported order schemaVersion"))
    if not str(order.order_spec_id or "").strip():
        issues.append(SpecValidationIssue(severity="error", path="orderSpec.orderSpecId", message="order SPEC requires a stable orderSpecId"))


def _validate_simulation_spec(spec: StrategySpecDocument, issues: list[SpecValidationIssue]) -> None:
    simulation = spec.simulation_spec
    if simulation.schema_version and simulation.schema_version != "simulation.v2":
        issues.append(SpecValidationIssue(severity="error", path="simulationSpec.schemaVersion", message="unsupported simulation schemaVersion"))
    if not str(simulation.simulation_spec_id or "").strip():
        issues.append(SpecValidationIssue(severity="error", path="simulationSpec.simulationSpecId", message="simulation SPEC requires a stable simulationSpecId"))


def _iter_ee_rules(ee: ExitEngineSpec) -> list[EERuleSpec]:
    if ee.strategy_ee_spec is None:
        return []
    layers = ee.strategy_ee_spec.layers
    return [*layers.risk, *layers.profit, *layers.state]


def _validate_supported_ee_rules(rules: list[EERuleSpec], issues: list[SpecValidationIssue]) -> None:
    seen_rule_ids: set[str] = set()
    for rule in rules:
        path = f"exitEngineSpec.strategyEESpec.layers.{rule.layer}.{rule.rule_id}"
        if rule.rule_id in seen_rule_ids:
            issues.append(SpecValidationIssue(severity="error", path=path, message="duplicate EE ruleId"))
        seen_rule_ids.add(rule.rule_id)
        semantic = resolve_ee_rule_semantic(rule.type, rule.params)
        if semantic is None:
            issues.append(SpecValidationIssue(severity="error", path=path, message=f"unsupported or ambiguous EE rule type/mode: {rule.type}"))
            continue
        expected_layer = "profit" if semantic.startswith(("take_profit.", "partial_take_profit.", "break_even.", "trailing_stop.", "profit_giveback.")) else "state" if semantic.startswith(("reverse_signal.", "trend_invalidation.", "emergency_exit.", "session_close.")) else "risk"
        if expected_layer != rule.layer:
            issues.append(SpecValidationIssue(severity="error", path=path, message=f"EE rule type belongs to {expected_layer} layer"))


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
        semantic = resolve_ee_rule_semantic(rule.type, rule.params)
        if semantic is None:
            continue
        aliases = sorted(key for key in semantic_aliases.get(semantic, set()) if key in rule.params)
        if aliases:
            issues.append(
                SpecValidationIssue(
                    severity="error",
                    path=path,
                    message=f"non-canonical EE parameter(s): {', '.join(aliases)}",
                )
            )
        required_key = required_positive.get(semantic)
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
                    message=f"{semantic} requires positive canonical parameter {required_key}",
                )
            )
        if semantic == "trailing_stop.atr":
            try:
                risk_ratio = float(rule.params.get("riskRatio"))
            except (TypeError, ValueError):
                risk_ratio = 0.0
            if risk_ratio <= 0:
                issues.append(
                    SpecValidationIssue(
                        severity="error",
                        path=f"{path}.riskRatio",
                        message="trailing_stop.atr requires positive canonical riskRatio",
                    )
                )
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
    needs_risk = any(
        rule.enabled
        and resolve_ee_rule_semantic(rule.type, rule.params)
        in {"take_profit.rr", "take_profit.percent", "partial_take_profit.rr_ladder", "break_even.after_rr", "trailing_stop.atr", "profit_giveback.percent"}
        for rule in rules
    )
    has_risk = any(
        rule.enabled
        and (
            resolve_ee_rule_semantic(rule.type, rule.params) in {"hard_stop.fixed_points", "hard_stop.atr_multiple", "hard_stop.percent"}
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
        if resolve_ee_rule_semantic(rule.type, rule.params) == "trailing_stop.atr" and rule.params.get("monotonic") is False:
            issues.append(SpecValidationIssue(severity="error", path=f"exitEngineSpec.strategyEESpec.layers.profit.{rule.rule_id}.params.monotonic", message="trailing stop must be monotonic"))


def _validate_trailing_atr_rr_contract(rules: list[EERuleSpec], issues: list[SpecValidationIssue]) -> None:
    trailing_rule = next(
        (rule for rule in rules if rule.enabled and resolve_ee_rule_semantic(rule.type, rule.params) == "trailing_stop.atr"),
        None,
    )
    if trailing_rule is None:
        return
    take_profit_rule = next(
        (rule for rule in rules if rule.enabled and resolve_ee_rule_semantic(rule.type, rule.params) == "take_profit.rr"),
        None,
    )
    hard_stop_rule = next(
        (rule for rule in rules if rule.enabled and resolve_ee_rule_semantic(rule.type, rule.params) == "hard_stop.atr_multiple"),
        None,
    )
    if take_profit_rule is None:
        issues.append(
            SpecValidationIssue(
                severity="error",
                path="exitEngineSpec.strategyEESpec.layers.profit.trailing_stop.atr",
                message="trailing ATR requires an enabled take profit rule using take_profit.rr",
            )
        )
    if hard_stop_rule is None:
        issues.append(
            SpecValidationIssue(
                severity="error",
                path="exitEngineSpec.strategyEESpec.layers.risk.trailing_stop.atr",
                message="trailing ATR requires an enabled hard_stop.atr_multiple companion rule",
            )
        )
    trailing_rr = _positive_float(trailing_rule.params.get("riskRatio"))
    trailing_atr = _positive_float(trailing_rule.params.get("atrMultiple"))
    if take_profit_rule is not None:
        take_profit_rr = _positive_float(take_profit_rule.params.get("rr"))
        if trailing_rr > 0 and take_profit_rr > 0 and abs(trailing_rr - take_profit_rr) > 1e-12:
            issues.append(SpecValidationIssue(
                severity="error",
                path=f"exitEngineSpec.strategyEESpec.layers.profit.{take_profit_rule.rule_id}.params.rr",
                message="take_profit.rr must equal trailing_stop.atr riskRatio",
            ))
    if hard_stop_rule is not None:
        hard_stop_atr = _positive_float(hard_stop_rule.params.get("value"))
        if trailing_atr > 0 and hard_stop_atr > 0 and abs(trailing_atr - hard_stop_atr) > 1e-12:
            issues.append(SpecValidationIssue(
                severity="error",
                path=f"exitEngineSpec.strategyEESpec.layers.risk.{hard_stop_rule.rule_id}.params.value",
                message="hard_stop.atr_multiple value must equal trailing_stop.atr atrMultiple",
            ))


def _positive_float(value: Any) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    return parsed if parsed > 0 else 0.0


def resolve_trailing_atr_rr_contract(ee: ExitEngineSpec) -> tuple[float, float] | None:
    """Return canonical ``(atr_multiple, risk_ratio)`` for an enabled Trail ATR rule."""
    if ee.strategy_ee_spec is None:
        return None
    for rule in ee.strategy_ee_spec.layers.profit:
        if not rule.enabled or resolve_ee_rule_semantic(rule.type, rule.params) != "trailing_stop.atr":
            continue
        atr_multiple = _positive_float(rule.params.get("atrMultiple"))
        risk_ratio = _positive_float(rule.params.get("riskRatio"))
        return (atr_multiple, risk_ratio) if atr_multiple > 0 and risk_ratio > 0 else None
    return None
