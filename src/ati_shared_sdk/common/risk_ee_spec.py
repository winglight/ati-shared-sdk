"""Risk/Exit Engine SPEC V2 template registry and validation helpers."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Mapping, Sequence
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict

from ati_shared_sdk.common.risk_runtime import SUPPORTED_RUNTIME_RISK_RULE_TYPES
from ati_shared_sdk.common.session_risk import NO_OVERNIGHT_DEFAULT_PARAMS, normalize_no_overnight_params
from ati_shared_sdk.common.schemas.strategy_spec import (
    EERuleSpec,
    ExitEngineSpec,
    StrategySpecDocument,
    build_strategy_spec_identity,
)


def _spec_identity(kind: str, workflow_id: str | None, strategy_id: str | None = None) -> str:
    owner_id = str(strategy_id or workflow_id or "").strip()
    return build_strategy_spec_identity(owner_id, kind) if owner_id else f"{kind}-spec-{uuid4()}"


SOURCE_EXECUTION_EE_SEMANTIC = "source_execution.pine_atr_bracket.v1"
CASH_SESSION_HOLD_EE_SEMANTIC = "source_execution.next_cash_close.v1"

_EE_RULES: dict[str, dict[str, Any]] = {
    SOURCE_EXECUTION_EE_SEMANTIC: {"layer": "state", "type": "sourceExecution"},
    CASH_SESSION_HOLD_EE_SEMANTIC: {"layer": "state", "type": "sourceCashSessionHold"},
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
    "take_profit.fixed_points": {"layer": "profit", "type": "takeProfit"},
    "take_profit.atr_multiple": {"layer": "profit", "type": "takeProfit"},
    "take_profit.reference_price": {"layer": "profit", "type": "takeProfit"},
    "partial_take_profit.reference_price": {"layer": "profit", "type": "partialTakeProfit"},
    "partial_take_profit.rr_ladder": {"layer": "profit", "type": "partialTakeProfit"},
    "break_even.after_rr": {"layer": "profit", "type": "breakEven"},
    "trailing_stop.atr": {"layer": "profit", "type": "trailingStop"},
    "protection.staged": {"layer": "profit", "type": "mainProtection"},
    "profit_giveback.percent": {"layer": "profit", "type": "profitGiveback"},
    "reverse_signal.reduce_then_close": {"layer": "state", "type": "reverseSignal"},
    "trend_invalidation.close_confirmed": {"layer": "state", "type": "trendInvalidation"},
    "emergency_exit.engine_or_order_error": {"layer": "state", "type": "emergencyExit"},
    "emergency_exit.account_risk_intent": {"layer": "state", "type": "emergencyExit"},
    "session_close.flatten": {"layer": "state", "type": "sessionClose"},
}

_RISK_RULES: set[str] = set(SUPPORTED_RUNTIME_RISK_RULE_TYPES)
STRATEGY_RISK_RULE_CONTRACTS: dict[str, dict[str, Any]] = {
    "no_overnight_positions": {
        "displayName": "No overnight positions",
        "group": "position",
        "subjectScope": "position_group",
        "phase": "continuous",
        "runtimeScopes": ["preEntry", "position"],
        "params": dict(NO_OVERNIGHT_DEFAULT_PARAMS),
        "requiredParam": "noEntryBeforeCloseMinutes",
    },
    "time_window_gate": {
        "group": "preEntry",
        "subjectScope": "strategy_portfolio",
        "phase": "pre_trade",
        "params": {
            "timezone": "America/New_York",
            "sessions": ["RTH", "ETH"],
            "windows": [
                {
                    "windowId": "RTH",
                    "label": "RTH",
                    "startUtcStandard": "14:30",
                    "endUtcStandard": "21:00",
                    "startUtcDaylight": "13:30",
                    "endUtcDaylight": "20:00",
                },
                {
                    "windowId": "ETH.1",
                    "label": "ETH overnight",
                    "startUtcStandard": "23:00",
                    "endUtcStandard": "14:30",
                    "startUtcDaylight": "22:00",
                    "endUtcDaylight": "13:30",
                },
                {
                    "windowId": "ETH.2",
                    "label": "ETH afternoon",
                    "startUtcStandard": "21:00",
                    "endUtcStandard": "22:00",
                    "startUtcDaylight": "20:00",
                    "endUtcDaylight": "21:00",
                },
            ],
        },
        "requiredParam": "windows",
    },
    "cooldown_after_realized_loss": {
        "group": "preEntry",
        "subjectScope": "strategy_portfolio",
        "phase": "pre_trade",
        "params": {"cooldownSeconds": 900},
        "requiredParam": "cooldownSeconds",
    },
    "daily_trade_limit": {
        "group": "preEntry",
        "subjectScope": "strategy_portfolio",
        "phase": "pre_trade",
        "params": {"maxTradesPerDay": 5},
        "requiredParam": "maxTradesPerDay",
    },
    "max_order_quantity": {
        "group": "order",
        "subjectScope": "order_intent",
        "phase": "pre_trade",
        "params": {"maxQuantity": 1},
        "requiredParam": "maxQuantity",
    },
    "max_notional": {
        "group": "order",
        "subjectScope": "order_intent",
        "phase": "pre_trade",
        "params": {"maxNotional": 10000},
        "requiredParam": "maxNotional",
    },
    "max_risk_per_trade": {
        "group": "order",
        "subjectScope": "order_intent",
        "phase": "pre_trade",
        "params": {"maxRiskPerTrade": 100},
        "requiredParam": "maxRiskPerTrade",
    },
    "max_open_positions": {
        "displayName": "No pyramid",
        "group": "position",
        "subjectScope": "position_group",
        "phase": "pre_trade",
        "params": {"maxOpenPositions": 1},
        "requiredParam": "maxOpenPositions",
    },
    "max_symbol_position": {
        "group": "position",
        "subjectScope": "position_group",
        "phase": "pre_trade",
        "params": {"maxSymbolPosition": 100},
        "requiredParam": "maxSymbolPosition",
    },
    "max_position_age": {
        "group": "position",
        "subjectScope": "position_group",
        "phase": "continuous",
        "params": {"maxAgeSeconds": 14400},
        "requiredParam": "maxAgeSeconds",
    },
    "max_unrealized_loss": {
        "group": "position",
        "subjectScope": "position_group",
        "phase": "continuous",
        "params": {"maxUnrealizedLoss": 500},
        "requiredParam": "maxUnrealizedLoss",
    },
}

_SESSION_LOCAL_WINDOWS: dict[str, tuple[tuple[str, str, str], ...]] = {
    "RTH": (("RTH", "09:30", "16:00"),),
    "ETH": (
        ("ETH overnight", "18:00", "09:30"),
        ("ETH afternoon", "16:00", "17:00"),
    ),
}


def _utc_clock_for_local(clock: str, timezone_name: str, *, daylight: bool) -> str:
    hour_text, minute_text = clock.split(":", 1)
    month = 7 if daylight else 1
    local = datetime(
        2026, month, 15, int(hour_text), int(minute_text), tzinfo=ZoneInfo(timezone_name)
    )
    converted = local.astimezone(timezone.utc)
    return f"{converted.hour:02d}:{converted.minute:02d}"


def _require_supported_utc_window_ids(windows: Any) -> None:
    """Canonical UTC windows must not disappear on compile or load/save."""
    if not isinstance(windows, Sequence) or isinstance(windows, (str, bytes)):
        return
    for index, item in enumerate(windows):
        if not isinstance(item, Mapping):
            continue
        # Legacy editor-local clocks are converted below before checking their
        # generated canonical identity. They do not enter the UTC passthrough.
        if item.get("start") is not None or item.get("startTime") is not None:
            continue
        window_id = str(item.get("windowId") or "").strip()
        if window_id not in {"RTH", "ETH.1", "ETH.2"} and not (
                window_id.startswith("custom.") and window_id[len("custom."):].strip()):
            raise ValueError(
                f"time_window_gate windows[{index}].windowId {window_id!r} is unsupported; "
                "use RTH, ETH.1, ETH.2 or custom.<stable-id> for canonical UTC windows"
            )


def normalize_time_window_gate_params(params: Mapping[str, Any] | None) -> dict[str, Any]:
    """Compile editor-local session windows into recurring UTC thresholds."""

    values = dict(params or {})
    timezone_name = str(values.get("timezone") or "America/New_York").strip()
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"unknown IANA timezone: {timezone_name}") from exc
    existing_windows = values.get("windows")
    _require_supported_utc_window_ids(existing_windows)
    has_legacy_local_windows = (
        isinstance(existing_windows, Sequence)
        and not isinstance(existing_windows, (str, bytes))
        and any(
            isinstance(item, Mapping)
            and (item.get("start") is not None or item.get("startTime") is not None)
            for item in existing_windows
        )
    )
    raw_sessions = values.get("sessions")
    default_sessions: Sequence[str] = (
        () if raw_sessions is None and has_legacy_local_windows else ("RTH", "ETH")
    )
    sessions = [
        str(item).strip().upper()
        for item in (
            raw_sessions
            if isinstance(raw_sessions, Sequence) and not isinstance(raw_sessions, (str, bytes))
            else default_sessions
        )
        if str(item).strip().upper() in _SESSION_LOCAL_WINDOWS
    ]
    sessions = list(dict.fromkeys(sessions))
    local_windows: list[tuple[str, str, str, str]] = []
    for session in sessions:
        for index, (label, start, end) in enumerate(_SESSION_LOCAL_WINDOWS[session]):
            suffix = "" if len(_SESSION_LOCAL_WINDOWS[session]) == 1 else f".{index + 1}"
            local_windows.append((f"{session}{suffix}", label, start, end))
    custom_windows_supplied = "customWindows" in values
    raw_custom = values.get("customWindows")
    if isinstance(raw_custom, Sequence) and not isinstance(raw_custom, (str, bytes)):
        for index, item in enumerate(raw_custom):
            if not isinstance(item, Mapping):
                continue
            start = str(item.get("start") or "").strip()
            end = str(item.get("end") or "").strip()
            if not start or not end:
                continue
            window_id = str(item.get("windowId") or f"custom.{index + 1}").strip()
            label = str(item.get("label") or f"Custom {index + 1}").strip()
            local_windows.append((window_id, label, start, end))
    if has_legacy_local_windows:
        for index, item in enumerate(existing_windows):
            if not isinstance(item, Mapping):
                continue
            start = str(item.get("start") or item.get("startTime") or "").strip()
            end = str(item.get("end") or item.get("endTime") or "").strip()
            if not start or not end:
                continue
            window_id = str(item.get("windowId") or f"custom.{index + 1}").strip()
            label = str(item.get("label") or f"Custom {index + 1}").strip()
            local_windows.append((window_id, label, start, end))
    # Already-canonical custom UTC windows survive a load/save cycle without
    # storing local threshold clocks.
    if (
        not custom_windows_supplied
        and isinstance(existing_windows, Sequence)
        and not isinstance(existing_windows, (str, bytes))
    ):
        known_ids = {window_id for window_id, *_ in local_windows}
        for item in existing_windows:
            if not isinstance(item, Mapping):
                continue
            window_id = str(item.get("windowId") or "").strip()
            if not window_id.startswith("custom.") or window_id in known_ids:
                continue
            required = ("startUtcStandard", "endUtcStandard", "startUtcDaylight", "endUtcDaylight")
            if all(str(item.get(key) or "").strip() for key in required):
                local_windows.append((window_id, str(item.get("label") or window_id), "", ""))
    windows: list[dict[str, str]] = []
    existing_by_id = {
        str(item.get("windowId") or ""): dict(item)
        for item in (existing_windows or [])
        if isinstance(item, Mapping)
    }
    for window_id, label, start, end in local_windows:
        if not start or not end:
            existing = existing_by_id[window_id]
            windows.append(
                {
                    key: str(existing[key])
                    for key in (
                        "windowId",
                        "label",
                        "startUtcStandard",
                        "endUtcStandard",
                        "startUtcDaylight",
                        "endUtcDaylight",
                    )
                }
            )
            continue
        try:
            windows.append(
                {
                    "windowId": window_id,
                    "label": label,
                    "startUtcStandard": _utc_clock_for_local(start, timezone_name, daylight=False),
                    "endUtcStandard": _utc_clock_for_local(end, timezone_name, daylight=False),
                    "startUtcDaylight": _utc_clock_for_local(start, timezone_name, daylight=True),
                    "endUtcDaylight": _utc_clock_for_local(end, timezone_name, daylight=True),
                }
            )
        except (ValueError, IndexError) as exc:
            raise ValueError(f"invalid trading window {label}: {start}-{end}") from exc
    _require_supported_utc_window_ids(windows)
    values.pop("customWindows", None)
    values["timezone"] = timezone_name
    values["sessions"] = sessions
    values["windows"] = windows
    return values


def normalize_strategy_risk_rule_params(
    rule_type: str, params: Mapping[str, Any] | None
) -> dict[str, Any]:
    values = dict(params or {})
    if rule_type == "no_overnight_positions":
        return normalize_no_overnight_params(values)
    if rule_type == "time_window_gate":
        return normalize_time_window_gate_params(values)
    if rule_type == "cooldown_after_realized_loss":
        if values.get("cooldownSeconds") is None:
            values["cooldownSeconds"] = values.get("seconds", values.get("cooldown_seconds"))
        values.pop("seconds", None)
        values.pop("cooldown_seconds", None)
    elif rule_type == "max_position_age":
        if values.get("maxAgeSeconds") is None:
            seconds = values.get("max_age_seconds", values.get("maxPositionAgeSeconds"))
            if seconds is None:
                minutes = values.get("maxAgeMinutes", values.get("max_age_minutes"))
                if isinstance(minutes, (int, float)) and not isinstance(minutes, bool):
                    seconds = minutes * 60
            if seconds is None:
                seconds = values.get("value")
            values["maxAgeSeconds"] = seconds
        for alias in (
            "max_age_seconds",
            "maxPositionAgeSeconds",
            "maxAgeMinutes",
            "max_age_minutes",
            "value",
        ):
            values.pop(alias, None)
    elif rule_type == "max_open_positions":
        if values.get("maxOpenPositions") is None:
            values["maxOpenPositions"] = values.get(
                "max_open_positions",
                values.get("value"),
            )
        values.pop("max_open_positions", None)
        values.pop("value", None)
    elif rule_type == "max_unrealized_loss":
        if values.get("maxUnrealizedLoss") is None:
            values["maxUnrealizedLoss"] = values.get(
                "max_unrealized_loss",
                values.get("maxLoss", values.get("value")),
            )
        for alias in ("max_unrealized_loss", "maxLoss", "value"):
            values.pop(alias, None)
    return values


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
    if type_token == "sourceexecution":
        return SOURCE_EXECUTION_EE_SEMANTIC if values.get("schemaVersion") == "pine-ema-reclaim.v1" else None
    if type_token == "sourcecashsessionhold":
        return CASH_SESSION_HOLD_EE_SEMANTIC if not values else None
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
        if mode == "reference_price":
            return "take_profit.reference_price"
        if mode in {"fixed_points", "atr_multiple"}:
            return f"take_profit.{mode}"
        if mode in {"percent", "percentage", "pct"}:
            return "take_profit.percent"
        if mode in {"risk_reward", "rr", "r_multiple"} or values.get("rr") is not None:
            return "take_profit.rr"
        return None
    if type_token == "partialtakeprofit" and mode == "reference_price":
        return "partial_take_profit.reference_price"
    if type_token == "timestop":
        if values.get("minMfeRR") is not None or values.get("min_mfe_rr") is not None:
            return "time_stop.mfe_below_rr"
        if (
            values.get("onlyWhenNotProfitable") is True
            or values.get("only_when_not_profitable") is True
        ):
            return "time_stop.not_profitable"
        return "time_stop.max_holding"
    if type_token == "emergencyexit":
        trigger = str(values.get("trigger") or "").strip().lower()
        if trigger == "account_risk_exit_intent":
            return "emergency_exit.account_risk_intent"
        return "emergency_exit.engine_or_order_error"
    return {
        "maxunrealizedloss": "max_unrealized_loss.points",
        "staledataexit": "stale_data.freeze_or_exit",
        "partialtakeprofit": "partial_take_profit.rr_ladder",
        "breakeven": "break_even.after_rr",
        "trailingstop": "trailing_stop.atr",
        "mainprotection": "protection.staged",
        "profitgiveback": "profit_giveback.percent",
        "reversesignal": "reverse_signal.reduce_then_close",
        "trendinvalidation": "trend_invalidation.close_confirmed",
        "sessionclose": "session_close.flatten",
    }.get(type_token)


def require_executable_ee_rule(
    rule_type: str,
    params: Mapping[str, Any],
    *,
    rule_id: str,
    layer: str,
    expected_semantic: str | None = None,
) -> str:
    """Validate every enabled rule before it can silently disappear at execution.

    V3's declared semantic must survive compilation to the legacy type/params
    representation. Numeric strings remain accepted because V3 canonicalizes
    decimal values to strings; percentage values are never rescaled.
    """

    semantic = resolve_ee_rule_semantic(rule_type, params)
    if semantic is None:
        raise ValueError(
            f"EE rule {rule_id}: unsupported or ambiguous type/mode/unit; "
            "hardStop requires an explicit mode or unit (for example "
            "mode=fixed_points, unit=points, value=4)."
        )
    if expected_semantic is not None and semantic != expected_semantic:
        raise ValueError(
            f"EE rule {rule_id}: declared semantic {expected_semantic} "
            f"does not match executable semantic {semantic}."
        )
    if semantic == SOURCE_EXECUTION_EE_SEMANTIC:
        from .source_execution_contract import validate_source_execution_ee_params
        validate_source_execution_ee_params(params)
    expected_layer = _EE_RULES[semantic]["layer"]
    if expected_layer != layer:
        raise ValueError(f"EE rule {rule_id}: {semantic} belongs to the {expected_layer} layer.")

    def positive(value: Any, *, fraction: bool = False) -> bool:
        if isinstance(value, bool):
            return False
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return False
        return math.isfinite(number) and number > 0 and (not fraction or number <= 1)

    side_values = params.get('valueBySide')
    if 'valueBySide' in params:
        if semantic != 'take_profit.fixed_points':
            raise ValueError(f'EE rule {rule_id}: valueBySide is supported only for take_profit.fixed_points.')
        if 'value' in params:
            raise ValueError(f'EE rule {rule_id}: value and valueBySide are mutually exclusive.')
        if (not isinstance(side_values, Mapping) or set(side_values) != {'long','short'}
                or any(not positive(side_values[side]) for side in ('long','short'))):
            raise ValueError(f'EE rule {rule_id}: valueBySide requires exactly long and short finite positive distances.')
    positive_key = {
        "hard_stop.fixed_points": "value",
        "hard_stop.percent": "value",
        "hard_stop.atr_multiple": "value",
        "take_profit.fixed_points": "value",
        "take_profit.atr_multiple": "value",
        "take_profit.rr": "rr",
    }.get(semantic)
    if semantic == 'take_profit.fixed_points' and 'valueBySide' in params:
        positive_key = None
    if positive_key is not None and not positive(params.get(positive_key)):
        raise ValueError(f"EE rule {rule_id}: {semantic} requires finite positive {positive_key}.")
    if semantic in {"take_profit.reference_price", "partial_take_profit.reference_price"}:
        reference = params.get("reference")
        if not isinstance(reference, str) or not reference.strip():
            raise ValueError(f"EE rule {rule_id}: reference take profit requires a non-empty reference name.")
        allowed = {"mode", "reference", "orderType"}
        if semantic == "partial_take_profit.reference_price":
            allowed.add("closeQuantity")
            if not positive(params.get("closeQuantity")):
                raise ValueError(f"EE rule {rule_id}: partial reference target requires closeQuantity > 0.")
        if set(params) - allowed:
            raise ValueError(f"EE rule {rule_id}: reference take profit contains unsupported parameters.")
        if params.get("orderType") not in {None, "limit"}:
            raise ValueError(f"EE rule {rule_id}: reference take profit requires limit orderType.")
    if semantic == "partial_take_profit.rr_ladder":
        levels = params.get("levels")
        if not isinstance(levels, (list, tuple)) or not levels:
            raise ValueError(f"EE rule {rule_id}: partial take profit requires non-empty levels.")
        seen_rr: set[float] = set()
        for index, level in enumerate(levels):
            if (
                not isinstance(level, Mapping)
                or not positive(level.get("atRR"))
                or not positive(level.get("closePercent"), fraction=True)
            ):
                raise ValueError(
                    f"EE rule {rule_id}: levels[{index}] requires finite atRR > 0 "
                    "and closePercent in (0, 1] (use 0.5/1, not 50/100)."
                )
            rr = float(level["atRR"])
            if rr in seen_rr:
                raise ValueError(f"EE rule {rule_id}: duplicate atRR {rr} cannot execute twice.")
            seen_rr.add(rr)
    return semantic


def require_executable_exit_engine_spec(
    spec: ExitEngineSpec,
    *,
    context: str = "Exit execution",
) -> ExitEngineSpec:
    """Reject an EE contract that cannot own any position exit."""

    if not spec.enabled or spec.strategy_ee_spec is None:
        raise ValueError(f"{context} requires an enabled strategyEESpec.")
    rules = (
        *spec.strategy_ee_spec.layers.risk,
        *spec.strategy_ee_spec.layers.profit,
        *spec.strategy_ee_spec.layers.state,
    )
    executable = []
    for rule in rules:
        if rule.enabled:
            require_executable_ee_rule(
                rule.type, rule.params, rule_id=rule.rule_id, layer=rule.layer
            )
            executable.append(rule)
    if any(resolve_ee_rule_semantic(rule.type, rule.params) in {
            SOURCE_EXECUTION_EE_SEMANTIC, CASH_SESSION_HOLD_EE_SEMANTIC} for rule in executable) and len(executable) != 1:
        raise ValueError("source_execution_ee_must_be_exclusive")
    if not executable:
        raise ValueError(
            f"{context} requires at least one enabled executable EE rule; "
            "strategy signals are not an exit fallback."
        )
    if sum(resolve_ee_rule_semantic(rule.type, rule.params) == "take_profit.reference_price" for rule in executable) > 1:
        raise ValueError("Only one enabled reference take-profit target may bind a position.")
    return spec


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
    "ee_template.strategy_signal_close": EETemplate(
        template_id="ee_template.strategy_signal_close",
        rules=("reverse_signal.reduce_then_close",),
        params={
            "mode": "close_immediately",
            "policy": "close_only",
            "ownershipScope": "any_route",
        },
    ),
    "ee_template.fixed_rr": EETemplate(
        template_id="ee_template.fixed_rr",
        rules=("hard_stop.fixed_points", "take_profit.rr"),
        params={"fixedStopPoints": 40.0, "riskRatio": 2.0},
    ),
    "ee_template.atr_rr": EETemplate(
        template_id="ee_template.atr_rr",
        rules=("hard_stop.atr_multiple", "take_profit.rr"),
        params={"atrPeriod": 14, "atrMultiple": 1.0, "riskRatio": 2.0},
    ),
    "ee_template.trail_atr_rr": EETemplate(
        template_id="ee_template.trail_atr_rr",
        rules=("trailing_stop.atr",),
        params={"atrPeriod": 14, "atrMultiple": 1.0, "riskRatio": 2.0, "activateAtRR": 0.0},
    ),
    "ee_template.scalping_fixed_rr": EETemplate(
        template_id="ee_template.scalping_fixed_rr",
        rules=(
            "hard_stop.fixed_points",
            "take_profit.rr",
            "time_stop.not_profitable",
            "stale_data.freeze_or_exit",
        ),
        params={"timeframe": "1m", "hardStopPoints": 8, "takeProfitRR": 1.5, "maxHoldingBars": 8},
    ),
    "ee_template.intraday_trend_atr_trailing": EETemplate(
        template_id="ee_template.intraday_trend_atr_trailing",
        rules=(
            "hard_stop.atr_multiple",
            "break_even.after_rr",
            "protection.staged",
        ),
        params={
            "timeframe": "5m",
            "atrPeriod": 14,
            "hardStopAtr": 2.0,
            "breakEvenAtRR": 1.2,
            "stages": [
                {
                    "stageId": "trend-atr",
                    "activation": {"metric": "profit_r", "threshold": 1.8},
                    "reference": {"mode": "atr", "distance": 2.2},
                },
                {
                    "stageId": "impulse-bar-retrace",
                    "activation": {"metric": "mfe_r", "threshold": 3.0},
                    "reference": {
                        "mode": "bar_retrace", "fraction": 0.5,
                        "impulse": {"minRangeAtr": 1.5, "minCloseLocation": 0.75},
                    },
                },
            ],
        },
    ),
    "ee_template.breakout_partial_profit": EETemplate(
        template_id="ee_template.breakout_partial_profit",
        rules=(
            "hard_stop.atr_multiple",
            "take_profit.rr",
            "partial_take_profit.rr_ladder",
            "break_even.after_rr",
            "trailing_stop.atr",
        ),
        params={
            "hardStopAtr": 2.5,
            "takeProfitRR": 5.0,
            "partialLevels": [
                {"atRR": 1.25, "closePercent": 0.33},
            ],
            "breakEvenAtRR": 1.0,
            "trailActivateAtRR": 1.5,
            "trailAtr": 2.2,
            "riskRatio": 2.0,
        },
    ),
    "ee_template.trend_reversal": EETemplate(
        template_id="ee_template.trend_reversal",
        rules=("hard_stop.atr_multiple", "take_profit.rr", "reverse_signal.reduce_then_close"),
        params={
            "hardStopAtr": 2.0,
            "atrPeriod": 14,
            "takeProfitRR": 4.0,
            "policy": "close_only",
            "ownershipScope": "any_route",
        },
    ),
    "ee_template.mean_reversion_time_stop": EETemplate(
        template_id="ee_template.mean_reversion_time_stop",
        rules=(
            "hard_stop.fixed_points",
            "take_profit.rr",
            "time_stop.not_profitable",
            "profit_giveback.percent",
        ),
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


def _fixed_take_profit_params_schema() -> dict[str, Any]:
    return {'type':'object', 'required':['mode'],
        'description':'Fixed point distance from the actual filled entry; choose scalar value or the complete static long/short map.',
        'properties':{'mode':{'const':'fixed_points'},
            'value':{'type':'number','exclusiveMinimum':0},
            'valueBySide':{'type':'object','additionalProperties':False,'required':['long','short'],
                'properties':{side:{'type':'number','exclusiveMinimum':0} for side in ('long','short')}}},
        'oneOf':[{'required':['value'],'not':{'required':['valueBySide']}},
                 {'required':['valueBySide'],'not':{'required':['value']}}]}


def get_ee_requirement_materialization_contract() -> dict[str, Any]:
    """Describe which Strategy Intent EE requirements can become static Runtime Specs."""

    workflow_unsupported_semantics = {
        "stale_data.freeze_or_exit": {
            "owner": "asset_exit_policy",
            "reason": "Asset/session safety semantics are forbidden in strategy-exit-lifecycle.v3.",
        },
        "emergency_exit.engine_or_order_error": {
            "owner": "asset_exit_policy",
            "reason": "Asset/session safety semantics are forbidden in strategy-exit-lifecycle.v3.",
        },
        "emergency_exit.account_risk_intent": {
            "owner": "asset_exit_policy",
            "reason": "Asset/session safety semantics are forbidden in strategy-exit-lifecycle.v3.",
        },
        "session_close.flatten": {
            "owner": "asset_exit_policy",
            "reason": "Session-close flatten belongs to the asset exit policy and is forbidden in strategy-exit-lifecycle.v3.",
        },
    }
    return {
        "contractVersion": "ee_requirement_materialization.v3",
        "target": "runtimeSpecs.eeSpec strategy-exit-lifecycle.v3",
        "registeredSemantics": sorted(_EE_RULES),
        "supportedSemantics": sorted(set(_EE_RULES) - set(workflow_unsupported_semantics)),
        "workflowUnsupportedSemantics": workflow_unsupported_semantics,
        "graphProducerInputs": "unsupported",
        "graphProducerInputPolicy": (
            "runtimeSpecs.eeSpec rules are static configuration and cannot consume "
            "producerRequirementId feature inputs. Feature-dependent targets, triggers, "
            "conditions, or feature-dependent side-specific values remain deferred until the dynamic EE "
            "runtime and interaction contract is implemented."
            " take_profit.fixed_points supports a complete static valueBySide long/short map "
            "selected by the filled position side, mutually exclusive with scalar value."
            " The narrow take_profit.reference_price exception binds a named signal.referenceLevels "
            "value once at entry; it does not enable arbitrary graph producer inputs or moving targets."
        ),
        "exactBindingPolicy": (
            "A registered EE semantic is only EXACT when its positive static contract is satisfied. "
            "Missing required static parameters are deferred/omitted even when no forbidden dynamic "
            "field or graph producer input is present."
        ),
        "staticRuleContracts": {
            SOURCE_EXECUTION_EE_SEMANTIC: {
                "requiredParams": ["schemaVersion", "sourceHash", "sourceCodeHash", "contractHash", "instrumentId"],
                "supportedParams": ["schemaVersion", "sourceHash", "sourceCodeHash", "contractHash", "instrumentId"],
                "owner": "source_execution_contract",
                "executionPolicy": "source owner only; generic evaluate_ee rejects",
            },
            "take_profit.fixed_points": {
                "requiredParams": ["mode"],
                "valueAlternatives": ["value", "valueBySide"],
                "valueBySideShape": {"long":"finite number > 0", "short":"finite number > 0"},
                "anchor": "actual filled entry price and position side",
                "triggerParamsSchema": _fixed_take_profit_params_schema(),
            },
            "take_profit.reference_price": {
                "requiredParams": ["mode", "reference"],
                "supportedParams": ["mode", "reference", "orderType"],
                "referenceBinding": "entry signal referenceLevels; frozen once per filled position",
                "tickRounding": "long floor; short ceiling",
                "missingReferencePolicy": "explicit risk exit; no fallback target",
            },
            "partial_take_profit.reference_price": {
                "requiredParams": ["mode", "reference", "closeQuantity"],
                "supportedParams": ["mode", "reference", "closeQuantity", "orderType"],
                "referenceBinding": "immutable entry signal referenceLevels",
                "quantityPolicy": "close at most closeQuantity remaining units once; preserve residual stop and final target",
            },
            "partial_take_profit.rr_ladder": {
                "requiredParams": ["levels"],
                "levelShape": {"atRR": "number > 0", "closePercent": "number in (0, 1]"},
                "forbiddenDynamicFields": [
                    "longLevels",
                    "shortLevels",
                    "rrInput",
                    "sourceTarget",
                ],
            },
            "break_even.after_rr": {
                "requiredParams": ["activateAtRR"],
                "optionalParams": ["offset", "offsetTicks"],
                "forbiddenDynamicFields": ["longTriggerRRInput", "shortTriggerRRInput"],
            },
            "time_stop.max_holding": {
                "supportedParams": ["maxHoldingBars", "maxHoldingSeconds"],
                "forbiddenDynamicFields": ["condition"],
            },
            "trend_invalidation.close_confirmed": {
                "forbiddenDynamicFields": ["longCondition", "shortCondition"],
            },
        },
        "deferredDisposition": {
            "criticality": "quality",
            "allowDegradation": True,
            "bindingStatus": "OMITTED",
            "summaryRequired": True,
        },
    }


def ee_requirement_materialization_issue(
    mode: str,
    params: Mapping[str, Any] | None,
    inputs: Sequence[object] | None,
) -> str | None:
    """Return why an Intent EE rule cannot be represented by today's static EE Spec."""

    normalized_mode = str(mode or "").strip()
    if normalized_mode not in _EE_RULES:
        return None
    unsupported = get_ee_requirement_materialization_contract()[
        "workflowUnsupportedSemantics"
    ].get(normalized_mode)
    if isinstance(unsupported, Mapping):
        return (
            f"EE behavior `{normalized_mode}` is registered for `{unsupported['owner']}`, but "
            "cannot be materialized in Workflow runtimeSpecs.eeSpec because "
            f"{unsupported['reason']} The optional behavior must be disclosed as omitted "
            "instead of being bound EXACT."
        )
    for item in inputs or ():
        if isinstance(item, Mapping) and str(item.get("producerRequirementId") or "").strip():
            return (
                f"EE behavior `{normalized_mode}` depends on graph-produced feature inputs, but "
                "runtimeSpecs.eeSpec is static and has no registered feature-input materialization "
                "path. This dynamic EE behavior is deferred by the current platform scope."
            )

    values = params if isinstance(params, Mapping) else {}
    if normalized_mode == SOURCE_EXECUTION_EE_SEMANTIC:
        from .source_execution_contract import validate_source_execution_ee_params
        try:
            validate_source_execution_ee_params(values)
        except ValueError as exc:
            return f"Source execution EE binding is invalid: {exc}"
        return None
    dynamic_fields_by_mode = {
        "partial_take_profit.rr_ladder": {
            "longLevels",
            "shortLevels",
            "rrInput",
            "sourceTarget",
        },
        "break_even.after_rr": {"longTriggerRRInput", "shortTriggerRRInput"},
        "time_stop.max_holding": {"condition"},
        "trend_invalidation.close_confirmed": {"longCondition", "shortCondition"},
    }

    def nested_keys(value: object) -> set[str]:
        if isinstance(value, Mapping):
            return {
                str(key)
                for key, nested in value.items()
            } | {
                nested_key
                for nested in value.values()
                for nested_key in nested_keys(nested)
            }
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            return {nested_key for nested in value for nested_key in nested_keys(nested)}
        return set()

    forbidden = dynamic_fields_by_mode.get(normalized_mode, set()) & nested_keys(values)
    if forbidden:
        return (
            f"EE behavior `{normalized_mode}` uses deferred dynamic field(s): "
            f"{', '.join(sorted(forbidden))}. The registered runtime rule accepts only static "
            "triggerParams in the current platform scope."
        )

    static_contract = get_ee_requirement_materialization_contract()[
        "staticRuleContracts"
    ].get(normalized_mode)
    required_params = (
        static_contract.get("requiredParams", [])
        if isinstance(static_contract, Mapping)
        else []
    )
    missing = [
        str(param)
        for param in required_params
        if values.get(str(param)) is None
        or (
            isinstance(values.get(str(param)), Sequence)
            and not isinstance(values.get(str(param)), (str, bytes, bytearray))
            and not values.get(str(param))
        )
    ]
    if missing:
        return (
            f"EE behavior `{normalized_mode}` is missing required static parameter(s): "
            f"{', '.join(missing)}. Registration of the semantic alone is insufficient for an "
            "EXACT binding; the requirement remains deferred by the current platform scope."
        )

    if normalized_mode == "partial_take_profit.rr_ladder":
        levels = values.get("levels")
        if not isinstance(levels, Sequence) or isinstance(
            levels, (str, bytes, bytearray)
        ):
            return (
                "EE behavior `partial_take_profit.rr_ladder` requires static `levels` as an "
                "array of {atRR, closePercent} objects."
            )
        for index, level in enumerate(levels):
            if not isinstance(level, Mapping):
                return (
                    "EE behavior `partial_take_profit.rr_ladder` requires every static level "
                    f"to be an object; levels[{index}] is invalid."
                )
            at_rr = level.get("atRR")
            close_percent = level.get("closePercent")
            if (
                not isinstance(at_rr, (int, float))
                or isinstance(at_rr, bool)
                or at_rr <= 0
                or not isinstance(close_percent, (int, float))
                or isinstance(close_percent, bool)
                or close_percent <= 0
                or close_percent > 1
            ):
                return (
                    "EE behavior `partial_take_profit.rr_ladder` requires every static level "
                    f"to contain numeric atRR > 0 and closePercent in (0, 1]; levels[{index}] "
                    "is invalid."
                )
    if normalized_mode == 'take_profit.fixed_points':
        try:
            require_executable_ee_rule('takeProfit', values, rule_id=normalized_mode,
                layer='profit',expected_semantic=normalized_mode)
        except ValueError as error:
            return str(error)
    return None


def get_risk_rule_registry() -> set[str]:
    return set(_RISK_RULES)


def get_strategy_risk_rule_registry() -> dict[str, dict[str, Any]]:
    """Return the Risk Spec settings that Studio can execute end to end."""

    return {
        rule_type: {
            **metadata,
            "params": dict(metadata["params"]),
        }
        for rule_type, metadata in STRATEGY_RISK_RULE_CONTRACTS.items()
    }


def build_strategy_risk_overlay_v3_json_schema() -> dict[str, Any]:
    """Build the authoritative Strategy Risk V3 schema used by LLM prompts.

    Studio's settings catalog and every Workflow generator must describe the
    same rule identifiers, bindings, and parameter names.  Keeping the schema
    beside the executable registry prevents the portfolio-count limit
    ``max_open_positions`` from being mistaken for the single-symbol quantity
    limit ``max_symbol_position``.
    """

    registry = get_strategy_risk_rule_registry()
    utc_clock = {
        "type": "string",
        "pattern": r"^(?:[01]\d|2[0-3]):[0-5]\d$",
        "description": "Recurring UTC HH:MM clock; never save a local clock here.",
    }
    utc_window_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "windowId",
            "label",
            "startUtcStandard",
            "endUtcStandard",
            "startUtcDaylight",
            "endUtcDaylight",
        ],
        "properties": {
            "windowId": {"type": "string", "minLength": 1,
                         "pattern": r"^(?:RTH|ETH\.[12]|custom\..+)$",
                         "description": "Canonical UTC window identity: RTH, ETH.1, ETH.2 or custom.<stable-id>."},
            "label": {"type": "string", "minLength": 1},
            "startUtcStandard": dict(utc_clock),
            "endUtcStandard": dict(utc_clock),
            "startUtcDaylight": dict(utc_clock),
            "endUtcDaylight": dict(utc_clock),
        },
    }
    param_schemas: dict[str, dict[str, Any]] = {}
    for rule_type, metadata in registry.items():
        required_param = str(metadata["requiredParam"])
        if rule_type == "no_overnight_positions":
            from .fixed_session import fixed_session_schema
            param_schemas[rule_type] = {
                "type": "object", "additionalProperties": False,
                "required": list(NO_OVERNIGHT_DEFAULT_PARAMS),
                "description": "Use explicit exchange windows or an explicitly configured fixedSession clock. Fixed mode needs no exchange calendar; DST follows its IANA timezone and early closes are not applied. noEntry must be >= forceClose.",
                "properties": {
                    **{name: {"type": "number", "minimum": 0, "default": default}
                       for name, default in NO_OVERNIGHT_DEFAULT_PARAMS.items()},
                    "fixedSession": fixed_session_schema(),
                },
            }
        elif rule_type == "time_window_gate":
            param_schemas[rule_type] = {
                "type": "object",
                "additionalProperties": False,
                "required": ["timezone", "sessions", "windows"],
                "properties": {
                    "timezone": {"type": "string", "default": "America/New_York"},
                    "sessions": {
                        "type": "array",
                        "uniqueItems": True,
                        "items": {"type": "string", "enum": ["RTH", "ETH"]},
                    },
                    "windows": {
                        "type": "array",
                        "minItems": 1,
                        "items": utc_window_schema,
                    },
                },
            }
        else:
            param_schemas[rule_type] = {
                "type": "object",
                "additionalProperties": False,
                "required": [required_param],
                "properties": {
                    required_param: {"type": "number", "exclusiveMinimum": 0},
                },
            }

    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["schemaVersion", "rules"],
        "properties": {
            "schemaVersion": {
                "type": "string",
                "const": "strategy-risk-overlay.v3",
            },
            "rules": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "ruleId",
                        "ruleType",
                        "subjectScope",
                        "phase",
                        "action",
                        "hardConstraint",
                        "params",
                    ],
                    "properties": {
                        "ruleId": {"type": "string", "minLength": 1},
                        "ruleType": {
                            "type": "string",
                            "enum": sorted(registry),
                        },
                        "subjectScope": {
                            "type": "string",
                            "enum": [
                                "strategy_portfolio",
                                "position_group",
                                "order_intent",
                            ],
                        },
                        "phase": {
                            "type": "string",
                            "enum": [
                                "pre_trade",
                                "pending_order",
                                "post_fill",
                                "continuous",
                                "exit",
                                "scheduled",
                                "recovery",
                            ],
                        },
                        "action": {
                            "type": "string",
                            "enum": ["allow", "degrade", "block", "halt", "mitigate"],
                        },
                        "hardConstraint": {"type": "boolean"},
                        "enabled": {"type": "boolean", "default": True},
                        "params": {"type": "object"},
                    },
                    "allOf": [
                        {
                            "if": {
                                "properties": {"ruleType": {"const": rule_type}},
                                "required": ["ruleType"],
                            },
                            "then": {
                                "properties": {
                                    "subjectScope": {"const": metadata["subjectScope"]},
                                    "phase": {"const": metadata["phase"]},
                                    "params": param_schemas[rule_type],
                                    **({"hardConstraint": {"const": True}, "action": {"enum": ["block", "halt", "mitigate"]}} if rule_type == "no_overnight_positions" else {}),
                                }
                            },
                        }
                        for rule_type, metadata in sorted(registry.items())
                    ],
                },
            },
        },
    }


def build_strategy_exit_lifecycle_v3_json_schema() -> dict[str, Any]:
    """Build the executable Strategy Exit Lifecycle V3 prompt schema.

    Workflow-generating prompts must use the same semantic registry and layer
    ownership as the runtime validator.  A generic ``dict`` schema allows an
    LLM to emit legacy ``ee.v2`` objects or invent unsupported semantics that
    fail only after the expensive generation step.
    """

    from .source_execution_contract import SOURCE_HASH, SOURCE_CODE_HASH
    registry = get_ee_rule_registry()
    static_contracts = get_ee_requirement_materialization_contract()["staticRuleContracts"]
    strategy_registry = {
        semantic: metadata
        for semantic, metadata in registry.items()
        if not semantic.startswith(("emergency_exit.", "session_close.", "stale_data."))
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["schemaVersion", "rules"],
        "properties": {
            "schemaVersion": {
                "type": "string",
                "const": "strategy-exit-lifecycle.v3",
            },
            "rules": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "ruleId",
                        "layer",
                        "semantic",
                        "enabled",
                        "triggerParams",
                    ],
                    "properties": {
                        "ruleId": {"type": "string", "minLength": 1},
                        "layer": {
                            "type": "string",
                            "enum": ["risk", "profit", "state"],
                        },
                        "semantic": {
                            "type": "string",
                            "enum": sorted(strategy_registry),
                        },
                        "enabled": {"type": "boolean"},
                        "triggerParams": {"type": "object"},
                    },
                    "allOf": [
                        {
                            "if": {
                                "properties": {"semantic": {"const": semantic}},
                                "required": ["semantic"],
                            },
                            "then": {
                                "properties": {
                                    "layer": {"const": metadata["layer"]},
                                    **({"triggerParams": _fixed_take_profit_params_schema()}
                                       if semantic == 'take_profit.fixed_points' else {}),
                                    **({"triggerParams": {
                                        "type": "object",
                                        "properties": ({
                                            "mode": {"const": "reference_price"},
                                            "reference": {"type": "string", "pattern": "\\S"},
                                            "orderType": {"const": "limit"},
                                        } if semantic == "take_profit.reference_price" else {
                                            key: {} for key in static_contracts[semantic]["supportedParams"]
                                        }),
                                        **({"required": ["mode", "reference"]} if semantic == "take_profit.reference_price" else {}),
                                        "additionalProperties": False,
                                    }} if "supportedParams" in static_contracts.get(semantic, {}) else {}),
                                    **({"triggerParams": {
                                        "type": "object", "additionalProperties": False,
                                        "required": static_contracts[semantic]["requiredParams"],
                                        "properties": {
                                            "schemaVersion": {"const": "pine-ema-reclaim.v1"},
                                            "sourceHash": {"const": SOURCE_HASH},
                                            "sourceCodeHash": {"const": SOURCE_CODE_HASH},
                                            "contractHash": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                                            "instrumentId": {"enum": ["future.MNQ", "future.NQ"]},
                                        },
                                    }} if semantic == SOURCE_EXECUTION_EE_SEMANTIC else {}),
                                }
                            },
                        }
                        for semantic, metadata in sorted(strategy_registry.items())
                    ],
                },
            },
        },
    }


@dataclass(slots=True, frozen=True)
class StrategyRiskTemplate:
    template_id: str
    name: str
    description: str
    category: str
    enabled_rules: tuple[str, ...]
    params: Mapping[str, Mapping[str, Any]]


STRATEGY_RISK_TEMPLATE_REGISTRY: dict[str, StrategyRiskTemplate] = {
    "risk_template.minimal_guardrails": StrategyRiskTemplate(
        template_id="risk_template.minimal_guardrails",
        name="Minimal Guardrails",
        description="Basic order, daily trade-count, and single-symbol position limits.",
        category="baseline",
        enabled_rules=("daily_trade_limit", "max_order_quantity", "max_open_positions", "max_symbol_position"),
        params={},
    ),
    "risk_template.conservative_intraday": StrategyRiskTemplate(
        template_id="risk_template.conservative_intraday",
        name="Conservative Intraday",
        description="RTH-only trading with a longer loss cooldown and tighter intraday loss boundaries.",
        category="intraday",
        enabled_rules=(
            "time_window_gate",
            "cooldown_after_realized_loss",
            "daily_trade_limit",
            "max_order_quantity",
            "max_risk_per_trade",
            "max_open_positions",
            "max_symbol_position",
            "max_position_age",
            "max_unrealized_loss",
        ),
        params={
            "time_window_gate": {"timezone": "America/New_York", "sessions": ["RTH"]},
            "cooldown_after_realized_loss": {"cooldownSeconds": 1800},
            "daily_trade_limit": {"maxTradesPerDay": 3},
            "max_risk_per_trade": {"maxRiskPerTrade": 250},
            "max_position_age": {"maxAgeSeconds": 7200},
            "max_unrealized_loss": {"maxUnrealizedLoss": 250},
        },
    ),
    "risk_template.balanced_intraday": StrategyRiskTemplate(
        template_id="risk_template.balanced_intraday",
        name="Balanced Intraday",
        description="RTH and ETH trading with balanced frequency, cooldown, age, and loss limits.",
        category="intraday",
        enabled_rules=(
            "time_window_gate",
            "cooldown_after_realized_loss",
            "daily_trade_limit",
            "max_order_quantity",
            "max_risk_per_trade",
            "max_open_positions",
            "max_symbol_position",
            "max_position_age",
            "max_unrealized_loss",
        ),
        params={
            "time_window_gate": {"timezone": "America/New_York", "sessions": ["RTH", "ETH"]},
            "cooldown_after_realized_loss": {"cooldownSeconds": 900},
            "daily_trade_limit": {"maxTradesPerDay": 6},
            "max_risk_per_trade": {"maxRiskPerTrade": 500},
            "max_position_age": {"maxAgeSeconds": 14400},
            "max_unrealized_loss": {"maxUnrealizedLoss": 500},
        },
    ),
    "risk_template.active_intraday": StrategyRiskTemplate(
        template_id="risk_template.active_intraday",
        name="Active Intraday",
        description="Higher-frequency RTH and ETH starting point with shorter cooldown and wider limits.",
        category="intraday",
        enabled_rules=(
            "time_window_gate",
            "cooldown_after_realized_loss",
            "daily_trade_limit",
            "max_order_quantity",
            "max_risk_per_trade",
            "max_open_positions",
            "max_symbol_position",
            "max_position_age",
            "max_unrealized_loss",
        ),
        params={
            "time_window_gate": {"timezone": "America/New_York", "sessions": ["RTH", "ETH"]},
            "cooldown_after_realized_loss": {"cooldownSeconds": 300},
            "daily_trade_limit": {"maxTradesPerDay": 12},
            "max_risk_per_trade": {"maxRiskPerTrade": 1000},
            "max_position_age": {"maxAgeSeconds": 21600},
            "max_unrealized_loss": {"maxUnrealizedLoss": 1000},
        },
    ),
}


def get_strategy_risk_template_registry() -> dict[str, StrategyRiskTemplate]:
    return dict(STRATEGY_RISK_TEMPLATE_REGISTRY)


def resolve_default_max_symbol_position(
    *, asset_class: str | None = None, symbols: list[str] | None = None
) -> int:
    normalized_asset_class = str(asset_class or "").strip().upper()
    asset_tokens = {
        item
        for item in normalized_asset_class.replace("-", "_").replace("/", "_").split("_")
        if item
    }
    if normalized_asset_class in _FUTURE_ASSET_CLASS_MARKERS or asset_tokens.intersection(
        _FUTURE_ASSET_CLASS_MARKERS
    ):
        return 2
    if normalized_asset_class in _STOCK_ASSET_CLASS_MARKERS or asset_tokens.intersection(
        _STOCK_ASSET_CLASS_MARKERS
    ):
        return 100
    normalized_symbols = [str(item).strip().upper() for item in symbols or [] if str(item).strip()]
    sorted_future_roots = sorted(_INDEX_FUTURE_ROOTS, key=len, reverse=True)
    if any(
        any(symbol == root or symbol.startswith(root) for root in sorted_future_roots)
        for symbol in normalized_symbols
    ):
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
    max_symbol_position = resolve_default_max_symbol_position(
        asset_class=asset_class, symbols=normalized_symbols
    )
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
                    "ruleId": "daily_trade_limit",
                    "type": "daily_trade_limit",
                    "enabled": True,
                    "params": {"maxTradesPerDay": 5},
                },
            ],
            "order": [
                {
                    "ruleId": "max_order_quantity",
                    "type": "max_order_quantity",
                    "enabled": True,
                    "params": {"maxQuantity": 1},
                }
            ],
            "position": [
                {
                    "ruleId": "max_open_positions",
                    "type": "max_open_positions",
                    "enabled": True,
                    "params": {"maxOpenPositions": 1},
                },
                {
                    "ruleId": "max_symbol_position",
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


def build_strategy_risk_template(
    template_id: str,
    *,
    workflow_id: str | None = None,
    strategy_id: str | None = None,
    symbols: list[str] | None = None,
    asset_class: str | None = None,
) -> dict[str, Any]:
    normalized_template_id = str(template_id or "").strip()
    aliases = {
        "minimal_guardrails": "risk_template.minimal_guardrails",
        "risk.minimal_guardrails": "risk_template.minimal_guardrails",
    }
    normalized_template_id = aliases.get(normalized_template_id, normalized_template_id)
    try:
        template = STRATEGY_RISK_TEMPLATE_REGISTRY[normalized_template_id]
    except KeyError as exc:
        raise KeyError(f"unknown strategy risk template: {template_id}") from exc

    spec = build_minimal_risk_management_spec(
        workflow_id=workflow_id,
        strategy_id=strategy_id,
        symbols=symbols,
        asset_class=asset_class,
    )
    if normalized_template_id == "risk_template.minimal_guardrails":
        return spec

    max_symbol_position = resolve_default_max_symbol_position(
        asset_class=asset_class, symbols=symbols
    )
    grouped_rules: dict[str, list[dict[str, Any]]] = {
        "preEntry": [],
        "order": [],
        "position": [],
        "account": [],
    }
    for rule_type in template.enabled_rules:
        contract = STRATEGY_RISK_RULE_CONTRACTS[rule_type]
        params = {
            **dict(contract["params"]),
            **dict(template.params.get(rule_type, {})),
        }
        if rule_type == "max_symbol_position":
            params["maxSymbolPosition"] = max_symbol_position
        params = normalize_strategy_risk_rule_params(rule_type, params)
        grouped_rules[str(contract["group"])].append(
            {
                "ruleId": rule_type,
                "type": rule_type,
                "enabled": True,
                "params": params,
            }
        )
    spec["rules"] = grouped_rules
    return spec


def build_default_order_spec(
    *, workflow_id: str | None = None, strategy_id: str | None = None
) -> dict[str, Any]:
    spec = {
        "schemaVersion": "order.v2",
        "templateId": "order_template.market",
        "enabled": True,
        "mode": "live_only",
        "defaults": {
            "orderType": "market",
            "timeInForce": "DAY",
            "allowLiveOrders": False,
            "requiresHumanReview": True,
        },
        "capabilities": {
            "allowedOrderTypes": ["MKT", "LMT"],
            "brokerSupportsStopOrders": False,
            "brokerSupportsTakeProfitOrders": False,
        },
        "entry": {
            "mode": "MARKET",
            "fallback": "REJECT_IF_NO_PRICE",
        },
        "exit": {
            "mode": "MARKET",
            "fallback": "REJECT_IF_NO_PRICE",
        },
        "riskGuards": {"maxSlippageTicks": 0, "rejectIfStaleQuoteSeconds": 5},
        "exitProtection": {
            "enabled": False,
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


@dataclass(slots=True, frozen=True)
class OrderTemplate:
    template_id: str
    name: str
    description: str
    entry_mode: str
    exit_mode: str
    order_style: str
    max_slippage_ticks: int


ORDER_TEMPLATE_REGISTRY: dict[str, OrderTemplate] = {
    "order_template.market": OrderTemplate(
        template_id="order_template.market",
        name="Market",
        description="Immediate market execution with bounded stale-quote checks.",
        entry_mode="MARKET",
        exit_mode="MARKET",
        order_style="market",
        max_slippage_ticks=0,
    ),
    "order_template.marketable_limit": OrderTemplate(
        template_id="order_template.marketable_limit",
        name="Marketable Limit",
        description="Price-bounded limit execution intended to cross the current quote.",
        entry_mode="MARKETABLE_LIMIT",
        exit_mode="MARKETABLE_LIMIT",
        order_style="marketable_limit",
        max_slippage_ticks=4,
    ),
    "order_template.passive": OrderTemplate(
        template_id="order_template.passive",
        name="Passive Limit",
        description="Non-marketable limit execution for price-sensitive, lower-urgency entries.",
        entry_mode="PASSIVE",
        exit_mode="MARKETABLE_LIMIT",
        order_style="passive",
        max_slippage_ticks=2,
    ),
}


def get_order_template_registry() -> dict[str, OrderTemplate]:
    return dict(ORDER_TEMPLATE_REGISTRY)


def build_order_template(
    template_id: str,
    *,
    workflow_id: str | None = None,
    strategy_id: str | None = None,
) -> dict[str, Any]:
    normalized_template_id = str(template_id or "").strip()
    try:
        template = ORDER_TEMPLATE_REGISTRY[normalized_template_id]
    except KeyError as exc:
        raise KeyError(f"unknown order template: {template_id}") from exc
    spec = build_default_order_spec(workflow_id=workflow_id, strategy_id=strategy_id)
    spec["templateId"] = template.template_id
    spec["defaults"]["orderType"] = template.order_style
    spec["entry"]["mode"] = template.entry_mode
    spec["exit"]["mode"] = template.exit_mode
    spec["riskGuards"]["maxSlippageTicks"] = template.max_slippage_ticks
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
                "ruleId": "hard_stop.fixed_points",
                "layer": "risk",
                "type": "hardStop",
                "enabled": True,
                "params": {
                    "mode": "fixed_points",
                    "value": hard_stop_points or 10,
                    "unit": "points",
                    "orderType": "stop_market",
                    "triggerMode": "realtime_price",
                    "orderLink": "broker_side_oco_preferred",
                },
            }
        ],
        "profit": [
            {
                "ruleId": "take_profit.rr",
                "layer": "profit",
                "type": "takeProfit",
                "enabled": True,
                "params": {
                    "mode": "risk_reward",
                    "rr": take_profit_rr or 2.0,
                    "action": "exit_position",
                    "orderType": "limit",
                    "triggerMode": "realtime_price",
                    "orderLink": "broker_side_oco_preferred",
                },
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
    atr_multiple: float = 1.0,
    activate_at_rr: float = 0.0,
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
        None
        if scenario == "trail_atr" and activate_at_rr == 0
        else (
            {
                "ruleId": "hard_stop.fixed_points",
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
                "ruleId": "hard_stop.atr_multiple",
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
    )
    profit_rules: list[dict[str, Any]] = (
        []
        if scenario == "trail_atr" and activate_at_rr == 0
        else [
            {
                "ruleId": "take_profit.rr",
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
    )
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
            "eeSpecId": _spec_identity(
                "ee",
                (
                    f"{workflow_id}:scenario:{scenario}:{fixed_stop_points}:{risk_ratio}:"
                    f"{atr_period}:{atr_multiple}:{activate_at_rr}"
                ),
            ),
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
                "layers": {
                    "risk": [risk_rule] if risk_rule is not None else [],
                    "profit": profit_rules,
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


def build_strategy_signal_exit_engine_spec(
    *,
    workflow_id: str,
    symbols: list[str],
    timeframe: str,
    ownership_scope: str = "any_route",
) -> ExitEngineSpec:
    """Build the canonical EE contract that closes only on an opposing strategy signal."""

    normalized_scope = str(ownership_scope or "any_route").strip().lower()
    if normalized_scope not in {"any_route", "entry_route_only"}:
        raise ValueError("ownershipScope must be any_route or entry_route_only")
    normalized_symbols = [str(item).strip().upper() for item in symbols if str(item).strip()]
    return ExitEngineSpec.model_validate(
        {
            "schemaVersion": "ee.v2",
            "eeSpecId": _spec_identity("ee", f"{workflow_id}:scenario:strategy_signal_close"),
            "enabled": True,
            "mode": "strategy_first",
            "strategyEESpec": {
                "templateId": "ee_template.strategy_signal_close",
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
                "layers": {
                    "risk": [],
                    "profit": [],
                    "state": [
                        {
                            "ruleId": "reverse_signal.reduce_then_close",
                            "layer": "state",
                            "type": "reverseSignal",
                            "enabled": True,
                            "params": {
                                "mode": "close_immediately",
                                "policy": "close_only",
                                "ownershipScope": normalized_scope,
                            },
                        }
                    ],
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
                            "ruleId": "hard_stop.percent",
                            "layer": "risk",
                            "type": "hardStop",
                            "enabled": True,
                            "params": {
                                "mode": "percent",
                                "value": stop_loss_pct or 0.005,
                                "unit": "pct",
                                "orderType": "stop_market",
                                "triggerMode": "realtime_price",
                                "orderLink": "broker_side_oco_preferred",
                            },
                        }
                    ],
                    "profit": [
                        {
                            "ruleId": "take_profit.percent",
                            "layer": "profit",
                            "type": "takeProfit",
                            "enabled": True,
                            "params": {
                                "mode": "percent",
                                "value": take_profit_pct or 0.01,
                                "action": "exit_position",
                                "orderType": "limit",
                                "triggerMode": "realtime_price",
                                "orderLink": "broker_side_oco_preferred",
                            },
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
    """Validate strategy risk and exit rules; execution and acceptance have separate owners."""
    issues: list[SpecValidationIssue] = []
    _validate_risk_spec(spec, issues)
    _validate_exit_engine_spec(spec, issues)
    return issues


def _validate_risk_spec(spec: StrategySpecDocument, issues: list[SpecValidationIssue]) -> None:
    risk = spec.risk_management_spec
    if not str(risk.risk_spec_id or "").strip():
        issues.append(
            SpecValidationIssue(
                severity="error",
                path="riskManagementSpec.riskSpecId",
                message="risk SPEC requires a stable riskSpecId",
            )
        )
    supported = {"risk.v2"}
    if spec.spec_layering_mode == "strategy_v3":
        supported.add("strategy-risk-runtime.v3")
    if risk.schema_version and risk.schema_version not in supported:
        issues.append(
            SpecValidationIssue(
                severity="error",
                path="riskManagementSpec.schemaVersion",
                message="unsupported risk schemaVersion",
            )
        )
    seen_rule_ids: set[str] = set()
    for group, rules in risk.rules.items():
        for index, rule in enumerate(rules):
            path = f"riskManagementSpec.rules.{group}[{index}]"
            rule_id = str(rule.get("ruleId") or rule.get("rule_id") or "").strip()
            if not rule_id:
                issues.append(
                    SpecValidationIssue(
                        severity="error", path=path, message="risk rule requires a stable ruleId"
                    )
                )
            elif rule_id in seen_rule_ids:
                issues.append(
                    SpecValidationIssue(
                        severity="error", path=path, message="duplicate risk ruleId"
                    )
                )
            else:
                seen_rule_ids.add(rule_id)
            rule_type = str(rule.get("type") or rule.get("ruleType") or "")
            if not rule_type:
                issues.append(
                    SpecValidationIssue(
                        severity="error", path=path, message="risk rule requires type"
                    )
                )
            elif rule_type not in _RISK_RULES:
                issues.append(
                    SpecValidationIssue(
                        severity="error", path=path, message=f"unsupported risk rule: {rule_type}"
                    )
                )
            contract = STRATEGY_RISK_RULE_CONTRACTS.get(rule_type)
            if contract is None:
                continue
            if group not in contract.get("runtimeScopes", [contract["group"]]):
                issues.append(
                    SpecValidationIssue(
                        severity="error",
                        path=path,
                        message=f"{rule_type} must be configured in risk group {contract['group']}",
                    )
                )
            if rule.get("enabled") is False:
                continue
            params = rule.get("params") if isinstance(rule.get("params"), Mapping) else {}
            if rule_type == "no_overnight_positions":
                try:
                    normalize_no_overnight_params(rule.get("params"))
                except ValueError as exc:
                    issues.append(SpecValidationIssue(severity="error", path=f"{path}.params", message=str(exc)))
                continue
            param_name = str(contract["requiredParam"])
            value = params.get(param_name)
            if rule_type == "time_window_gate":
                if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or not value:
                    issues.append(
                        SpecValidationIssue(
                            severity="error",
                            path=f"{path}.params.{param_name}",
                            message="enabled time_window_gate requires at least one UTC trading window",
                        )
                    )
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or float(value) <= 0:
                issues.append(
                    SpecValidationIssue(
                        severity="error",
                        path=f"{path}.params.{param_name}",
                        message=f"enabled {rule_type} requires a positive {param_name}",
                    )
                )


def _validate_exit_engine_spec(
    spec: StrategySpecDocument, issues: list[SpecValidationIssue]
) -> None:
    ee = spec.exit_engine_spec
    if ee is None:
        return
    if not str(ee.ee_spec_id or "").strip():
        issues.append(
            SpecValidationIssue(
                severity="error",
                path="exitEngineSpec.eeSpecId",
                message="exit engine SPEC requires a stable eeSpecId",
            )
        )
    if ee.schema_version != "ee.v2":
        issues.append(
            SpecValidationIssue(
                severity="error",
                path="exitEngineSpec.schemaVersion",
                message="unsupported exit engine schemaVersion",
            )
        )
    rules = _iter_ee_rules(ee)
    if any(resolve_ee_rule_semantic(r.type, r.params) == SOURCE_EXECUTION_EE_SEMANTIC for r in rules):
        try:
            require_executable_exit_engine_spec(ee)
        except ValueError as exc:
            issues.append(SpecValidationIssue(severity="error", path="exitEngineSpec", message=str(exc)))
    _validate_supported_ee_rules(rules, issues)
    _validate_canonical_ee_rule_params(rules, issues)
    _validate_timeframes(spec, ee, rules, issues)
    _validate_initial_risk(rules, issues)
    _validate_main_protection_exclusive(rules, issues)
    _validate_profit_monotonic(ee, rules, issues)
    _validate_trailing_atr_dependencies(rules, issues)


def _iter_ee_rules(ee: ExitEngineSpec) -> list[EERuleSpec]:
    if ee.strategy_ee_spec is None:
        return []
    layers = ee.strategy_ee_spec.layers
    return [*layers.risk, *layers.profit, *layers.state]


def _validate_supported_ee_rules(
    rules: list[EERuleSpec], issues: list[SpecValidationIssue]
) -> None:
    seen_rule_ids: set[str] = set()
    seen_enabled_semantics: set[str] = set()
    for rule in rules:
        path = f"exitEngineSpec.strategyEESpec.layers.{rule.layer}.{rule.rule_id}"
        if rule.rule_id in seen_rule_ids:
            issues.append(
                SpecValidationIssue(severity="error", path=path, message="duplicate EE ruleId")
            )
        seen_rule_ids.add(rule.rule_id)
        semantic = resolve_ee_rule_semantic(rule.type, rule.params)
        if semantic is None:
            issues.append(
                SpecValidationIssue(
                    severity="error",
                    path=path,
                    message=f"unsupported or ambiguous EE rule type/mode: {rule.type}",
                )
            )
            continue
        if rule.enabled and semantic in seen_enabled_semantics:
            issues.append(
                SpecValidationIssue(
                    severity="error",
                    path=path,
                    message=f"duplicate enabled EE rule semantic: {semantic}",
                )
            )
        if rule.enabled:
            seen_enabled_semantics.add(semantic)
        expected_layer = _EE_RULES[semantic]["layer"]
        if expected_layer != rule.layer:
            issues.append(
                SpecValidationIssue(
                    severity="error",
                    path=path,
                    message=f"EE rule type belongs to {expected_layer} layer",
                )
            )


def _validate_canonical_ee_rule_params(
    rules: list[EERuleSpec], issues: list[SpecValidationIssue]
) -> None:
    semantic_aliases = {
        "hard_stop.fixed_points": {"points", "stopDistancePoints", "hardStopPoints"},
        "hard_stop.atr_multiple": {"atrMultiplier", "atr_multiple", "multiplier"},
        "take_profit.rr": {
            "riskRatio",
            "riskRewardRatio",
            "risk_reward_ratio",
            "rMultiple",
            "r_multiple",
        },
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


def _validate_timeframes(
    spec: StrategySpecDocument,
    ee: ExitEngineSpec,
    rules: list[EERuleSpec],
    issues: list[SpecValidationIssue],
) -> None:
    subscribed = {
        str(item.timeframe).strip().lower().removeprefix("bar_")
        for item in spec.data_subscription_spec.subscriptions
        if item.stream == "bars" and item.timeframe
    }
    runtime_timeframe = ee.strategy_ee_spec.runtime.timeframe if ee.strategy_ee_spec else None
    required = (
        {str(runtime_timeframe).strip().lower().removeprefix("bar_")}
        if runtime_timeframe
        else set()
    )
    for rule in rules:
        for key in ("timeframe", "monitorTimeframe", "monitor_timeframe"):
            timeframe = rule.params.get(key)
            if timeframe:
                required.add(str(timeframe).strip().lower().removeprefix("bar_"))
    for timeframe in sorted(item for item in required if item):
        if subscribed and timeframe not in subscribed:
            issues.append(
                SpecValidationIssue(
                    severity="error",
                    path="exitEngineSpec.strategyEESpec.runtime.timeframe",
                    message=f"EE timeframe {timeframe} is not present in dataSubscriptionSpec",
                )
            )


def _validate_initial_risk(rules: list[EERuleSpec], issues: list[SpecValidationIssue]) -> None:
    def requires_initial_risk(rule: EERuleSpec) -> bool:
        semantic = resolve_ee_rule_semantic(rule.type, rule.params)
        if semantic == "trailing_stop.atr":
            try:
                return float(rule.params.get("activateAtRR")) > 0
            except (TypeError, ValueError):
                return False
        return semantic in {
            "protection.staged",
            "take_profit.fixed_points",
            "take_profit.atr_multiple",
            "take_profit.rr",
            "take_profit.percent",
            "partial_take_profit.rr_ladder",
            "break_even.after_rr",
            "profit_giveback.percent",
        }

    enabled_hard_stops = [
        rule
        for rule in rules
        if rule.enabled
        and (resolve_ee_rule_semantic(rule.type, rule.params) or "").startswith("hard_stop.")
    ]
    if len(enabled_hard_stops) > 1:
        issues.append(
            SpecValidationIssue(
                severity="error",
                path="exitEngineSpec.strategyEESpec.layers.risk",
                message="exactly one enabled hard-stop rule may define initialR",
            )
        )
    needs_risk = any(rule.enabled and requires_initial_risk(rule) for rule in rules)
    has_risk = any(
        rule.enabled
        and (
            resolve_ee_rule_semantic(rule.type, rule.params)
            in {"hard_stop.fixed_points", "hard_stop.atr_multiple", "hard_stop.percent"}
            or rule.params.get("initialRiskPoints") is not None
        )
        for rule in rules
    )
    if needs_risk and not has_risk:
        issues.append(
            SpecValidationIssue(
                severity="error",
                path="exitEngineSpec.strategyEESpec.layers",
                message="profit-layer RR rules require a hard stop or explicit initialRiskPoints",
            )
        )


def _validate_main_protection_exclusive(
    rules: list[EERuleSpec], issues: list[SpecValidationIssue]
) -> None:
    main_protectors = [
        resolve_ee_rule_semantic(rule.type, rule.params)
        for rule in rules
        if rule.enabled
        and resolve_ee_rule_semantic(rule.type, rule.params)
        in {"protection.staged", "trailing_stop.atr", "profit_giveback.percent"}
    ]
    if len(main_protectors) > 1:
        issues.append(
            SpecValidationIssue(
                severity="error",
                path="exitEngineSpec.strategyEESpec.layers.profit",
                message=(
                    "only one main protection rule may be enabled; use staged protection "
                    "for sequential takeover"
                ),
            )
        )
def _validate_profit_monotonic(
    ee: ExitEngineSpec, rules: list[EERuleSpec], issues: list[SpecValidationIssue]
) -> None:
    if ee.strategy_ee_spec is None:
        return
    arbitration = ee.strategy_ee_spec.arbitration
    if arbitration.get("profitLayerMayOnlyTightenRisk") is not True:
        issues.append(
            SpecValidationIssue(
                severity="error",
                path="exitEngineSpec.strategyEESpec.arbitration.profitLayerMayOnlyTightenRisk",
                message="profit layer must explicitly be constrained to only tighten risk",
            )
        )
    for rule in rules:
        if (
            resolve_ee_rule_semantic(rule.type, rule.params) == "trailing_stop.atr"
            and rule.params.get("monotonic") is False
        ):
            issues.append(
                SpecValidationIssue(
                    severity="error",
                    path=f"exitEngineSpec.strategyEESpec.layers.profit.{rule.rule_id}.params.monotonic",
                    message="trailing stop must be monotonic",
                )
            )


def _validate_trailing_atr_dependencies(
    rules: list[EERuleSpec], issues: list[SpecValidationIssue]
) -> None:
    trailing_rule = next(
        (
            rule
            for rule in rules
            if rule.enabled
            and resolve_ee_rule_semantic(rule.type, rule.params) == "trailing_stop.atr"
        ),
        None,
    )
    if trailing_rule is None:
        return
    try:
        activate_at_rr = float(trailing_rule.params.get("activateAtRR"))
    except (TypeError, ValueError):
        activate_at_rr = -1.0
    if activate_at_rr == 0:
        return
    take_profit_rule = next(
        (
            rule
            for rule in rules
            if rule.enabled and resolve_ee_rule_semantic(rule.type, rule.params) == "take_profit.rr"
        ),
        None,
    )
    hard_stop_rule = next(
        (
            rule
            for rule in rules
            if rule.enabled
            and (resolve_ee_rule_semantic(rule.type, rule.params) or "").startswith("hard_stop.")
        ),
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
                message="trailing ATR requires an enabled hard stop to define the pre-activation 1R distance",
            )
        )

