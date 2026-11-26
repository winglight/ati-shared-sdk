"""Workflow engine for Strategy Studio DAG execution."""

from __future__ import annotations

import ast
import builtins
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
import hashlib
import json
import math
import os
import traceback
from time import perf_counter
from types import CodeType
from typing import Any, Awaitable, Callable
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ati_shared_sdk.common.execution_feedback import (
    EXECUTION_FEEDBACK_INPUT_KEY, EXECUTION_FEEDBACK_VERSION,
    ExecutionFeedbackSnapshot, execution_feedback_dependent_node_ids,
    execution_feedback_workflow_hash, project_execution_feedback_merge_frames,
    validate_execution_feedback_ref,
)
from ati_shared_sdk.common.market_data.api import MarketDataBarPayload, MarketDataServiceClient
from ati_shared_sdk.common.market_hours import is_market_open, is_us_equity_holiday
from ati_shared_sdk.common.history_requirements import HistoryCoveragePlanner, HistoryRequirement
from ati_shared_sdk.common.ee_engine import EEContext, EEMarketSnapshot, EEPosition, EERiskState, EEStateMetrics, evaluate_ee
from ati_shared_sdk.common.node_semantics_registry import (
    DISABLED_STATUS,
    DISABLED_WORKFLOW_NODE_TYPES,
    NOT_RECOMMENDED_STATUS,
    NOT_RECOMMENDED_WORKFLOW_NODE_TYPES,
    UNIMPLEMENTED_STATUS,
    UNIMPLEMENTED_WORKFLOW_NODE_TYPES,
)
from ati_shared_sdk.market_data.storage import DataUnavailableError, HistoricalDataProvider
from ati_shared_sdk.common.basket_oms import (
    create_basket_portfolio_state,
    project_basket_position_group,
    replay_basket_oms_lifecycle,
)
from ati_shared_sdk.common.risk_runtime import evaluate_runtime_risk_rule
from ati_shared_sdk.common.schemas.strategy_spec import ExitEngineSpec, build_subscription_item_id
from ati_shared_sdk.common.workflow_timeframes import normalize_workflow_timeframe_token, workflow_timeframe_seconds, require_fixed_bar_timeframe_seconds
from ati_shared_sdk.common.strategy_semantics.window_dsl import WINDOW_DSL_VERSION
from ati_shared_sdk.risk.pre_entry import evaluate_pre_entry_trend_risk
from ati_shared_sdk.common.risk_semantics import market_regime_filter_enabled
from ati_shared_sdk.common.strategy_semantics import (
    DSL_VERSION,
    DSL_V3_VERSION,
    SUPPORTED_DSL_VERSIONS,
    SignalRuleEngineDslError,
    compile_market_regime_config,
    compile_signal_rule_engine_config,
    compile_state_machine_config,
    scan_state_machine,
    causal_asof_join,
    causal_multi_asset_align,
    compute_rolling_statistics,
    compute_synthetic_spread,
    emit_trendtracker_state_machine_signals,
    evaluate_signal_rule_engine_vectorized,
    evaluate_signal_rule_engine_feature_sets_vectorized,
    evaluate_market_regime_series,
    evaluate_volatility_range_gate,
    PriceDistributionError,
    compile_volume_profile_config,
    evaluate_volume_profile,
)
from ati_shared_sdk.common.strategy_semantics.feature_frame import REQUIRED_FEATURE_FRAME_FIELDS

from .builtin_nodes import (
    AnalysisMarketRegimeNode,
    AnalysisNewsSentimentNode,
    ContentNewsFetchNode,
    ControlConditionalRouterNode,
    ControlPositionOwnershipGateNode,
    DecisionAgentSignalNode,
    DecisionCodedSignalNode,
    DecisionMlSignalScoreNode,
    DecisionMlTargetPositionNode,
    DecisionRouteMergeNode,
    DecisionSignalRuleEngineNode,
    DecisionEESignalEngineNode,
    DecisionPositionGroupStateMachineNode,
    ExitEERuleNode,
    ExecutionTradeSignalBatchNode,
    FeatureIndicatorPackNode,
    FeatureRowMergeNode,
    FeatureComputationTransformNode,
    FeatureMarketRegimeClassifierNode,
    FeatureStateMachineNode,
    FeatureAsofJoinNode,
    FeatureMultiAssetAlignNode,
    FeatureRollingStatisticsNode,
    FeatureSyntheticSpreadNode,
    FeatureVolumeProfileNode,
    RiskSignalGuardrailsNode,
    RiskRuntimeRuleNode,
    RiskTrendGuardrailsNode,
    RiskVolatilityRangeGateNode,
    SelectorSymbolRankerNode,
    SourceAccountPositionsNode,
    SourcePositionContextNode,
    SourceExecutionFeedbackNode,
    SourceMarketBarsNode,
    SourceMarketQuoteNode,
    SourceOptionChainNode,
    SourceRealtimeSubscriptionNode,
)
from .computation_runtime_cache import compile_runtime_computation_plan, compile_runtime_state_machine_program
from .computation_contracts import ComputationConfigError
from .computation_executor import ComputationExecutor
from .signal_feature_contract import (
    available_signal_rule_features,
    available_state_machine_features,
    declared_feature_output_fields,
)
from .node_framework import FunctionNode, NodeContext as RuntimeNodeContext
from .schemas import (
    StrategyStudioNodeDefinition,
    StrategyStudioWorkflowDefinition,
    StrategyStudioWorkflowNode,
    StrategyStudioWorkflowNodeRun,
    StrategyStudioWorkflowRunState,
    StrategyStudioWorkflowValidationIssue,
    strategy_studio_node_compatible_from_paths,
    strategy_studio_node_input_contracts,
    strategy_studio_node_output_contract,
    strategy_studio_node_primary_from_path,
)
from .semantic_capabilities import semantic_capabilities_for
from .row_merge import RowMergeError, compile_row_merge_config, merge_row_aligned_features

_US_EASTERN = ZoneInfo("America/New_York")
_OPTION_LATE_CLOSE_UNDERLYINGS = frozenset({"SPY", "QQQ", "IWM"})
_CODED_SIGNAL_ALLOWED_IMPORTS = frozenset({"datetime", "math", "statistics", "zoneinfo"})
_CODED_SIGNAL_ENTRY_ARG_COUNT = 3
_OWNERSHIP_SAFETY_BYPASS_SOURCES = frozenset({"account_risk", "emergency_exit"})


def _coded_signal_import(
    name: str,
    globals: Mapping[str, Any] | None = None,
    locals: Mapping[str, Any] | None = None,
    fromlist: Sequence[str] | None = (),
    level: int = 0,
) -> Any:
    if level != 0:
        raise ImportError("relative imports are not allowed in coded signal nodes")
    root_name = name.split(".", 1)[0]
    if root_name not in _CODED_SIGNAL_ALLOWED_IMPORTS:
        raise ImportError(f"module `{name}` is not allowed in coded signal nodes")
    safe_globals = dict(globals or {})
    safe_locals = dict(locals or {})
    safe_fromlist = tuple(fromlist or ())
    return builtins.__import__(name, safe_globals, safe_locals, safe_fromlist, level)


def _validate_coded_signal_source(
    source_code: str,
    *,
    entry_function: str,
) -> list[str]:
    try:
        module = ast.parse(source_code)
    except SyntaxError as exc:
        return [f"sourceCode is not valid Python: {exc.msg}."]

    issues: list[str] = []
    entry_node: ast.FunctionDef | None = None
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_name = alias.name.split(".", 1)[0]
                if root_name not in _CODED_SIGNAL_ALLOWED_IMPORTS:
                    issues.append(f"module `{alias.name}` is not allowed in coded signal nodes")
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                issues.append("relative imports are not allowed in coded signal nodes")
                continue
            module_name = node.module or ""
            root_name = module_name.split(".", 1)[0]
            if root_name not in _CODED_SIGNAL_ALLOWED_IMPORTS:
                issues.append(f"module `{module_name}` is not allowed in coded signal nodes")
        elif isinstance(node, ast.FunctionDef) and node.name == entry_function:
            entry_node = node
        elif isinstance(node, ast.AsyncFunctionDef) and node.name == entry_function:
            issues.append(f"entryFunction `{entry_function}` must be a synchronous function.")

    if entry_node is None:
        issues.append(f"sourceCode must define entryFunction `{entry_function}`.")
        return issues
    positional_args = len(entry_node.args.posonlyargs) + len(entry_node.args.args)
    if positional_args != _CODED_SIGNAL_ENTRY_ARG_COUNT or entry_node.args.vararg is not None:
        issues.append(
            f"entryFunction `{entry_function}` must accept exactly "
            "`inputs, config, helpers` arguments."
        )
    return issues


def _format_coded_signal_exception(source_code: str, exc: Exception) -> str:
    trace = traceback.TracebackException.from_exception(exc)
    code_lines = source_code.splitlines()
    relevant_frames: list[str] = []
    for frame in trace.stack:
        if frame.filename != "<string>":
            continue
        source_line = ""
        if frame.lineno and 1 <= frame.lineno <= len(code_lines):
            source_line = code_lines[frame.lineno - 1].strip()
        relevant_frames.append(
            f"line {frame.lineno}, in {frame.name}: {source_line}" if source_line else f"line {frame.lineno}, in {frame.name}"
        )
    trace_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).strip()
    parts = [str(exc)]
    if relevant_frames:
        parts.append("coded signal frames: " + " | ".join(relevant_frames))
    if trace_text:
        parts.append("traceback:\n" + trace_text)
    return "\n".join(parts)


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00") if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _is_us_equity_option_session(timestamp: Any, symbol: Any = None) -> bool:
    parsed = _parse_timestamp(timestamp)
    if parsed is None:
        return False
    eastern = parsed.astimezone(_US_EASTERN)
    if eastern.weekday() >= 5:
        return False
    start = time(9, 30)
    symbol_token = str(symbol or "").strip().upper()
    end = time(16, 15) if symbol_token in _OPTION_LATE_CLOSE_UNDERLYINGS else time(16, 0)
    current = eastern.time()
    return start <= current <= end


def _coerce_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace("%", "")
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _coerce_int(value: Any, *, default: int) -> int:
    parsed = _coerce_float(value)
    if parsed is None:
        return default
    return int(parsed)


def _is_active_account_position(position: Mapping[str, Any]) -> bool:
    for key in (
        "position",
        "netPosition",
        "net_position",
        "quantity",
        "netQuantity",
        "net_quantity",
        "size",
    ):
        if key not in position:
            continue
        value = _coerce_float(position.get(key))
        if value is None:
            continue
        return abs(value) > 1e-9
    return True


def _coerce_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if not lowered:
            return default
        return lowered in {"1", "true", "yes", "on"}
    if value is None:
        return default
    return bool(value)


def _normalize_symbol(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip().upper()
    return text or None


def _extract_contract_identity(source: Any) -> dict[str, Any]:
    if not isinstance(source, Mapping):
        return {}
    candidates: list[Mapping[str, Any]] = [source]
    for key in ("contractIdentity", "contract_identity", "contract"):
        nested = source.get(key)
        if isinstance(nested, Mapping):
            candidates.append(nested)

    def first_text(*keys: str) -> str | None:
        for candidate in candidates:
            for key in keys:
                value = candidate.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return None

    def first_int(*keys: str) -> int | None:
        for candidate in candidates:
            for key in keys:
                value = candidate.get(key)
                if value is None or isinstance(value, bool):
                    continue
                try:
                    return int(value)
                except (TypeError, ValueError):
                    continue
        return None

    identity: dict[str, Any] = {}
    sec_type = first_text("secType", "sec_type")
    if sec_type:
        identity["secType"] = sec_type.upper()
        identity["sec_type"] = sec_type.upper()
    exchange = first_text("exchange")
    if exchange:
        identity["exchange"] = exchange
    currency = first_text("currency")
    if currency:
        identity["currency"] = currency
    local_symbol = first_text("localSymbol", "local_symbol", "ibLocalSymbol", "ib_local_symbol")
    if local_symbol:
        identity["localSymbol"] = local_symbol
        identity["local_symbol"] = local_symbol
    contract_id = first_int("contractId", "contract_id", "conId", "con_id", "ibContractId", "ib_contract_id")
    if contract_id is not None:
        identity["contractId"] = contract_id
        identity["contract_id"] = contract_id
    last_trade_date = first_text(
        "lastTradeDate",
        "last_trade_date",
        "lastTradeDateOrContractMonth",
        "expiry",
        "expiration",
    )
    if last_trade_date:
        identity["lastTradeDate"] = last_trade_date
        identity["last_trade_date"] = last_trade_date
    strike = first_text("strike")
    if strike:
        identity["strike"] = strike
    right = first_text("right")
    if right:
        identity["right"] = right.upper()
    underlying_symbol = first_text("underlyingSymbol", "underlying_symbol")
    if underlying_symbol:
        identity["underlyingSymbol"] = underlying_symbol
        identity["underlying_symbol"] = underlying_symbol
    return identity


def _bars_to_dicts(items: Sequence[MarketDataBarPayload]) -> list[dict[str, Any]]:
    return [item.model_dump(mode="json") for item in items]


def _bar_timestamp(bar: Mapping[str, Any]) -> datetime | None:
    return _parse_timestamp(bar.get("timestamp") or bar.get("time") or bar.get("end") or bar.get("start"))


def _merge_bars_by_timestamp(*groups: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    undated: list[dict[str, Any]] = []
    for group in groups:
        for item in group:
            if not isinstance(item, Mapping):
                continue
            record = dict(item)
            timestamp = _bar_timestamp(record)
            if timestamp is None:
                undated.append(record)
                continue
            merged[timestamp.astimezone(UTC).isoformat()] = record
    dated = sorted(merged.values(), key=lambda item: _bar_timestamp(item) or datetime.min.replace(tzinfo=UTC))
    return [*undated, *dated]


def _latest_closed_bar_end_at(
    bars: Sequence[Mapping[str, Any]],
    *,
    interval_seconds: int,
    now: datetime,
) -> datetime | None:
    interval = timedelta(seconds=max(int(interval_seconds), 1))
    latest_end: datetime | None = None
    for bar in bars:
        if not isinstance(bar, Mapping):
            continue
        if bar.get("is_closed") is False:
            continue
        timestamp = _parse_timestamp(bar.get("timestamp") or bar.get("time"))
        if timestamp is None:
            continue
        end_at = _parse_timestamp(bar.get("end")) or (timestamp + interval)
        if end_at > now:
            continue
        if latest_end is None or end_at > latest_end:
            latest_end = end_at
    return latest_end


def _bars_are_current_for_realtime(
    bars: Sequence[Mapping[str, Any]],
    *,
    symbol: str | None = None,
    timeframe: str | None = None,
    interval_seconds: int,
    now: datetime,
) -> bool:
    if interval_seconds >= 86400 and _is_cme_index_future_symbol(symbol):
        latest_daily_close = _latest_cme_daily_bar_close_at(bars, now=now)
        return (
            latest_daily_close is not None
            and latest_daily_close >= _latest_cme_daily_close_before(now)
        )
    latest_closed_end = _latest_closed_bar_end_at(
        bars,
        interval_seconds=interval_seconds,
        now=now,
    )
    if latest_closed_end is None:
        return False
    interval_seconds = max(interval_seconds, 1)
    if now - latest_closed_end < timedelta(seconds=interval_seconds):
        return True
    return not _market_open_time_reaches_interval(
        latest_closed_end,
        now,
        interval_seconds=interval_seconds,
        symbol=symbol,
    )


def _market_open_time_reaches_interval(
    start: datetime,
    end: datetime,
    *,
    interval_seconds: int,
    symbol: str | None,
) -> bool:
    """Return whether one bar interval elapsed while the market was open.

    Wall-clock gaps across nights, maintenance windows, weekends, and holidays
    do not make an intraday subscription stale. Sampling at no more than one
    minute is sufficient for the supported session calendars and the result is
    capped as soon as one expected bar interval has elapsed.
    """

    if end <= start:
        return False
    required_seconds = max(int(interval_seconds), 1)
    step = timedelta(seconds=min(required_seconds, 60))
    cursor = start
    open_seconds = 0.0
    while cursor < end:
        next_cursor = min(cursor + step, end)
        probe = cursor + (next_cursor - cursor) / 2
        if is_market_open(probe, symbol=symbol):
            open_seconds += (next_cursor - cursor).total_seconds()
            if open_seconds >= required_seconds:
                return True
        cursor = next_cursor
    return False


_CME_INDEX_FUTURE_ROOTS = {"ES", "MES", "NQ", "MNQ", "YM", "MYM", "RTY", "M2K"}


def _is_cme_index_future_symbol(symbol: str | None) -> bool:
    token = str(symbol or "").strip().upper()
    if token.startswith("FUT:"):
        token = token[4:]
    token = token.split()[0].split("-")[0].split("_")[0].split("/")[0]
    return bool(token and any(token == root or token.startswith(root) for root in _CME_INDEX_FUTURE_ROOTS))


def _latest_cme_daily_close_before(now: datetime) -> datetime:
    market_tz = ZoneInfo("America/New_York")
    current = now.astimezone(market_tz)
    candidate_day = current.date()
    candidate_close = datetime.combine(candidate_day, time(17, 0), tzinfo=market_tz)
    if current < candidate_close:
        candidate_day -= timedelta(days=1)
    # IB's CME index-futures daily history follows the US trading-date
    # calendar: no daily record is emitted for weekends or full US market
    # holidays even though an abbreviated futures session may trade on some
    # of those dates.  Do not demand a bar that the provider will never emit.
    while candidate_day.weekday() >= 5 or is_us_equity_holiday(candidate_day):
        candidate_day -= timedelta(days=1)
    return datetime.combine(candidate_day, time(17, 0), tzinfo=market_tz).astimezone(UTC)


def _latest_cme_daily_bar_close_at(
    bars: Sequence[Mapping[str, Any]],
    *,
    now: datetime,
) -> datetime | None:
    """Resolve IB daily-bar trading dates to the CME 17:00 ET session close."""

    market_tz = ZoneInfo("America/New_York")
    latest_close: datetime | None = None
    for bar in bars:
        if not isinstance(bar, Mapping) or bar.get("is_closed") is False:
            continue
        timestamp = _parse_timestamp(bar.get("timestamp") or bar.get("time"))
        if timestamp is None:
            continue
        explicit_end = _parse_timestamp(bar.get("end"))
        if explicit_end is not None:
            close_at = explicit_end
        else:
            trading_day = timestamp.astimezone(market_tz).date()
            close_at = datetime.combine(trading_day, time(17, 0), tzinfo=market_tz).astimezone(UTC)
        if close_at > now:
            continue
        if latest_close is None or close_at > latest_close:
            latest_close = close_at
    return latest_close


def _infer_interval_seconds_from_timestamps(timestamps: Sequence[Any]) -> int | None:
    parsed = [
        item.astimezone(UTC)
        for item in (_parse_timestamp(value) for value in timestamps)
        if item is not None
    ]
    if len(parsed) < 2:
        return None
    deltas = [
        int((current - previous).total_seconds())
        for previous, current in zip(parsed[:-1], parsed[1:], strict=False)
        if int((current - previous).total_seconds()) > 0
    ]
    if not deltas:
        return None
    deltas.sort()
    return deltas[len(deltas) // 2]


def _timestamp_to_iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        timestamp = value if value.tzinfo else value.replace(tzinfo=UTC)
        return timestamp.astimezone(UTC).isoformat()
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            timestamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return text
        timestamp = timestamp if timestamp.tzinfo else timestamp.replace(tzinfo=UTC)
        return timestamp.astimezone(UTC).isoformat()
    return None


def _interval_seconds(timeframe: str) -> int:
    return require_fixed_bar_timeframe_seconds(timeframe)


def _history_window_seconds_for_bars(lookback_bars: int, interval_seconds: int) -> int:
    base_seconds = max(lookback_bars, 1) * max(interval_seconds, 1)
    if interval_seconds < 3600:
        multiplier = 4
        minimum_seconds = 4 * 86400
    elif interval_seconds < 86400:
        multiplier = 3
        minimum_seconds = 14 * 86400
    else:
        multiplier = 2
        minimum_seconds = 120 * 86400
    return max(base_seconds * multiplier, minimum_seconds)


def _duration_seconds(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = int(float(value))
        return seconds if seconds > 0 else None
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    digits = "".join(char for char in normalized if char.isdigit())
    unit = normalized[len(digits) :]
    magnitude = int(digits or "1")
    mapping = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
        "w": 604800,
        "mo": 2592000,
        "y": 31536000,
    }
    seconds = magnitude * mapping.get(unit, 0)
    return seconds if seconds > 0 else None


def _json_path_get(payload: Any, path: str) -> Any:
    normalized = (path or "$").strip()
    if normalized in {"", "$"}:
        return payload
    if not normalized.startswith("$."):
        if normalized.startswith("."):
            normalized = f"${normalized}"
        elif normalized.startswith("$"):
            raise ValueError(f"Unsupported JSON path: {path}")
        else:
            normalized = f"$.{normalized.lstrip('.')}"
    current = payload
    for token in normalized[2:].split("."):
        if isinstance(current, Mapping):
            current = current.get(token)
        else:
            return None
    return current


def _compare_condition_value(actual: Any, operator: str, expected: Any) -> bool:
    normalized = str(operator or "equals").strip().lower()
    if normalized == "exists":
        return actual is not None
    if normalized == "equals":
        return actual == expected
    if normalized == "not_equals":
        return actual != expected
    if normalized == "in":
        return isinstance(expected, Sequence) and not isinstance(expected, (str, bytes)) and actual in expected
    if normalized in {"gt", "gte", "lt", "lte"}:
        if actual is None or expected is None:
            return False
        try:
            left = float(actual)
            right = float(expected)
        except (TypeError, ValueError):
            return False
        if normalized == "gt":
            return left > right
        if normalized == "gte":
            return left >= right
        if normalized == "lt":
            return left < right
        return left <= right
    raise ValueError(f"Unsupported condition operator `{operator}`.")


def _condition_matches(payload: Any, condition: Any) -> bool:
    if not isinstance(condition, Mapping):
        raise ValueError("Condition must be an object.")
    if "all" in condition:
        items = condition.get("all")
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes)) or not items:
            raise ValueError("Condition `all` must be a non-empty array.")
        return all(_condition_matches(payload, item) for item in items)
    if "any" in condition:
        items = condition.get("any")
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes)) or not items:
            raise ValueError("Condition `any` must be a non-empty array.")
        return any(_condition_matches(payload, item) for item in items)
    if "not" in condition:
        return not _condition_matches(payload, condition.get("not"))
    path = str(condition.get("path") or "$").strip()
    operator = str(condition.get("operator") or "equals").strip().lower()
    expected = (
        _json_path_get(payload, str(condition.get("valuePath") or "$").strip())
        if condition.get("valuePath") is not None
        else condition.get("value")
    )
    return _compare_condition_value(_json_path_get(payload, path), operator, expected)


def _workflow_edge_condition_matches(payload: Any, condition: Any) -> bool:
    if condition is None:
        return True
    condition_payload = condition.model_dump(by_alias=True) if hasattr(condition, "model_dump") else condition
    return _condition_matches(payload, condition_payload)


def _unwrap_node_output_data(payload: Any) -> Mapping[str, Any] | None:
    if not isinstance(payload, Mapping):
        return None
    data = payload.get("data")
    if isinstance(data, Mapping):
        return data
    return payload


def _extract_signal_rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return []
    candidates: list[Any] = [payload]
    data = payload.get("data")
    if isinstance(data, Mapping):
        candidates.append(data)
    for candidate in candidates:
        raw_signals = candidate.get("signals")
        if isinstance(raw_signals, Sequence) and not isinstance(raw_signals, (str, bytes)):
            signals = [dict(item) for item in raw_signals if isinstance(item, Mapping)]
            if signals:
                return signals
    for candidate in candidates:
        latest_signal = candidate.get("latestSignal")
        if isinstance(latest_signal, Mapping):
            return [dict(latest_signal)]
    return []


def _extract_runtime_signal_rows(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        return []
    candidates: list[Any] = [payload]
    data = payload.get("data")
    if isinstance(data, Mapping):
        candidates.append(data)
    saw_runtime_contract = False
    for candidate in candidates:
        if "runtimeSignals" in candidate or "latestSignal" in candidate:
            saw_runtime_contract = True
        raw_signals = candidate.get("runtimeSignals")
        if isinstance(raw_signals, Sequence) and not isinstance(raw_signals, (str, bytes)):
            signals = [dict(item) for item in raw_signals if isinstance(item, Mapping)]
            if signals:
                return signals
    for candidate in candidates:
        latest_signal = candidate.get("latestSignal")
        if isinstance(latest_signal, Mapping):
            return [dict(latest_signal)]
    if saw_runtime_contract:
        return []
    return _extract_signal_rows(payload)


def _preserve_vector_signal_contract(payload: Any) -> dict[str, Any]:
    """Keep vectorized decision rows intact while a scalar risk node transforms latest data.

    Risk nodes are evaluated once per vectorized backtest run.  Their scalar
    ``data`` payload describes the latest bar only, whereas ``signals`` carries
    the historical decision rows consumed by ``execution.trade_signal_batch``.
    Dropping that contract turns a valid replay into an all-HOLD result.
    """
    if not isinstance(payload, Mapping):
        return {}
    candidates: list[Mapping[str, Any]] = [payload]
    data = payload.get("data")
    if isinstance(data, Mapping):
        candidates.append(data)
    preserved: dict[str, Any] = {}
    for key in ("signals", "runtimeSignals", "latestSignal", "latestHistoricalSignal"):
        for candidate in candidates:
            if key not in candidate:
                continue
            value = candidate.get(key)
            if key in {"signals", "runtimeSignals"} and isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
                preserved[key] = [dict(item) for item in value if isinstance(item, Mapping)]
            elif key in {"latestSignal", "latestHistoricalSignal"} and isinstance(value, Mapping):
                preserved[key] = dict(value)
            break
    return preserved


def _sort_bars_chronologically(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    parsed: list[tuple[int, datetime | None, dict[str, Any]]] = []
    has_timestamp = False
    for index, row in enumerate(rows):
        timestamp = _parse_timestamp(row.get("timestamp") or row.get("time") or row.get("end") or row.get("start"))
        if timestamp is not None:
            has_timestamp = True
        parsed.append((index, timestamp, row))
    if not has_timestamp:
        return rows
    return [
        row
        for index, timestamp, row in sorted(
            parsed,
            key=lambda item: (item[1] is None, item[1] or datetime.max.replace(tzinfo=UTC), item[0]),
        )
    ]






# Formula features are owned by the shared consumer-neutral engine. These
# aliases preserve the private names adopted by older Workflow consumers while
# ensuring both Workflow and Screener execute one implementation.
from .formula_feature_engine import (  # noqa: E402
    CompiledFormulaFeature as _CompiledDerivedFeature,
    FormulaFeatureCompilationError as _DerivedFeatureCompilationError,
    _compile_derived_features,
    _derived_expression_market_time,
    _evaluate_derived_feature_expression,  # noqa: F401
    analyze_derived_feature_formula,  # noqa: F401,F811
)




_TRUSTED_EXECUTION_FEEDBACK_CONTEXT = object()


@dataclass
class WorkflowExecutionContext:
    workflow: StrategyStudioWorkflowDefinition
    inputs: Mapping[str, Any]
    variables: Mapping[str, Any]
    market_data_client: MarketDataServiceClient | None = None
    workflow_resolver: Callable[[str], Awaitable[StrategyStudioWorkflowDefinition]] | None = None
    run_recorder: Callable[[StrategyStudioWorkflowRunState], Awaitable[None]] | None = None
    event_emitter: Callable[[dict[str, Any]], None] | None = None
    # Private to ONE synchronous native run; never accepted from variables or
    # retained across bars. All position snapshots are still validated per node.
    _position_hash_reuse: bool = field(default=False, init=False, repr=False)
    _position_workflow_hash: str | None = field(default=None, init=False, repr=False)

    def position_workflow_hash(self) -> str:
        if not self._position_hash_reuse:
            return execution_feedback_workflow_hash(self.workflow)
        if self._position_workflow_hash is None:
            self._position_workflow_hash = execution_feedback_workflow_hash(self.workflow)
        return self._position_workflow_hash


WorkflowExecutor = Callable[[StrategyStudioWorkflowNode, dict[str, Any], WorkflowExecutionContext], Awaitable[Any]]
AgentDecisionExecutor = Callable[..., Awaitable[Mapping[str, Any]]]


class StrategyStudioWorkflowEngine:
    def __init__(
        self,
        *,
        market_data_client: MarketDataServiceClient | None = None,
        workflow_resolver: Callable[[str], Awaitable[StrategyStudioWorkflowDefinition]] | None = None,
        run_recorder: Callable[[StrategyStudioWorkflowRunState], Awaitable[None]] | None = None,
        event_emitter: Callable[[dict[str, Any]], None] | None = None,
        coded_signal_execution_mode: str | None = None,
        agent_decision_executor: AgentDecisionExecutor | None = None,
    ) -> None:
        self._market_data_client = market_data_client
        self._workflow_resolver = workflow_resolver
        self._run_recorder = run_recorder
        self._event_emitter = event_emitter
        self._coded_signal_execution_mode = (
            coded_signal_execution_mode
            or os.environ.get("STRATEGY_STUDIO_CODED_SIGNAL_EXECUTION_MODE")
            or "in_process"
        ).strip().lower()
        self._agent_decision_executor = agent_decision_executor
        self._node_cache: dict[str, dict[str, Any]] = {}
        self._compiled_state_machine_cache: dict[str, Any] = {}
        self._prepared_state_machine_cache: dict[str, Any] = {}
        self._compiled_signal_rule_cache: dict[str, Any] = {}
        self._definitions: dict[str, StrategyStudioNodeDefinition] = {
            "input.market_bars": StrategyStudioNodeDefinition(
                nodeType="input.market_bars",
                title="Market Bars",
                category="input",
                description="Read inline bars or fetch historical candles via market_data_service.",
                inputKeys=[],
                configSchema={
                    "type": "object",
                    "required": ["symbol", "timeframe"],
                    "properties": {
                        "symbol": {"type": "string"},
                        "timeframe": {"type": "string"},
                        "lookbackBars": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 500},
                    },
                },
                uiSchema={"fields": [
                    {"name": "symbol", "component": "text"},
                    {"name": "timeframe", "component": "select", "options": ["1m", "5m", "1h", "1d"]},
                    {"name": "lookbackBars", "component": "number"},
                ]},
                outputSchema={"type": "object", "required": ["type", "data"]},
                requiredDataCapabilities=["market_data.bars.v1"],
            ),
            "source.market_bars": StrategyStudioNodeDefinition(
                nodeType="source.market_bars",
                semanticCapabilities=semantic_capabilities_for("source.market_bars"),
                title="Market Bars",
                category="source",
                description="Read inline bars or fetch historical candles through the configured market-data provider.",
                inputKeys=[],
                configSchema={
                    "type": "object",
                    "required": ["symbol", "timeframe"],
                    "properties": {
                        "symbol": {"type": "string"},
                        "timeframe": {"type": "string"},
                        "lookbackBars": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 500},
                    },
                },
                uiSchema={"fields": [
                    {"name": "symbol", "component": "text"},
                    {"name": "timeframe", "component": "select", "options": ["1m", "5m", "1h", "1d"]},
                    {"name": "lookbackBars", "component": "number"},
                ]},
                outputSchema={"type": "object", "required": ["type", "data"]},
                requiredDataCapabilities=["market_data.bars.v1"],
            ),
            "source.market_quote": StrategyStudioNodeDefinition(
                nodeType="source.market_quote",
                title="Market Quote",
                category="source",
                description="Read market quotes and output market_snapshot.",
                inputKeys=[],
                configSchema={"required": ["symbol"]},
                uiSchema={"fields": [{"name": "symbol", "component": "text"}]},
                outputSchema={"type": "object", "required": ["type", "data"]},
                requiredDataCapabilities=["market_data.quote.v1"],
            ),
            "source.option_chain": StrategyStudioNodeDefinition(
                nodeType="source.option_chain",
                title="Option Chain",
                category="source",
                description="Read option chain snapshots and output market_snapshot.",
                inputKeys=[],
                configSchema={"required": ["symbol"]},
                uiSchema={"fields": [{"name": "symbol", "component": "text"}]},
                outputSchema={"type": "object", "required": ["type", "data"]},
                requiredAssetClasses=["EQUITY", "FUTURE", "OPTION"],
                requiredDataCapabilities=["market_data.option_chain.v1"],
            ),
            "source.crypto_mark": StrategyStudioNodeDefinition(
                nodeType="source.crypto_mark",
                title="Crypto Mark Price",
                category="source",
                description="Read a versioned perpetual mark-price object. U5 exposes this contract without enabling execution.",
                inputKeys=[],
                configSchema={"required": ["instrumentId"]},
                uiSchema={"fields": [{"name": "instrumentId", "component": "text"}]},
                outputSchema={"type": "object", "required": ["type", "data"]},
                requiredAssetClasses=["CRYPTO_PERPETUAL"],
                requiredDataCapabilities=["market_data.mark.v1"],
            ),
            "source.crypto_index": StrategyStudioNodeDefinition(
                nodeType="source.crypto_index",
                title="Crypto Index Price",
                category="source",
                description="Read a versioned perpetual index-price object. U5 exposes this contract without enabling execution.",
                inputKeys=[],
                configSchema={"required": ["instrumentId"]},
                uiSchema={"fields": [{"name": "instrumentId", "component": "text"}]},
                outputSchema={"type": "object", "required": ["type", "data"]},
                requiredAssetClasses=["CRYPTO_PERPETUAL"],
                requiredDataCapabilities=["market_data.index.v1"],
            ),
            "source.crypto_funding": StrategyStudioNodeDefinition(
                nodeType="source.crypto_funding",
                title="Crypto Funding",
                category="source",
                description="Read a versioned perpetual funding object. U5 exposes this contract without enabling execution.",
                inputKeys=[],
                configSchema={"required": ["instrumentId"]},
                uiSchema={"fields": [{"name": "instrumentId", "component": "text"}]},
                outputSchema={"type": "object", "required": ["type", "data"]},
                requiredAssetClasses=["CRYPTO_PERPETUAL"],
                requiredDataCapabilities=["market_data.funding.v1"],
            ),
            "source.option_greeks": StrategyStudioNodeDefinition(
                nodeType="source.option_greeks",
                title="Option Greeks",
                category="source",
                description="Read a versioned option Greeks object. U5 exposes this contract without enabling execution.",
                inputKeys=[],
                configSchema={"required": ["instrumentId"]},
                uiSchema={"fields": [{"name": "instrumentId", "component": "text"}]},
                outputSchema={"type": "object", "required": ["type", "data"]},
                requiredAssetClasses=["OPTION"],
                requiredDataCapabilities=["market_data.greeks.v1"],
            ),
            "source.realtime_subscription": StrategyStudioNodeDefinition(
                nodeType="source.realtime_subscription",
                title="Realtime Subscription",
                category="source",
                description="Output realtime snapshot results in research/paper mode.",
                inputKeys=[],
                configSchema={"required": ["symbol"]},
                uiSchema={"fields": [{"name": "symbol", "component": "text"}]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "content.news_fetch": StrategyStudioNodeDefinition(
                nodeType="content.news_fetch",
                title="News Fetch",
                category="content",
                description="Fetch news and output content_bundle.",
                inputKeys=[],
                configSchema={"required": []},
                uiSchema={"fields": [{"name": "symbol", "component": "text"}]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "analysis.news_sentiment": StrategyStudioNodeDefinition(
                nodeType="analysis.news_sentiment",
                title="News Sentiment",
                category="analysis",
                description="Analyze news bundles and output analysis_result.",
                inputKeys=["content"],
                configSchema={"required": []},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "analysis.market_regime": StrategyStudioNodeDefinition(
                nodeType="analysis.market_regime",
                title="Market Regime",
                category="analysis",
                description="Determine market regime from bars and news context.",
                inputKeys=["bars", "content"],
                configSchema={"required": []},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "selector.symbol_ranker": StrategyStudioNodeDefinition(
                nodeType="selector.symbol_ranker",
                title="Symbol Ranker",
                category="selector",
                description="Output selection_result from feature_set and analysis_result.",
                inputKeys=["features", "analysis"],
                configSchema={"required": []},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "feature.indicator_pack": FeatureIndicatorPackNode.DEFINITION,
            "feature.row_merge": FeatureRowMergeNode.DEFINITION,
            "feature.computation_transform": FeatureComputationTransformNode.DEFINITION,
            "feature.state_machine": FeatureStateMachineNode.DEFINITION,
            "feature.asof_join": FeatureAsofJoinNode.DEFINITION,
            "feature.multi_asset_align": FeatureMultiAssetAlignNode.DEFINITION,
            "feature.synthetic_spread": FeatureSyntheticSpreadNode.DEFINITION,
            "feature.rolling_statistics": FeatureRollingStatisticsNode.DEFINITION,
            "feature.volume_profile": FeatureVolumeProfileNode.DEFINITION,
            "decision.position_group_state_machine": DecisionPositionGroupStateMachineNode.DEFINITION,
            "feature.market_regime_classifier": FeatureMarketRegimeClassifierNode.DEFINITION,
            "decision.signal_rule_engine": DecisionSignalRuleEngineNode.DEFINITION,
            "decision.ml_signal_score": DecisionMlSignalScoreNode.DEFINITION,
            "decision.ml_target_position": DecisionMlTargetPositionNode.DEFINITION,
            "decision.agent_signal": DecisionAgentSignalNode.DEFINITION,
            "decision.coded_signal": StrategyStudioNodeDefinition(
                nodeType="decision.coded_signal",
                title="Coded Signal",
                category="decision",
                description="Implement custom trading signal logic with editable Python code.",
                inputKeys=[],
                optionalInputKeys=["bars", "features", "analysis", "market", "context"],
                configSchema={"required": ["sourceCode"]},
                uiSchema={"fields": [
                    {"name": "entryFunction", "component": "text"},
                    {"name": "promptTemplateId", "component": "text"},
                    {"name": "sourceCode", "component": "textarea"},
                ]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "control.conditional_router": ControlConditionalRouterNode.DEFINITION,
            "decision.route_merge": DecisionRouteMergeNode.DEFINITION,
            "control.position_ownership_gate": ControlPositionOwnershipGateNode.DEFINITION,
            "decision.ee_signal_engine": StrategyStudioNodeDefinition(
                nodeType="decision.ee_signal_engine",
                title="EE Signal Engine",
                category="decision",
                description="Output enhanced decision_result from feature_set and analysis_result.",
                inputKeys=["features", "analysis"],
                configSchema={"required": []},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "exit.ee_rule": StrategyStudioNodeDefinition(
                nodeType="exit.ee_rule",
                title="Exit Engine Rule",
                category="exit",
                description="Represent one Exit Engine rule with node config and evaluate exit actions through shared ee_engine semantics.",
                inputKeys=["position", "market"],
                optionalInputKeys=["risk", "state", "signal"],
                configSchema={"required": ["ruleId", "layer", "type"]},
                uiSchema={"fields": [
                    {"name": "ruleId", "component": "text"},
                    {"name": "layer", "component": "text"},
                    {"name": "type", "component": "text"},
                    {"name": "enabled", "component": "boolean"},
                    {"name": "params", "component": "json"},
                    {"name": "runtime", "component": "json"},
                ]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "risk.signal_guardrails": StrategyStudioNodeDefinition(
                nodeType="risk.signal_guardrails",
                title="Signal Guardrails",
                category="risk",
                description="Filter decision_result using account and market snapshots.",
                inputKeys=["decision", "market", "account"],
                optionalInputKeys=["market", "account"],
                configSchema={"required": []},
                uiSchema={"fields": []},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "risk.trend_guardrails": StrategyStudioNodeDefinition(
                nodeType="risk.trend_guardrails",
                semanticCapabilities=semantic_capabilities_for("risk.trend_guardrails"),
                title="Trend Guardrails",
                category="risk",
                description="Evaluate decision_result as allow/degrade/block before entry using multi-timeframe trend, regime, location, and execution quality.",
                inputKeys=["decision", "features"],
                optionalInputKeys=["trendFeatures", "trendFeaturesList", "market", "execution", "context", "account"],
                configSchema=RiskTrendGuardrailsNode.DEFINITION.config_schema,
                uiSchema={"fields": [
                    {"name": "requireMtfAlignment", "component": "boolean"},
                    {"name": "minAdx", "component": "number"},
                    {"name": "maxDistanceToVwapAtr", "component": "number"},
                    {"name": "maxSpreadTicks", "component": "number"},
                    {"name": "maxEstimatedSlippageTicks", "component": "number"},
                    {"name": "allowThreshold", "component": "number"},
                    {"name": "degradeThreshold", "component": "number"},
                    {"name": "degradePositionMultiplier", "component": "number"},
                    {"name": "degradeRequireLimitOrder", "component": "boolean"},
                    {"name": "degradeTtlSeconds", "component": "number"},
                ]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "risk.runtime_rule": StrategyStudioNodeDefinition(
                nodeType="risk.runtime_rule",
                title="Runtime Risk Rule",
                category="risk",
                description="Represent one risk.v2 rule with node config and execute allow/degrade/block through shared runtime risk semantics.",
                inputKeys=["decision"],
                optionalInputKeys=["market", "account", "context"],
                configSchema={"required": ["scope", "type"]},
                uiSchema={"fields": [
                    {"name": "scope", "component": "text"},
                    {"name": "type", "component": "text"},
                    {"name": "ruleId", "component": "text"},
                    {"name": "params", "component": "json"},
                ]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "risk.volatility_range_gate": StrategyStudioNodeDefinition(
                nodeType="risk.volatility_range_gate",
                semanticCapabilities=semantic_capabilities_for("risk.volatility_range_gate"),
                title="Volatility Range Gate",
                category="risk",
                description="Filter low-volatility compression periods before entry using ATR, recent range, candle body, and directional efficiency.",
                inputKeys=["decision", "bars"],
                configSchema={"required": []},
                uiSchema={"fields": [
                    {"name": "atrLen", "component": "number"},
                    {"name": "minAtrPoints", "component": "number"},
                    {"name": "rangeLookback", "component": "number"},
                    {"name": "minRangePoints", "component": "number"},
                    {"name": "minRangeAtr", "component": "number"},
                    {"name": "minBodyAtrRatio", "component": "number"},
                    {"name": "minDirectionalEfficiency", "component": "number"},
                ]},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "execution.trade_signal_batch": StrategyStudioNodeDefinition(
                nodeType="execution.trade_signal_batch",
                semanticCapabilities=semantic_capabilities_for("execution.trade_signal_batch"),
                title="Trade Signal Batch",
                category="output",
                description="Normalize decision_result into the final trade_signal_batch output of a publishable workflow.",
                inputKeys=["decision"],
                configSchema={"required": []},
                outputSchema={
                    "type": "object",
                    "required": ["type", "data"],
                    "properties": {
                        "latestSignal": {"type": ["object", "null"]},
                        "runtimeSignals": {"type": "array"},
                    },
                },
            ),
            "source.account_positions": StrategyStudioNodeDefinition(
                nodeType="source.account_positions",
                title="Account Positions",
                category="source",
                description="Read account/position snapshots and output market_snapshot.",
                inputKeys=[],
                configSchema={"required": []},
                outputSchema={"type": "object", "required": ["type", "data"]},
            ),
            "source.position_context": SourcePositionContextNode.DEFINITION,
            "source.execution_feedback": SourceExecutionFeedbackNode.DEFINITION,
            "strategy.trend_tracker": StrategyStudioNodeDefinition(
                nodeType="strategy.trend_tracker",
                title="TrendTracker Strategy",
                category="strategy",
                description="Run TrendTracker Pine Script strategy logic. `signals` keeps historical triggers, while `runtimeSignals`/`latestSignal` only represent currently actionable signals.",
                inputKeys=["bars"],
                configSchema={"required": ["hmaLen", "rsiLen", "autoLen"]},
                uiSchema={"fields": [
                    {"name": "hmaLen", "component": "number"},
                    {"name": "rsiLen", "component": "number"},
                    {"name": "autoLen", "component": "number"},
                    {"name": "useAdxFilter", "component": "boolean"},
                ]},
                outputSchema={"type": "object", "required": ["signals", "runtimeSignals", "latestSignal", "summary"]},
            ),
            "signal.trade_plan": StrategyStudioNodeDefinition(
                nodeType="signal.trade_plan",
                title="Trade Plan",
                category="planning",
                description="Convert strategy run results into a trade plan for UI or manual review; this is not the final output of a publishable workflow.",
                inputKeys=["strategy"],
                configSchema={"required": []},
                outputSchema={"type": "object", "required": ["status", "latestSignal", "summary"]},
            ),
            "workflow.subflow": StrategyStudioNodeDefinition(
                nodeType="workflow.subflow",
                title="Workflow Subflow",
                category="workflow",
                description="Run an existing sub-workflow and map its output back into the current DAG.",
                inputKeys=[],
                configSchema={"required": ["workflowId"]},
                outputSchema={"type": "object", "required": ["subflowRunId", "result"]},
            ),
        }
        self._executors: dict[str, WorkflowExecutor] = {
            "input.market_bars": self._execute_input_market_bars,
            "source.market_bars": self._execute_source_market_bars,
            "source.market_quote": self._execute_market_quote,
            "source.option_chain": self._execute_option_chain,
            "source.crypto_mark": self._execute_u5_structural_unavailable,
            "source.crypto_index": self._execute_u5_structural_unavailable,
            "source.crypto_funding": self._execute_u5_structural_unavailable,
            "source.option_greeks": self._execute_u5_structural_unavailable,
            "source.realtime_subscription": self._execute_realtime_subscription,
            "content.news_fetch": self._execute_news_fetch,
            "analysis.news_sentiment": self._execute_news_sentiment,
            "analysis.market_regime": self._execute_market_regime,
            "selector.symbol_ranker": self._execute_symbol_ranker,
            "feature.indicator_pack": self._execute_indicator_pack,
            "feature.row_merge": self._execute_feature_row_merge,
            "feature.computation_transform": self._execute_feature_computation_transform,
            "feature.state_machine": self._execute_feature_state_machine,
            "feature.asof_join": self._execute_feature_asof_join,
            "feature.multi_asset_align": self._execute_feature_multi_asset_align,
            "feature.synthetic_spread": self._execute_feature_synthetic_spread,
            "feature.rolling_statistics": self._execute_feature_rolling_statistics,
            "feature.volume_profile": self._execute_feature_volume_profile,
            "decision.position_group_state_machine": self._execute_position_group_state_machine,
            "feature.market_regime_classifier": self._execute_market_regime_classifier,
            "decision.signal_rule_engine": self._execute_signal_rule_engine,
            "decision.ml_signal_score": self._execute_ml_signal_score,
            "decision.ml_target_position": self._execute_ml_target_position,
            "decision.agent_signal": self._execute_agent_signal,
            "decision.coded_signal": self._execute_coded_signal,
            "control.conditional_router": self._execute_conditional_router,
            "decision.route_merge": self._execute_route_merge,
            "control.position_ownership_gate": self._execute_position_ownership_gate,
            "decision.ee_signal_engine": self._execute_ee_signal_engine,
            "exit.ee_rule": self._execute_exit_ee_rule,
            "risk.signal_guardrails": self._execute_signal_guardrails,
            "risk.trend_guardrails": self._execute_trend_guardrails,
            "risk.runtime_rule": self._execute_runtime_risk_rule,
            "risk.volatility_range_gate": self._execute_volatility_range_gate,
            "execution.trade_signal_batch": self._execute_trade_signal_batch,
            "source.account_positions": self._execute_account_positions,
            "source.position_context": self._execute_position_context,
            "source.execution_feedback": self._execute_execution_feedback,
            "strategy.trend_tracker": self._execute_trend_tracker,
            "signal.trade_plan": self._execute_trade_plan,
            "workflow.subflow": self._execute_subflow,
        }
        self._framework_nodes: dict[str, FunctionNode] = {}
        self._register_framework_nodes()
        self._local_bar_provider: HistoricalDataProvider | None = None

    def list_node_definitions(self) -> list[StrategyStudioNodeDefinition]:
        return [self._decorate_node_definition(self._definitions[item]) for item in sorted(self._definitions.keys())]

    def get_node_definition(self, node_type: str) -> StrategyStudioNodeDefinition:
        return self._decorate_node_definition(self._definitions[node_type])

    def _decorate_node_definition(self, definition: StrategyStudioNodeDefinition) -> StrategyStudioNodeDefinition:
        status = definition.status
        if definition.node_type in DISABLED_WORKFLOW_NODE_TYPES:
            status = DISABLED_STATUS
        elif definition.node_type in NOT_RECOMMENDED_WORKFLOW_NODE_TYPES:
            status = NOT_RECOMMENDED_STATUS
        elif definition.node_type in UNIMPLEMENTED_WORKFLOW_NODE_TYPES:
            status = UNIMPLEMENTED_STATUS
        return definition.model_copy(
            update={
                "status": status,
                "input_contracts": strategy_studio_node_input_contracts(
                    definition.node_type,
                    definition.input_keys,
                    definition.optional_input_keys,
                ),
                "output_contract": strategy_studio_node_output_contract(definition.node_type),
            },
            deep=True,
        )

    def _register_framework_nodes(self) -> None:
        self._framework_nodes["source.market_bars"] = SourceMarketBarsNode(
            lambda node_ctx, inputs: self._run_framework_node("source.market_bars", node_ctx, inputs)
        )
        self._framework_nodes["source.market_quote"] = SourceMarketQuoteNode(
            lambda node_ctx, inputs: self._run_framework_node("source.market_quote", node_ctx, inputs)
        )
        self._framework_nodes["source.option_chain"] = SourceOptionChainNode(
            lambda node_ctx, inputs: self._run_framework_node("source.option_chain", node_ctx, inputs)
        )
        self._framework_nodes["source.realtime_subscription"] = SourceRealtimeSubscriptionNode(
            lambda node_ctx, inputs: self._run_framework_node("source.realtime_subscription", node_ctx, inputs)
        )
        self._framework_nodes["content.news_fetch"] = ContentNewsFetchNode(
            lambda node_ctx, inputs: self._run_framework_node("content.news_fetch", node_ctx, inputs)
        )
        self._framework_nodes["analysis.news_sentiment"] = AnalysisNewsSentimentNode(
            lambda node_ctx, inputs: self._run_framework_node("analysis.news_sentiment", node_ctx, inputs)
        )
        self._framework_nodes["analysis.market_regime"] = AnalysisMarketRegimeNode(
            lambda node_ctx, inputs: self._run_framework_node("analysis.market_regime", node_ctx, inputs)
        )
        self._framework_nodes["selector.symbol_ranker"] = SelectorSymbolRankerNode(
            lambda node_ctx, inputs: self._run_framework_node("selector.symbol_ranker", node_ctx, inputs)
        )
        self._framework_nodes["feature.indicator_pack"] = FeatureIndicatorPackNode(
            lambda node_ctx, inputs: self._run_framework_node("feature.indicator_pack", node_ctx, inputs)
        )
        self._framework_nodes["feature.row_merge"] = FeatureRowMergeNode(
            lambda node_ctx, inputs: self._run_framework_node("feature.row_merge", node_ctx, inputs)
        )
        self._framework_nodes["feature.computation_transform"] = FeatureComputationTransformNode(
            lambda node_ctx, inputs: self._run_framework_node("feature.computation_transform", node_ctx, inputs)
        )
        self._framework_nodes["feature.state_machine"] = FeatureStateMachineNode(
            lambda node_ctx, inputs: self._run_framework_node("feature.state_machine", node_ctx, inputs)
        )
        self._framework_nodes["feature.asof_join"] = FeatureAsofJoinNode(
            lambda node_ctx, inputs: self._run_framework_node("feature.asof_join", node_ctx, inputs)
        )
        self._framework_nodes["feature.multi_asset_align"] = FeatureMultiAssetAlignNode(
            lambda node_ctx, inputs: self._run_framework_node("feature.multi_asset_align", node_ctx, inputs)
        )
        self._framework_nodes["feature.synthetic_spread"] = FeatureSyntheticSpreadNode(
            lambda node_ctx, inputs: self._run_framework_node("feature.synthetic_spread", node_ctx, inputs)
        )
        self._framework_nodes["feature.rolling_statistics"] = FeatureRollingStatisticsNode(
            lambda node_ctx, inputs: self._run_framework_node("feature.rolling_statistics", node_ctx, inputs)
        )
        self._framework_nodes["feature.volume_profile"] = FeatureVolumeProfileNode(
            lambda node_ctx, inputs: self._run_framework_node("feature.volume_profile", node_ctx, inputs)
        )
        self._framework_nodes[
            "decision.position_group_state_machine"
        ] = DecisionPositionGroupStateMachineNode(
            lambda node_ctx, inputs: self._run_framework_node(
                "decision.position_group_state_machine", node_ctx, inputs
            )
        )
        self._framework_nodes["feature.market_regime_classifier"] = FeatureMarketRegimeClassifierNode(
            lambda node_ctx, inputs: self._run_framework_node("feature.market_regime_classifier", node_ctx, inputs)
        )
        self._framework_nodes["decision.signal_rule_engine"] = DecisionSignalRuleEngineNode(
            lambda node_ctx, inputs: self._run_framework_node("decision.signal_rule_engine", node_ctx, inputs)
        )
        self._framework_nodes["decision.ml_signal_score"] = DecisionMlSignalScoreNode(
            lambda node_ctx, inputs: self._run_framework_node(
                "decision.ml_signal_score", node_ctx, inputs
            )
        )
        self._framework_nodes["decision.ml_target_position"] = DecisionMlTargetPositionNode(
            lambda node_ctx, inputs: self._run_framework_node(
                "decision.ml_target_position", node_ctx, inputs
            )
        )
        self._framework_nodes["decision.agent_signal"] = DecisionAgentSignalNode(
            lambda node_ctx, inputs: self._run_framework_node(
                "decision.agent_signal", node_ctx, inputs
            )
        )
        self._framework_nodes["decision.coded_signal"] = DecisionCodedSignalNode(
            lambda node_ctx, inputs: self._run_framework_node("decision.coded_signal", node_ctx, inputs)
        )
        self._framework_nodes["control.conditional_router"] = ControlConditionalRouterNode(
            lambda node_ctx, inputs: self._run_framework_node("control.conditional_router", node_ctx, inputs)
        )
        self._framework_nodes["decision.route_merge"] = DecisionRouteMergeNode(
            lambda node_ctx, inputs: self._run_framework_node("decision.route_merge", node_ctx, inputs)
        )
        self._framework_nodes["control.position_ownership_gate"] = ControlPositionOwnershipGateNode(
            lambda node_ctx, inputs: self._run_framework_node("control.position_ownership_gate", node_ctx, inputs)
        )
        self._framework_nodes["decision.ee_signal_engine"] = DecisionEESignalEngineNode(
            lambda node_ctx, inputs: self._run_framework_node("decision.ee_signal_engine", node_ctx, inputs)
        )
        self._framework_nodes["exit.ee_rule"] = ExitEERuleNode(
            lambda node_ctx, inputs: self._run_framework_node("exit.ee_rule", node_ctx, inputs)
        )
        self._framework_nodes["risk.signal_guardrails"] = RiskSignalGuardrailsNode(
            lambda node_ctx, inputs: self._run_framework_node("risk.signal_guardrails", node_ctx, inputs)
        )
        self._framework_nodes["risk.trend_guardrails"] = RiskTrendGuardrailsNode(
            lambda node_ctx, inputs: self._run_framework_node("risk.trend_guardrails", node_ctx, inputs)
        )
        self._framework_nodes["risk.runtime_rule"] = RiskRuntimeRuleNode(
            lambda node_ctx, inputs: self._run_framework_node("risk.runtime_rule", node_ctx, inputs)
        )
        self._framework_nodes["risk.volatility_range_gate"] = RiskVolatilityRangeGateNode(
            lambda node_ctx, inputs: self._run_framework_node("risk.volatility_range_gate", node_ctx, inputs)
        )
        self._framework_nodes["execution.trade_signal_batch"] = ExecutionTradeSignalBatchNode(
            lambda node_ctx, inputs: self._run_framework_node("execution.trade_signal_batch", node_ctx, inputs)
        )
        self._framework_nodes["source.account_positions"] = SourceAccountPositionsNode(
            lambda node_ctx, inputs: self._run_framework_node("source.account_positions", node_ctx, inputs)
        )
        self._framework_nodes["source.position_context"] = SourcePositionContextNode(
            lambda node_ctx, inputs: self._run_framework_node("source.position_context", node_ctx, inputs)
        )
        self._framework_nodes["source.execution_feedback"] = SourceExecutionFeedbackNode(
            lambda node_ctx, inputs: self._run_framework_node("source.execution_feedback", node_ctx, inputs)
        )

    async def _run_framework_node(
        self,
        node_type: str,
        node_ctx: RuntimeNodeContext,
        inputs: dict[str, Any],
    ) -> dict[str, Any]:
        workflow_definition = node_ctx.variables.get("__workflow_definition__")
        if isinstance(workflow_definition, StrategyStudioWorkflowDefinition):
            workflow = workflow_definition
        elif workflow_definition is not None:
            payload = (
                workflow_definition.model_dump(by_alias=True)
                if hasattr(workflow_definition, "model_dump")
                else workflow_definition
            )
            workflow = StrategyStudioWorkflowDefinition.model_validate(payload)
        else:
            workflow = StrategyStudioWorkflowDefinition(
                workflowId=node_ctx.workflow_id,
                name=node_ctx.workflow_id,
                executionProfile={"mode": node_ctx.mode},
            )
        workflow_ctx = WorkflowExecutionContext(
            workflow=workflow,
            inputs=node_ctx.runtime_inputs,
            variables=node_ctx.variables,
            market_data_client=self._market_data_client,
            workflow_resolver=self._workflow_resolver,
            run_recorder=self._run_recorder,
            event_emitter=self._event_emitter,
        )
        legacy_node = StrategyStudioWorkflowNode(
            nodeId=node_ctx.node_id,
            type=node_type,
            title=node_type,
            config=node_ctx.config,
        )
        return await self._executors[node_type](legacy_node, inputs, workflow_ctx)

    def _build_node_context(
        self,
        *,
        run_id: str,
        node: StrategyStudioWorkflowNode,
        workflow: StrategyStudioWorkflowDefinition,
        resolved_inputs: dict[str, Any],
        workflow_inputs: Mapping[str, Any],
        variables: Mapping[str, Any],
    ) -> RuntimeNodeContext:
        runtime_variables = dict(variables)
        runtime_variables["__workflow_definition__"] = workflow
        return RuntimeNodeContext(
            workflow_id=workflow.workflow_id,
            workflow_version="1",
            run_id=run_id,
            node_id=node.node_id,
            node_type=node.type,
            mode=workflow.execution_profile.mode,
            config=dict(node.config),
            runtime_inputs=dict(workflow_inputs),
            variables=runtime_variables,
        )

    def _execution_feedback_validation_issues(
        self, workflow: StrategyStudioWorkflowDefinition,
    ) -> list[StrategyStudioWorkflowValidationIssue]:
        dependent = execution_feedback_dependent_node_ids(workflow)
        if not dependent:
            return []
        issues: list[StrategyStudioWorkflowValidationIssue] = []

        def fail(code: str, message: str, path: str = "workflowConfig") -> None:
            issues.append(StrategyStudioWorkflowValidationIssue(
                severity="error", code=code, message=message, path=path,
            ))

        if (workflow.workflow_config.stateful is not True
                or workflow.workflow_config.evaluation_mode != "stateful_bar"):
            fail("execution_feedback_stateful_runtime_required", "Execution feedback requires stateful=true and evaluationMode=stateful_bar.")
        if workflow.execution_profile.mode in {"live", "paper"} or workflow.workflow_config.runtime_mode in {"live", "paper"}:
            fail("execution_feedback_runtime_unsupported", "Execution feedback v1 is supported only by native research replay.")
        # A conditional/disabled dependency can skip a consumer and silently
        # acknowledge unobserved receipts. V1 requires this whole chain every bar.
        required = set(dependent)
        changed = True
        while changed:
            changed = False
            for edge in workflow.edges:
                if edge.to_node_id in required and edge.from_node_id not in required:
                    required.add(edge.from_node_id)
                    changed = True
        for index, node in enumerate(workflow.nodes):
            # Native replay requires a producer identity for every admitted entry,
            # including producers outside the feedback-dependent branch. Reject
            # an omitted/invalid static identity before queuing any research work;
            # dynamic operands remain subject to the strict runtime guard.
            if node.enabled and node.type == "decision.signal_rule_engine":
                template = node.config.get("signalTemplate")
                metadata = template.get("metadata") if isinstance(template, Mapping) else None
                operand = metadata.get("executionFeedbackRef") if isinstance(metadata, Mapping) else None
                valid = isinstance(operand, Mapping)
                operand_type = str(operand.get("type") or "").strip().lower() if valid else ""
                if operand_type == "constant":
                    try:
                        validate_execution_feedback_ref(operand.get("value"))
                    except ValueError:
                        valid = False
                elif operand_type in {"feature", "parameter"}:
                    valid = bool(str(operand.get("ref") or "").strip())
                elif operand_type == "bar":
                    valid = bool(str(operand.get("field") or "").strip())
                else:
                    valid = False
                if not valid:
                    fail("execution_feedback_ref_invalid",
                         f"Entry producer `{node.node_id}` requires a typed signalTemplate.metadata.executionFeedbackRef operand when execution feedback is enabled. Supply a stable non-empty string identity (or a feature/parameter/bar operand resolving to one) in a new validated workflow revision; do not mutate a frozen audit workflow.",
                         f"nodes[{index}].config.signalTemplate.metadata.executionFeedbackRef")
            if node.node_id in required and not node.enabled:
                fail("execution_feedback_skipped_consumer_unsupported", "Feedback consumers and their dependencies must be enabled every bar.", f"nodes[{index}].enabled")
            if node.node_id in dependent and self._is_cache_enabled(node):
                fail("execution_feedback_cache_unsupported", "Feedback-dependent nodes cannot cache signal or feature outputs.", f"nodes[{index}].config")
            if node.node_id in dependent and node.type == "source.execution_feedback" and dict(node.config) != {"version": EXECUTION_FEEDBACK_VERSION}:
                fail("execution_feedback_config_invalid", "Execution feedback requires execution_feedback.v1 and no inline feedback payload.", f"nodes[{index}].config")
        if any(edge.when is not None and edge.to_node_id in required for edge in workflow.edges):
            fail("execution_feedback_conditional_consumer_unsupported", "Feedback-dependent chains cannot be conditional in v1.", "edges")
        return issues

    def validate(self, workflow: StrategyStudioWorkflowDefinition) -> list[StrategyStudioWorkflowValidationIssue]:
        issues = self._execution_feedback_validation_issues(workflow)
        nodes_by_id: dict[str, StrategyStudioWorkflowNode] = {}
        incoming: dict[str, list[str]] = defaultdict(list)
        incoming_aliases: dict[tuple[str, str], list[str | None]] = defaultdict(list)
        outgoing: dict[str, list[str]] = defaultdict(list)
        agent_strategy_workflow = (
            workflow.origin.source_type == "agent_generated"
            or workflow.metadata.get("generatedFromAgent") is True
        )

        if agent_strategy_workflow and not workflow.nodes:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="error",
                    path="nodes",
                    message="Workflow must contain at least one executable node; an empty Workflow is invalid.",
                    code="workflow_graph_empty",
                )
            )
        if not workflow.universe_spec.symbols:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="warning",
                    path="universeSpec.symbols",
                    message="Universe symbols are empty. Configure at least one primary symbol for a stable SPEC V2 package.",
                )
            )
        if not workflow.universe_spec.primary_timeframe:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="warning",
                    path="universeSpec.primaryTimeframe",
                    message="Primary timeframe is empty. Configure `universeSpec.primaryTimeframe` or `executionProfile.timeframe`.",
                )
            )
        if not workflow.data_subscription_spec.subscriptions:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="warning",
                    path="dataSubscriptionSpec.subscriptions",
                    message="No explicit data subscriptions are configured. The package will fall back to execution profile derived subscriptions.",
                )
            )
        if not workflow.runtime_specs.risk_spec:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="warning",
                    path="runtimeSpecs.riskSpec",
                    message="Risk spec is empty. SPEC V2 packages should provide explicit riskSpec configuration.",
                )
            )
        if not workflow.runtime_specs.ee_spec:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="warning",
                    path="runtimeSpecs.eeSpec",
                    message="Exit Engine spec is empty. SPEC V2 packages must provide an explicit strategy-level eeSpec configuration.",
                )
            )

        workflow_symbol = str(workflow.execution_profile.symbol or "").strip().upper()
        workflow_timeframe = str(workflow.execution_profile.timeframe or "").strip()
        universe_symbols = {str(item).strip().upper() for item in workflow.universe_spec.symbols if str(item).strip()}
        primary_timeframe = str(workflow.universe_spec.primary_timeframe or "").strip()
        if workflow_symbol and universe_symbols and workflow_symbol not in universe_symbols:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="error",
                    path="executionProfile.symbol",
                    message=(
                        f"Execution profile symbol `{workflow_symbol}` must be included in universeSpec.symbols "
                        "so workflow run, backtest, and simulation use the same symbol."
                    ),
                )
            )
        if workflow_timeframe and primary_timeframe and workflow_timeframe != primary_timeframe:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="error",
                    path="universeSpec.primaryTimeframe",
                    message=(
                        f"Universe primary timeframe `{primary_timeframe}` must match executionProfile.timeframe "
                        f"`{workflow_timeframe}`."
                    ),
                )
            )
        for index, subscription in enumerate(workflow.data_subscription_spec.subscriptions):
            subscription_symbol = str(subscription.symbol or "").strip().upper()
            if (
                subscription.stream == "bars"
                and subscription_symbol
                and universe_symbols
                and subscription_symbol not in universe_symbols
            ):
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"dataSubscriptionSpec.subscriptions[{index}].symbol",
                        message=(
                            f"Bar subscription symbol `{subscription_symbol}` must be included in "
                            "universeSpec.symbols. A data subscription does not grant execution authority."
                        ),
                        code="workflow_observation_symbol_outside_universe",
                    )
                )

        for index, node in enumerate(workflow.nodes):
            if node.node_id in nodes_by_id:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"nodes[{index}].nodeId",
                        message=f"Duplicate nodeId `{node.node_id}`.",
                    )
                )
                continue
            nodes_by_id[node.node_id] = node
            if node.type not in self._definitions:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"nodes[{index}].type",
                        message=f"Unsupported node type `{node.type}`.",
                    )
                )
            if node.type == "control.conditional_router":
                routes = node.config.get("routes")
                if node.config.get("version") != "conditional_router.v1":
                    issues.append(StrategyStudioWorkflowValidationIssue(
                        severity="error", path=f"nodes[{index}].config.version",
                        message="Conditional Router config.version must be `conditional_router.v1`.",
                        code="conditional_router_config_invalid", nodeId=node.node_id,
                    ))
                if node.config.get("selectionMode") != "single_select":
                    issues.append(StrategyStudioWorkflowValidationIssue(
                        severity="error", path=f"nodes[{index}].config.selectionMode",
                        message="Conditional Router selectionMode must be `single_select`.",
                        code="conditional_router_config_invalid", nodeId=node.node_id,
                    ))
                route_items = (
                    [item for item in routes if isinstance(item, Mapping)]
                    if isinstance(routes, Sequence) and not isinstance(routes, (str, bytes))
                    else []
                )
                if not route_items:
                    issues.append(StrategyStudioWorkflowValidationIssue(
                        severity="error", path=f"nodes[{index}].config.routes",
                        message="Conditional Router requires at least one route.",
                        code="conditional_router_config_invalid", nodeId=node.node_id,
                    ))
                route_keys = [str(item.get("routeKey") or "").strip() for item in route_items]
                if any(not key for key in route_keys) or len(set(route_keys)) != len(route_keys):
                    issues.append(StrategyStudioWorkflowValidationIssue(
                        severity="error", path=f"nodes[{index}].config.routes",
                        message="Conditional Router routeKey values must be non-empty and unique.",
                        code="conditional_router_route_key_invalid", nodeId=node.node_id,
                    ))
                for route_index, route in enumerate(route_items):
                    try:
                        _condition_matches({}, route.get("when"))
                    except ValueError as exc:
                        issues.append(StrategyStudioWorkflowValidationIssue(
                            severity="error", path=f"nodes[{index}].config.routes[{route_index}].when",
                            message=str(exc), code="conditional_router_condition_invalid", nodeId=node.node_id,
                        ))
                if (
                    workflow.workflow_config.stateful is not True
                    or workflow.workflow_config.evaluation_mode != "stateful_bar"
                ):
                    issues.append(StrategyStudioWorkflowValidationIssue(
                        severity="error", path="workflowConfig.evaluationMode",
                        message=(
                            "Conditional Router requires workflowConfig.stateful=true and "
                            "evaluationMode=stateful_bar so backtests and simulations route each causal bar "
                            "instead of selecting one route for an entire vectorized batch."
                        ),
                        code="conditional_router_stateful_runtime_required", nodeId=node.node_id,
                    ))
            if node.type == "decision.route_merge" and node.config.get("version") != "route_merge.v1":
                issues.append(StrategyStudioWorkflowValidationIssue(
                    severity="error", path=f"nodes[{index}].config.version",
                    message="Route Merge config.version must be `route_merge.v1`.",
                    code="route_merge_config_invalid", nodeId=node.node_id,
                ))
            if node.type == "control.position_ownership_gate" and node.config.get("version") != "position_ownership_gate.v1":
                issues.append(StrategyStudioWorkflowValidationIssue(
                    severity="error", path=f"nodes[{index}].config.version",
                    message="Position Ownership Gate config.version must be `position_ownership_gate.v1`.",
                    code="position_ownership_gate_config_invalid", nodeId=node.node_id,
                ))
            if node.type in {"source.market_bars", "input.market_bars"}:
                raw_timeframe = node.config.get("timeframe") or workflow.execution_profile.timeframe
                if raw_timeframe is not None:
                    try:
                        require_fixed_bar_timeframe_seconds(raw_timeframe)
                    except ValueError as exc:
                        issues.append(StrategyStudioWorkflowValidationIssue(
                            severity="error", path=f"nodes[{index}].config.timeframe",
                            message=str(exc), code="workflow_bar_timeframe_invalid", nodeId=node.node_id,
                        ))
                node_symbol = str(node.config.get("symbol") or "").strip().upper()
                if node_symbol and universe_symbols and node_symbol not in universe_symbols:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].config.symbol",
                            message=(
                                f"Market bars node symbol `{node_symbol}` must be included in "
                                "universeSpec.symbols. Observation assets do not expand execution authority."
                            ),
                            code="workflow_observation_symbol_outside_universe",
                            nodeId=node.node_id,
                        )
                    )
            if node.type == "feature.indicator_pack":
                legacy_validation_blocking = False
                if node.config.get("version") == "indicator_pack.v2":
                    derived_features = node.config.get("derivedFeatures")
                    if isinstance(derived_features, Mapping):
                        try:
                            _compile_derived_features(node.config)
                        except _DerivedFeatureCompilationError as exc:
                            legacy_validation_blocking = True
                            suggestion = None
                            if exc.code in {"derived_feature_cost_limit_exceeded", "derived_feature_expression_too_long"}:
                                suggestion = (
                                    "Keep ordinary short arithmetic intact, but replace manually expanded window terms with "
                                    "rolling_sum, rolling_mean, rolling_std, or rolling_wma; use a registered indicator "
                                    "when it matches the requested semantics."
                                )
                            issues.append(
                                StrategyStudioWorkflowValidationIssue(
                                    severity="error",
                                    path=f"nodes[{index}].config.derivedFeatures.{exc.feature_name}",
                                    message=f"Invalid derived feature `{exc.feature_name}` expression: {exc}",
                                    code=exc.code,
                                    nodeId=node.node_id,
                                    suggestion=suggestion,
                                )
                            )

                    # V2 evaluated its array in saved order. Preserve that
                    # validation contract even though V3 plans are dependency
                    # sorted by the generic compiler.
                    configured_features = node.config.get("features")
                    if isinstance(configured_features, Sequence) and not isinstance(configured_features, (str, bytes)):
                        declared_outputs: set[str] = set()
                        chainable_source_types = {
                            "ema", "rsi", "sma", "wma", "macd", "bollinger_bands",
                            "keltner_channels", "wavetrend", "linear_regression",
                        }
                        raw_sources = {"open", "high", "low", "close", "volume", "hlc3", "ohlc4"}
                        for feature_index, definition in enumerate(configured_features):
                            if not isinstance(definition, Mapping):
                                continue
                            feature_type = str(definition.get("type") or "").strip().lower()
                            inputs = definition.get("inputs") if isinstance(definition.get("inputs"), Mapping) else {}
                            params = definition.get("params") if isinstance(definition.get("params"), Mapping) else {}
                            source_name = str(inputs.get("source") or "").strip()
                            if (
                                feature_type in chainable_source_types
                                and source_name
                                and source_name not in raw_sources
                                and source_name not in declared_outputs
                            ):
                                issues.append(
                                    StrategyStudioWorkflowValidationIssue(
                                        severity="error",
                                        path=f"nodes[{index}].config.features[{feature_index}].inputs.source",
                                        message=(
                                            f"Feature source `{source_name}` must be a raw bar field or an output "
                                            "declared by an earlier feature item."
                                        ),
                                        code="indicator_pack_feature_source_unknown",
                                        nodeId=node.node_id,
                                        suggestion="Move the source-producing feature before this item or correct inputs.source.",
                                    )
                                )
                            if feature_type == "session_vwap":
                                session_timezone = str(params.get("sessionTimezone") or "").strip()
                                reset_time = str(params.get("resetTime") or "").strip()
                                try:
                                    if not session_timezone:
                                        raise ValueError
                                    ZoneInfo(session_timezone)
                                except (KeyError, ValueError):
                                    legacy_validation_blocking = True
                                    issues.append(StrategyStudioWorkflowValidationIssue(
                                        severity="error",
                                        path=f"nodes[{index}].config.features[{feature_index}].params.sessionTimezone",
                                        message="session_vwap requires a valid IANA sessionTimezone.",
                                        code="session_vwap_timezone_invalid",
                                        nodeId=node.node_id,
                                    ))
                                try:
                                    if len(reset_time) != 8 or time.fromisoformat(reset_time).tzinfo is not None:
                                        raise ValueError
                                except ValueError:
                                    legacy_validation_blocking = True
                                    issues.append(StrategyStudioWorkflowValidationIssue(
                                        severity="error",
                                        path=f"nodes[{index}].config.features[{feature_index}].params.resetTime",
                                        message="session_vwap resetTime must use local HH:MM:SS.",
                                        code="session_vwap_reset_time_invalid",
                                        nodeId=node.node_id,
                                    ))
                            outputs = definition.get("outputs")
                            if isinstance(outputs, Sequence) and not isinstance(outputs, (str, bytes)):
                                declared_outputs.update(
                                    str(output).strip()
                                    for output in outputs
                                    if isinstance(output, str) and output.strip()
                                )
                if not legacy_validation_blocking:
                    try:
                        compile_runtime_computation_plan(node.config)
                    except ComputationConfigError as exc:
                        issues.append(
                            StrategyStudioWorkflowValidationIssue(
                                severity="error",
                                path=f"nodes[{index}].config.{exc.path}" if exc.path else f"nodes[{index}].config",
                                message=str(exc),
                                code=exc.code,
                                nodeId=node.node_id,
                            )
                        )
            if node.type == "feature.computation_transform":
                try:
                    plan = compile_runtime_computation_plan(node.config)
                except ComputationConfigError as exc:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].config.{exc.path}" if exc.path else f"nodes[{index}].config",
                            message=str(exc),
                            code=exc.code,
                            nodeId=node.node_id,
                        )
                    )
                else:
                    source_edges = [
                        edge
                        for edge in workflow.edges
                        if edge.to_node_id == node.node_id
                        and edge.to_input_key == "features"
                    ]
                    if len(source_edges) == 1:
                        available_source_fields = declared_feature_output_fields(
                            workflow,
                            source_edges[0].from_node_id,
                        )
                        required_source_fields = set()
                        for computation in plan.computations:
                            ports = {port.name: port for port in computation.kernel.definition.input_ports} if computation.kernel is not None else {}
                            for port_name, reference in computation.inputs.items():
                                for ref in reference.refs:
                                    if ref == "source.frame" and getattr(ports.get(port_name), "data_type", None) == "barFrame":
                                        required_source_fields.update({"symbol","timeframe","timestamp","open","high","low","close","volume"})
                                    elif ref.startswith("source."):
                                        required_source_fields.add(ref.removeprefix("source."))
                        missing_source_fields = sorted(
                            required_source_fields - available_source_fields
                        )
                        if missing_source_fields:
                            issues.append(
                                StrategyStudioWorkflowValidationIssue(
                                    severity="error",
                                    path=f"nodes[{index}].config.computations",
                                    message=(
                                        "Computation Transform references source fields that are not "
                                        "declared by its upstream projection: "
                                        + ", ".join(missing_source_fields)
                                        + "."
                                    ),
                                    code="capability_input_field_missing",
                                    nodeId=node.node_id,
                                    suggestion=(
                                        "Project the missing fields in the upstream Row Merge or correct "
                                        "the source.* input references."
                                    ),
                                )
                            )
                        collisions = sorted(
                            set(plan.output_aliases) & available_source_fields
                        )
                        if collisions:
                            issues.append(
                                StrategyStudioWorkflowValidationIssue(
                                    severity="error",
                                    path=f"nodes[{index}].config.computations",
                                    message=(
                                        "Computation Transform output aliases collide with preserved "
                                        "upstream fields: " + ", ".join(collisions) + "."
                                    ),
                                    code="computation_output_collision",
                                    nodeId=node.node_id,
                                )
                            )
            if node.type == "feature.row_merge":
                try:
                    compile_row_merge_config(node.config)
                except RowMergeError as exc:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].config.{exc.path}" if exc.path else f"nodes[{index}].config",
                            message=str(exc),
                            code=exc.code,
                            nodeId=node.node_id,
                        )
                    )
            if node.type == "feature.volume_profile":
                try:
                    profile_spec = compile_volume_profile_config(node.config)
                    connected_inputs = {
                        edge.to_input_key
                        for edge in workflow.edges
                        if edge.to_node_id == node.node_id
                    }
                    has_distribution = "distributionBars" in connected_inputs
                    if profile_spec.distribution_input_mode == "anchor_bars" and has_distribution:
                        raise PriceDistributionError(
                            "volume_profile_input_mode_mismatch",
                            "distributionBars must be disconnected in anchor_bars mode.",
                            path="distributionInputMode",
                        )
                    if profile_spec.distribution_input_mode == "distribution_bars" and not has_distribution:
                        raise PriceDistributionError(
                            "volume_profile_input_mode_mismatch",
                            "distributionBars must be connected in distribution_bars mode.",
                            path="distributionInputMode",
                        )
                    input_edges = {
                        edge.to_input_key: edge
                        for edge in workflow.edges
                        if edge.to_node_id == node.node_id
                        and edge.to_input_key in {"anchorBars", "distributionBars"}
                    }
                    anchor_source = nodes_by_id.get(input_edges["anchorBars"].from_node_id) if "anchorBars" in input_edges else None
                    distribution_source = nodes_by_id.get(input_edges["distributionBars"].from_node_id) if "distributionBars" in input_edges else None
                    if anchor_source is not None:
                        anchor_lookback = anchor_source.config.get("lookbackBars")
                        if isinstance(anchor_lookback, int) and anchor_lookback < profile_spec.required_anchor_bars:
                            raise PriceDistributionError(
                                "volume_profile_history_insufficient",
                                f"anchorBars source requires at least {profile_spec.required_anchor_bars} bars.",
                                path="window.bars",
                            )
                    if distribution_source is not None and anchor_source is not None:
                        anchor_symbol = str(anchor_source.config.get("symbol") or "").strip().upper()
                        distribution_symbol = str(distribution_source.config.get("symbol") or "").strip().upper()
                        if anchor_symbol and distribution_symbol and anchor_symbol != distribution_symbol:
                            raise PriceDistributionError(
                                "volume_profile_symbol_mismatch",
                                "anchorBars and distributionBars source symbols must match.",
                                path="distributionInputMode",
                            )
                        anchor_seconds = workflow_timeframe_seconds(anchor_source.config.get("timeframe"))
                        distribution_seconds = workflow_timeframe_seconds(distribution_source.config.get("timeframe"))
                        if (
                            not anchor_seconds
                            or not distribution_seconds
                            or distribution_seconds >= anchor_seconds
                            or anchor_seconds % distribution_seconds
                        ):
                            raise PriceDistributionError(
                                "volume_profile_timeframe_invalid",
                                "distributionBars source timeframe must divide and be smaller than anchorBars.",
                                path="distributionInputMode",
                            )
                        required_distribution = profile_spec.required_anchor_bars * (anchor_seconds // distribution_seconds)
                        distribution_lookback = distribution_source.config.get("lookbackBars")
                        if isinstance(distribution_lookback, int) and distribution_lookback < required_distribution:
                            raise PriceDistributionError(
                                "volume_profile_history_insufficient",
                                f"distributionBars source requires at least {required_distribution} bars.",
                                path="window.bars",
                            )
                except PriceDistributionError as exc:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].config.{exc.path}" if exc.path else f"nodes[{index}].config",
                            message=str(exc),
                            code=exc.code,
                            nodeId=node.node_id,
                        )
                    )
            if (node.type == 'feature.state_machine' and node.config.get('executionPositionContext') is not None
                    and (node.config.get('executionPositionContext') not in {'native_flat_pending.v1', 'native_entry_capacity.v1'}
                         or workflow.workflow_config.stateful is not True
                         or workflow.workflow_config.evaluation_mode != 'stateful_bar')):
                issues.append(StrategyStudioWorkflowValidationIssue(severity='error',
                    path=f'nodes[{index}].config.executionPositionContext', nodeId=node.node_id,
                    code='execution_position_context_invalid', message='Typed execution position context requires native stateful_bar.'))
            if node.type == "feature.state_machine":
                try:
                    compile_runtime_state_machine_program(
                        node.config,
                        available_features=available_state_machine_features(workflow, node.node_id),
                    )
                except ValueError as exc:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].{getattr(exc, 'path', 'config')}",
                            message=str(exc),
                            code=getattr(exc, "code", "state_machine_invalid"),
                            nodeId=node.node_id,
                            machineId=getattr(exc, "machine_id", None),
                            transitionId=getattr(exc, "transition_id", None),
                        )
                    )
            if node.type == "feature.asof_join":
                for key, expected in (("version", "feature_asof_join.v1"), ("direction", "backward"), ("requireClosed", True)):
                    if node.config.get(key) != expected:
                        issues.append(
                            StrategyStudioWorkflowValidationIssue(
                                severity="error", path=f"nodes[{index}].config.{key}",
                                message=f"feature.asof_join config.{key} must be {expected!r}.",
                                code="asof_config_invalid", nodeId=node.node_id,
                            )
                        )
            if node.type == "feature.multi_asset_align":
                expected = {
                    "version": "feature_multi_asset_align.v1",
                    "direction": "backward",
                    "eventTimeField": "eventTime",
                    "availableAtField": "availableAt",
                }
                for key, value in expected.items():
                    if node.config.get(key) != value:
                        issues.append(
                            StrategyStudioWorkflowValidationIssue(
                                severity="error",
                                path=f"nodes[{index}].config.{key}",
                                message=f"feature.multi_asset_align config.{key} must be {value!r}.",
                                code="multi_asset_align_config_invalid",
                                nodeId=node.node_id,
                            )
                        )
                if not str(node.config.get("anchorInput") or "").strip():
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].config.anchorInput",
                            message="feature.multi_asset_align requires a stable anchorInput alias.",
                            code="multi_asset_align_config_invalid",
                            nodeId=node.node_id,
                        )
                    )
            if node.type == "feature.synthetic_spread":
                try:
                    compute_synthetic_spread([], config=node.config)
                except ValueError as exc:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].config",
                            message=str(exc),
                            code=getattr(exc, "code", "synthetic_spread_config_invalid"),
                            nodeId=node.node_id,
                        )
                    )
            if node.type == "feature.rolling_statistics":
                try:
                    compute_rolling_statistics([], config=node.config)
                except ValueError as exc:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].config",
                            message=str(exc),
                            code=getattr(exc, "code", "rolling_statistics_config_invalid"),
                            nodeId=node.node_id,
                        )
                    )
            if node.type == "risk.trend_guardrails":
                try:
                    market_regime_filter_enabled(node.config)
                except ValueError as exc:
                    issues.append(StrategyStudioWorkflowValidationIssue(
                        severity="error", path=f"nodes[{index}].config.marketRegimeFilter",
                        message=str(exc), code="trend_guardrails_regime_filter_invalid",
                        nodeId=node.node_id,
                    ))
            if node.type == "decision.position_group_state_machine":
                expected = {"version": "position_group_state_machine.v1"}
                for key in ("stateId", "runId"):
                    if not str(node.config.get(key) or "").strip():
                        expected[key] = None
                for key, value in expected.items():
                    if value is not None and node.config.get(key) == value:
                        continue
                    if value is None and str(node.config.get(key) or "").strip():
                        continue
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].config.{key}",
                            message=(
                                f"decision.position_group_state_machine config.{key} "
                                f"must be {value!r}."
                                if value is not None
                                else f"decision.position_group_state_machine requires config.{key}."
                            ),
                            code="position_group_state_machine_config_invalid",
                            nodeId=node.node_id,
                        )
                    )
            if node.type == "feature.market_regime_classifier":
                try:
                    compile_market_regime_config(node.config)
                except ValueError as exc:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].{getattr(exc, 'path', 'config')}",
                            message=str(exc),
                            code=getattr(exc, "code", "market_regime_config_invalid"),
                            nodeId=node.node_id,
                        )
                    )
            if node.type == "decision.signal_rule_engine":
                if node.config.get('entryExecutionGate') is not None:
                    valid_gate = (node.config.get('entryExecutionGate') in {'flat_no_pending.v1', 'entry_capacity.v1'}
                        and node.config.get('version') == DSL_V3_VERSION
                        and workflow.workflow_config.stateful is True
                        and workflow.workflow_config.evaluation_mode == 'stateful_bar'
                        and any(n.enabled and n.type == 'source.execution_feedback' for n in workflow.nodes))
                    if not valid_gate:
                        issues.append(StrategyStudioWorkflowValidationIssue(severity='error',
                            path=f'nodes[{index}].config.entryExecutionGate', nodeId=node.node_id,
                            code='execution_position_gate_contract_invalid',
                            message='Native entry gate requires DSL v3, stateful_bar and the registered applied-entry feedback provider.'))
                entry_rules_missing = False
                if node.config.get("version") != DSL_V3_VERSION:
                    entry_rules = node.config.get("entryRules")
                    entry_rules_missing = (
                        not isinstance(entry_rules, Sequence)
                        or isinstance(entry_rules, (str, bytes))
                        or not any(
                            isinstance(rule, Mapping) and rule.get("enabled", True) is not False
                            for rule in entry_rules
                        )
                    )
                    if entry_rules_missing:
                        issues.append(
                            StrategyStudioWorkflowValidationIssue(
                                severity="error",
                                path=f"nodes[{index}].config.entryRules",
                                message="decision.signal_rule_engine config.entryRules must contain at least one enabled DSL rule.",
                                code="signal_rule_dsl_missing_entry_rules",
                                nodeId=node.node_id,
                            )
                        )
                try:
                    compile_signal_rule_engine_config(
                        node.config,
                        available_features=available_signal_rule_features(workflow, node.node_id),
                        node_id=node.node_id,
                    )
                except SignalRuleEngineDslError as exc:
                    if not (entry_rules_missing and exc.code == "signal_rule_dsl_missing_entry_rules"):
                        issues.append(
                            StrategyStudioWorkflowValidationIssue(
                                severity="error",
                                path=f"nodes[{index}].{exc.path}",
                                message=str(exc),
                                code=exc.code,
                                nodeId=exc.node_id,
                                ruleId=exc.rule_id,
                            )
                        )

        subscription_sources: dict[str, str] = {}
        for index, node in enumerate(workflow.nodes):
            if not node.enabled or node.type not in {"source.market_bars", "input.market_bars"}:
                continue
            symbol = str(node.config.get("symbol") or "").strip()
            timeframe = str(node.config.get("timeframe") or "").strip()
            if not symbol or not timeframe:
                continue
            identity = build_subscription_item_id("bars", symbol, timeframe)
            previous_node_id = subscription_sources.get(identity)
            if previous_node_id is not None:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="warning",
                        path=f"nodes[{index}].config.subscriptionId",
                        message=(
                            f"Duplicate canonical market-data subscription `{identity}`; reuse source "
                            f"`{previous_node_id}` via fan-out instead of creating `{node.node_id}`."
                        ),
                        code="workflow_duplicate_canonical_subscription",
                        nodeId=node.node_id,
                    )
                )
            else:
                subscription_sources[identity] = node.node_id

        semantics = workflow.runtime_semantics_spec
        enabled_nodes = [node for node in workflow.nodes if node.enabled]
        if any(node.type == "feature.state_machine" for node in enabled_nodes):
            if semantics is None or semantics.stateful_feature_runtime is None:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error", path="runtimeSemanticsSpec.statefulFeatureRuntime",
                        message="feature.state_machine requires the registered stateful runtime semantics.",
                        code="workflow_runtime_semantics_missing",
                    )
                )
        if semantics is not None:
            layering_mode = getattr(workflow, "spec_layering_mode", None)
            risk_spec = workflow.runtime_specs.risk_spec
            risk_owner_enabled = risk_spec.get("enabled") is True or (
                layering_mode == "strategy_v3"
                and risk_spec.get("schemaVersion") == "strategy-risk-overlay.v3"
            )
            exit_spec = workflow.runtime_specs.ee_spec
            exit_owner_enabled = exit_spec.get("enabled") is True or (
                layering_mode == "strategy_v3"
                and exit_spec.get("schemaVersion") == "strategy-exit-lifecycle.v3"
            )
            if not risk_owner_enabled:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error", path="runtimeSpecs.riskSpec.enabled",
                        message="riskOwner=risk_management_spec requires an enabled Risk Spec.",
                        code="workflow_semantic_owner_conflict",
                    )
                )
            if not exit_owner_enabled:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error", path="runtimeSpecs.eeSpec.enabled",
                        message="exitOwner=exit_engine_spec requires an enabled EE Spec.",
                        code="workflow_semantic_owner_conflict",
                    )
                )
            for node in enabled_nodes:
                if node.type.startswith("risk.") or node.type.startswith("exit."):
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error", path=f"nodes.{node.node_id}.type", nodeId=node.node_id,
                            message="Risk/EE Stage Graph nodes conflict with runtime Spec ownership.",
                            code="workflow_semantic_owner_conflict",
                        )
                    )

        for index, edge in enumerate(workflow.edges):
            if edge.from_node_id not in nodes_by_id:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"edges[{index}].fromNodeId",
                        message=f"Unknown source node `{edge.from_node_id}`.",
                    )
                )
                continue
            if edge.to_node_id not in nodes_by_id:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"edges[{index}].toNodeId",
                        message=f"Unknown target node `{edge.to_node_id}`.",
                    )
                )
                continue
            incoming[edge.to_node_id].append(edge.to_input_key)
            incoming_aliases[(edge.to_node_id, edge.to_input_key)].append(edge.to_input_alias)
            outgoing[edge.from_node_id].append(edge.to_node_id)
            source_node = nodes_by_id[edge.from_node_id]
            target_node = nodes_by_id[edge.to_node_id]
            target_definition = self._definitions.get(target_node.type)
            if target_definition is not None:
                allowed_input_keys = set(target_definition.input_keys) | set(target_definition.optional_input_keys)
                if edge.to_input_key not in allowed_input_keys:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"edges[{index}].toInputKey",
                            message=(
                                f"Edge to `{edge.to_node_id}` (`{target_node.type}`) uses unsupported input "
                                f"`{edge.to_input_key}`. Allowed inputs: {', '.join(sorted(allowed_input_keys))}."
                            ),
                        )
                    )
                else:
                    target_contracts = strategy_studio_node_input_contracts(
                        target_definition.node_type,
                        target_definition.input_keys,
                        target_definition.optional_input_keys,
                    )
                    input_contract = target_contracts.get(edge.to_input_key) or {}
                    expected_object_types = {
                        str(item).strip()
                        for item in input_contract.get("expectedObjectTypes", [])
                        if isinstance(item, str) and item.strip()
                    }
                    source_object_type = str(
                        strategy_studio_node_output_contract(source_node.type).get("objectType") or ""
                    ).strip()
                    routed_context_passthrough = (
                        source_node.type == "control.conditional_router"
                        and str(edge.from_path or "$").strip() == "$.data.context"
                    )
                    if (
                        expected_object_types
                        and "generic_object" not in expected_object_types
                        and source_object_type
                        and source_object_type not in expected_object_types
                        and not routed_context_passthrough
                    ):
                        issues.append(
                            StrategyStudioWorkflowValidationIssue(
                                severity="error",
                                path=f"edges[{index}].toInputKey",
                                message=(
                                    f"Edge to `{edge.to_node_id}` input `{edge.to_input_key}` expects "
                                    f"{', '.join(sorted(expected_object_types))}, but source `{edge.from_node_id}` "
                                    f"outputs `{source_object_type}`."
                                ),
                            )
                        )
            normalized_from_path = str(edge.from_path or "$").strip() or "$"
            compatible_paths = strategy_studio_node_compatible_from_paths(source_node.type)
            preferred_path = strategy_studio_node_primary_from_path(source_node.type)
            if normalized_from_path not in compatible_paths:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"edges[{index}].fromPath",
                        message=(
                            f"Edge from `{edge.from_node_id}` (`{source_node.type}`) uses unsupported fromPath "
                            f"`{edge.from_path}`. Preferred path is `{preferred_path}`; allowed paths: {', '.join(compatible_paths)}."
                        ),
                    )
                )

        conditional_edges = [edge for edge in workflow.edges if edge.when is not None]
        if conditional_edges and workflow.workflow_config.conditional_routing_enabled is not True:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="error",
                    path="workflowConfig.conditionalRoutingEnabled",
                    message="Workflow edges with `when` require conditionalRoutingEnabled=true.",
                    code="conditional_routing_not_enabled",
                )
            )
        if workflow.workflow_config.conditional_routing_enabled is True and not conditional_edges:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="warning",
                    path="edges",
                    message="conditionalRoutingEnabled=true but the Workflow has no conditional edges.",
                    code="conditional_routing_edges_missing",
                )
            )

        conditional_targets_by_controller: dict[str, set[str]] = defaultdict(set)
        controlled_route_keys_by_router: dict[str, set[str]] = defaultdict(set)
        for edge_index, edge in enumerate(workflow.edges):
            if edge.when is None:
                continue
            source_node = nodes_by_id.get(edge.from_node_id)
            if source_node is None:
                continue
            if source_node.type != "control.conditional_router":
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"edges[{edge_index}].fromNodeId",
                        message="Conditional branch edges must be controlled by control.conditional_router.",
                        code="conditional_edge_controller_invalid",
                    )
                )
                continue
            conditional_targets_by_controller[source_node.node_id].add(edge.to_node_id)
            condition = edge.when.model_dump(by_alias=True)
            condition_path = str(condition.get("path") or "$").strip()
            condition_operator = str(condition.get("operator") or "equals").strip()
            condition_contract = strategy_studio_node_output_contract(source_node.type).get("conditionPaths")
            allowed_condition_paths = (
                set(condition_contract)
                if isinstance(condition_contract, Mapping)
                else set()
            )
            if condition_path not in allowed_condition_paths:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"edges[{edge_index}].when.path",
                        message=(
                            f"Conditional edge path `{condition_path}` is not declared by "
                            f"the `{source_node.type}` output contract."
                        ),
                        code="conditional_edge_path_invalid",
                        nodeId=source_node.node_id,
                    )
                )
            if condition_path != "$.data.effectiveRouteKey" or condition_operator != "equals":
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"edges[{edge_index}].when",
                        message=(
                            "A single-select Router branch edge must compare "
                            "`$.data.effectiveRouteKey` with `equals`."
                        ),
                        code="conditional_router_branch_condition_invalid",
                        nodeId=source_node.node_id,
                    )
                )
                continue
            route_key = str(condition.get("value") or "").strip()
            configured_routes = source_node.config.get("routes")
            configured_route_items = (
                configured_routes
                if isinstance(configured_routes, Sequence)
                and not isinstance(configured_routes, (str, bytes))
                else []
            )
            configured_route_keys = {
                str(item.get("routeKey") or "").strip()
                for item in configured_route_items
                if isinstance(item, Mapping)
                and item.get("enabled") is not False
            }
            if not route_key or route_key not in configured_route_keys:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"edges[{edge_index}].when.value",
                        message=f"Conditional edge routeKey `{route_key or '<empty>'}` is not enabled on Router `{source_node.node_id}`.",
                        code="conditional_router_edge_route_unknown",
                        nodeId=source_node.node_id,
                    )
                )
                continue
            controlled_route_keys_by_router[source_node.node_id].add(route_key)

        controllers_by_target: dict[str, set[str]] = defaultdict(set)
        for controller_id, targets in conditional_targets_by_controller.items():
            for target_id in targets:
                controllers_by_target[target_id].add(controller_id)
        for target_id, controller_ids in controllers_by_target.items():
            if len(controller_ids) > 1:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path="edges",
                        message=(
                            f"Conditional branch node `{target_id}` has multiple controlling Routers: "
                            f"{', '.join(sorted(controller_ids))}."
                        ),
                        code="conditional_branch_multiple_controllers",
                        nodeId=target_id,
                    )
                )

        def reachable_route_merges(start_node_id: str) -> set[str]:
            found: set[str] = set()
            pending = [start_node_id]
            visited: set[str] = set()
            while pending:
                current_id = pending.pop()
                if current_id in visited:
                    continue
                visited.add(current_id)
                current_node = nodes_by_id.get(current_id)
                if current_node is not None and current_node.type == "decision.route_merge":
                    found.add(current_id)
                    continue
                pending.extend(outgoing.get(current_id, []))
            return found

        for router in (node for node in workflow.nodes if node.type == "control.conditional_router"):
            routes = router.config.get("routes")
            route_items = (
                routes
                if isinstance(routes, Sequence)
                and not isinstance(routes, (str, bytes))
                else []
            )
            enabled_route_keys = {
                str(item.get("routeKey") or "").strip()
                for item in route_items
                if isinstance(item, Mapping)
                and item.get("enabled") is not False
                and str(item.get("routeKey") or "").strip()
            }
            branch_targets = conditional_targets_by_controller.get(router.node_id, set())
            if not branch_targets:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path="edges",
                        message=f"Conditional Router `{router.node_id}` must control at least one branch edge.",
                        code="conditional_router_branches_missing",
                        nodeId=router.node_id,
                    )
                )
                continue
            missing_route_edges = enabled_route_keys - controlled_route_keys_by_router.get(router.node_id, set())
            if missing_route_edges:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path="edges",
                        message=(
                            f"Conditional Router `{router.node_id}` has enabled routes without branch edges: "
                            f"{', '.join(sorted(missing_route_edges))}."
                        ),
                        code="conditional_router_route_edge_missing",
                        nodeId=router.node_id,
                    )
                )
            common_merges: set[str] | None = None
            for target_id in branch_targets:
                target_merges = reachable_route_merges(target_id)
                common_merges = target_merges if common_merges is None else common_merges & target_merges
            router_merge_ids = {
                edge.to_node_id
                for edge in workflow.edges
                if edge.from_node_id == router.node_id
                and edge.to_input_key == "routeContext"
                and nodes_by_id.get(edge.to_node_id) is not None
                and nodes_by_id[edge.to_node_id].type == "decision.route_merge"
            }
            matching_merge_ids = (common_merges or set()) & router_merge_ids
            if len(matching_merge_ids) != 1:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path="edges",
                        message=(
                            f"All branches controlled by Router `{router.node_id}` must converge on exactly one "
                            "decision.route_merge that also receives that Router's routeContext."
                        ),
                        code="conditional_router_merge_invalid",
                        nodeId=router.node_id,
                    )
                )
                continue
            merge_id = next(iter(matching_merge_ids))
            merge_aliases = {
                str(edge.to_input_alias or "").strip()
                for edge in workflow.edges
                if edge.to_node_id == merge_id
                and edge.to_input_key == "decisions"
                and str(edge.to_input_alias or "").strip()
            }
            missing_aliases = controlled_route_keys_by_router.get(router.node_id, set()) - merge_aliases
            unknown_aliases = merge_aliases - enabled_route_keys
            if missing_aliases or unknown_aliases:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path="edges",
                        message=(
                            f"Route Merge `{merge_id}` aliases must match Router `{router.node_id}` routes; "
                            f"missing={sorted(missing_aliases)}, unknown={sorted(unknown_aliases)}."
                        ),
                        code="conditional_router_merge_alias_invalid",
                        nodeId=merge_id,
                    )
                )

        ownership_routers = [
            node
            for node in workflow.nodes
            if node.type == "control.conditional_router"
            and isinstance(node.config.get("positionRouting"), Mapping)
            and node.config["positionRouting"].get("ownership") == "entry_fill_route"
        ]
        for router in ownership_routers:
            router_position_edges = [
                edge
                for edge in workflow.edges
                if edge.to_node_id == router.node_id
                and edge.to_input_key == "position"
                and nodes_by_id.get(edge.from_node_id) is not None
                and nodes_by_id[edge.from_node_id].type == "source.position_context"
            ]
            if not router_position_edges:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path="edges",
                        message=(
                            f"Conditional Router `{router.node_id}` with entry_fill_route ownership must "
                            "receive its `position` input from source.position_context."
                        ),
                        code="conditional_router_position_context_missing",
                        nodeId=router.node_id,
                    )
                )
                continue

            position_node_ids = {edge.from_node_id for edge in router_position_edges}
            matching_gates = []
            for gate in workflow.nodes:
                if gate.type != "control.position_ownership_gate":
                    continue
                gate_edges = [edge for edge in workflow.edges if edge.to_node_id == gate.node_id]
                has_route_context = any(
                    edge.from_node_id == router.node_id and edge.to_input_key == "routeContext"
                    for edge in gate_edges
                )
                has_position_context = any(
                    edge.from_node_id in position_node_ids and edge.to_input_key == "position"
                    for edge in gate_edges
                )
                if has_route_context and has_position_context:
                    matching_gates.append(gate)
            if not matching_gates:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path="edges",
                        message=(
                            f"Conditional Router `{router.node_id}` with entry_fill_route ownership must "
                            "share its routeContext and position source with a control.position_ownership_gate."
                        ),
                        code="conditional_router_ownership_gate_missing",
                        nodeId=router.node_id,
                    )
                )

        if workflow.output_node_id and workflow.output_node_id not in nodes_by_id:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="error",
                    path="outputNodeId",
                    message=f"Unknown output node `{workflow.output_node_id}`.",
                )
            )
        if agent_strategy_workflow and (
            workflow.output_contract.publishable is not True
            or workflow.output_contract.type != "trade_signal_batch"
        ):
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="error",
                    path="outputContract",
                    message=(
                        "Agent-generated strategy workflows must declare a publishable "
                        "`trade_signal_batch` output contract."
                    ),
                    code="agent_workflow_not_publishable",
                )
            )
        if (
            workflow.output_contract.publishable
            or workflow.output_contract.type == "trade_signal_batch"
            or agent_strategy_workflow
        ):
            output_node = nodes_by_id.get(workflow.output_node_id or "")
            if output_node is None:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path="outputNodeId",
                        message="Publishable strategy workflows must explicitly set outputNodeId to an `execution.trade_signal_batch` node.",
                    )
                )
            elif output_node.type != "execution.trade_signal_batch":
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path="outputNodeId",
                        message=(
                            "Publishable strategy workflows must output `trade_signal_batch`; "
                            f"output node `{output_node.node_id}` is `{output_node.type}`."
                        ),
                    )
                )

        order = self._topological_order(workflow)
        if order is None:
            issues.append(
                StrategyStudioWorkflowValidationIssue(
                    severity="error",
                    path="edges",
                    message="Workflow contains a cycle.",
                )
            )

        for index, node in enumerate(workflow.nodes):
            definition = self._definitions.get(node.type)
            if definition is None:
                continue
            optional_inputs = set(definition.optional_input_keys)
            required_inputs = {key for key in definition.input_keys if key not in optional_inputs}
            input_contracts = strategy_studio_node_input_contracts(
                definition.node_type,
                definition.input_keys,
                definition.optional_input_keys,
            )
            incoming_counts: dict[str, int] = {}
            for key in incoming.get(node.node_id, []):
                incoming_counts[key] = incoming_counts.get(key, 0) + 1
            if (
                node.type == "decision.signal_rule_engine"
                and node.config.get("version") == DSL_V3_VERSION
                and incoming_counts.get("features") == 1
                and any(
                    not str(alias or "").strip()
                    for alias in incoming_aliases.get((node.node_id, "features"), [])
                )
            ):
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"nodes[{index}].inputs.features",
                        message=f"Node `{node.node_id}` DSL v3 features input requires a stable toInputAlias.",
                        code="workflow_input_alias_required",
                        nodeId=node.node_id,
                    )
                )
            for key, count in sorted(incoming_counts.items()):
                if node.type == "feature.multi_asset_align" and key == "frames" and count < 2:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].inputs.frames",
                            message="feature.multi_asset_align requires at least two aliased frame edges.",
                            code="multi_asset_align_inputs_incomplete",
                            nodeId=node.node_id,
                        )
                    )
                if node.type == "feature.row_merge" and key == "features" and count < 2:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].inputs.features",
                            message="feature.row_merge requires at least two aliased feature-set edges.",
                            code="row_merge_inputs_incomplete",
                            nodeId=node.node_id,
                        )
                    )
                if count <= 1:
                    continue
                contract = input_contracts.get(key) or {}
                max_connections = contract.get("maxConnections")
                allow_multiple = contract.get("allowMultiple") is True
                if not allow_multiple:
                    try:
                        allow_multiple = float(max_connections) > 1
                    except (TypeError, ValueError):
                        allow_multiple = False
                if (
                    node.type == "decision.signal_rule_engine"
                    and key == "features"
                    and node.config.get("version") != DSL_V3_VERSION
                ):
                    allow_multiple = False
                if not allow_multiple:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].inputs.{key}",
                            message=(
                                f"Node `{node.node_id}` input `{key}` has {count} incoming edges but its "
                                "input contract does not allow multiple connections."
                            ),
                        )
                    )
                    continue
                aliases = incoming_aliases.get((node.node_id, key), [])
                normalized_aliases = [str(alias or "").strip() for alias in aliases]
                repeated_edges = [
                    edge
                    for edge in workflow.edges
                    if edge.to_node_id == node.node_id and edge.to_input_key == key
                ]
                source_instruments = {
                    str(
                        nodes_by_id[edge.from_node_id].config.get("instrumentId")
                        or nodes_by_id[edge.from_node_id].config.get("symbol")
                        or ""
                    ).strip().upper()
                    for edge in repeated_edges
                    if edge.from_node_id in nodes_by_id
                    and str(
                        nodes_by_id[edge.from_node_id].config.get("instrumentId")
                        or nodes_by_id[edge.from_node_id].config.get("symbol")
                        or ""
                    ).strip()
                }
                aliases_required = (
                    len(source_instruments) > 1
                    or (node.type == "feature.multi_asset_align" and key == "frames")
                    or (node.type == "feature.row_merge" and key == "features")
                    or (node.type == "feature.market_regime_classifier" and key == "contextFeatures")
                    or (node.type == "decision.route_merge" and key == "decisions")
                    or (
                        node.type == "decision.signal_rule_engine"
                        and key == "features"
                        and node.config.get("version") == "signal_rule_engine.dsl.v3"
                    )
                )
                if aliases_required and any(not alias for alias in normalized_aliases):
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].inputs.{key}",
                            message=f"Node `{node.node_id}` repeated input `{key}` requires a stable toInputAlias on every edge.",
                            code="workflow_input_alias_required",
                            nodeId=node.node_id,
                        )
                    )
                nonempty_aliases = [alias for alias in normalized_aliases if alias]
                if len(nonempty_aliases) != len(set(nonempty_aliases)):
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].inputs.{key}",
                            message=f"Node `{node.node_id}` input `{key}` contains duplicate toInputAlias values.",
                            code="workflow_input_alias_duplicate",
                            nodeId=node.node_id,
                        )
                    )
                if node.type == "feature.multi_asset_align" and key == "frames":
                    anchor_alias = str(node.config.get("anchorInput") or "").strip()
                    if anchor_alias and anchor_alias not in nonempty_aliases:
                        issues.append(
                            StrategyStudioWorkflowValidationIssue(
                                severity="error",
                                path=f"nodes[{index}].config.anchorInput",
                                message="feature.multi_asset_align anchorInput must match a connected toInputAlias.",
                                code="multi_asset_align_anchor_unconnected",
                                nodeId=node.node_id,
                            )
                        )
                if node.type == "feature.row_merge" and key == "features":
                    configured_aliases = {
                        str(item.get("inputAlias") or "").strip()
                        for item in node.config.get("inputs", [])
                        if isinstance(item, Mapping) and str(item.get("inputAlias") or "").strip()
                    }
                    connected_aliases = set(nonempty_aliases)
                    if configured_aliases != connected_aliases:
                        issues.append(
                            StrategyStudioWorkflowValidationIssue(
                                severity="error",
                                path=f"nodes[{index}].config.inputs",
                                message=(
                                    "feature.row_merge config aliases must exactly match connected toInputAlias values; "
                                    f"configured={sorted(configured_aliases)}, connected={sorted(connected_aliases)}."
                                ),
                                code="row_merge_input_alias_mismatch",
                                nodeId=node.node_id,
                            )
                        )
            if node.enabled and node.type == "feature.state_machine":
                # computation_transform is a lossless pass-through: it appends outputs while
                # preserving every upstream field. Walk through that node so an incomplete
                # Row Merge projection cannot hide one hop before a State Machine.
                feature_consumer_id = node.node_id
                seen_feature_nodes: set[str] = set()
                upstream_row_merge: StrategyStudioWorkflowNode | None = None
                while feature_consumer_id not in seen_feature_nodes:
                    seen_feature_nodes.add(feature_consumer_id)
                    feature_edge = next(
                        (
                            edge
                            for edge in workflow.edges
                            if edge.to_node_id == feature_consumer_id
                            and edge.to_input_key == "features"
                        ),
                        None,
                    )
                    if feature_edge is None:
                        break
                    feature_source = nodes_by_id.get(feature_edge.from_node_id)
                    if feature_source is None or not feature_source.enabled:
                        break
                    if feature_source.type == "feature.row_merge":
                        upstream_row_merge = feature_source
                        break
                    if feature_source.type != "feature.computation_transform":
                        break
                    feature_consumer_id = feature_source.node_id

                if upstream_row_merge is not None:
                    try:
                        merge_plan = compile_row_merge_config(upstream_row_merge.config)
                    except RowMergeError:
                        # The Row Merge's own config validation reports the actionable error.
                        pass
                    else:
                        emitted_fields = set(merge_plan.join_keys) | set(merge_plan.output_fields)
                        missing_fields = sorted(REQUIRED_FEATURE_FRAME_FIELDS - emitted_fields)
                        if missing_fields:
                            merge_index = next(
                                position
                                for position, candidate in enumerate(workflow.nodes)
                                if candidate.node_id == upstream_row_merge.node_id
                            )
                            issues.append(
                                StrategyStudioWorkflowValidationIssue(
                                    severity="error",
                                    path=f"nodes[{merge_index}].config.inputs",
                                    message=(
                                        f"Row Merge `{upstream_row_merge.node_id}` feeds State Machine "
                                        f"`{node.node_id}` but does not emit required FeatureFrame fields: "
                                        + ", ".join(missing_fields)
                                        + "."
                                    ),
                                    code="row_merge_feature_frame_projection_incomplete",
                                    nodeId=upstream_row_merge.node_id,
                                    suggestion=(
                                        "Project every missing field from the appropriate upstream input "
                                        "under its exact canonical name; do not alias required FeatureFrame fields."
                                    ),
                                )
                            )
            if (
                node.type == "decision.signal_rule_engine"
                and node.config.get("version") == DSL_V3_VERSION
            ):
                feature_edges = [
                    edge
                    for edge in workflow.edges
                    if edge.to_node_id == node.node_id
                    and edge.to_input_key == "features"
                ]

                def row_clock(node_id: str, seen: frozenset[str] = frozenset()) -> tuple[str, str] | None:
                    if node_id in seen:
                        return None
                    source = nodes_by_id.get(node_id)
                    if source is None:
                        return None
                    if source.type in {"source.market_bars", "input.market_bars"}:
                        symbol = str(source.config.get("symbol") or "").strip().upper()
                        timeframe = str(source.config.get("timeframe") or "").strip().lower()
                        return (symbol, timeframe) if symbol and timeframe else None
                    if source.type == "feature.row_merge":
                        primary_alias = str(source.config.get("primaryInputAlias") or "").strip()
                        upstream = next(
                            (
                                edge.from_node_id
                                for edge in workflow.edges
                                if edge.to_node_id == source.node_id
                                and edge.to_input_key == "features"
                                and str(edge.to_input_alias or "").strip() == primary_alias
                            ),
                            None,
                        )
                        return row_clock(upstream, seen | {node_id}) if upstream is not None else None
                    cardinality_input = {
                        "feature.indicator_pack": "bars",
                        "feature.computation_transform": "features",
                        "feature.state_machine": "features",
                        "feature.volume_profile": "anchorBars",
                        "feature.market_regime_classifier": "primary",
                        "feature.asof_join": "primary",
                        "control.conditional_router": "context",
                    }.get(source.type)
                    if cardinality_input is None:
                        return None
                    upstream = next(
                        (
                            edge.from_node_id
                            for edge in workflow.edges
                            if edge.to_node_id == source.node_id
                            and edge.to_input_key == cardinality_input
                        ),
                        None,
                    )
                    return (
                        row_clock(upstream, seen | {node_id})
                        if upstream is not None
                        else None
                    )

                anchor_alias = str(node.config.get("anchorInput") or "").strip()
                anchor_edge = next(
                    (
                        edge
                        for edge in feature_edges
                        if str(edge.to_input_alias or "").strip() == anchor_alias
                    ),
                    None,
                )
                anchor_clock = (
                    row_clock(anchor_edge.from_node_id)
                    if anchor_edge is not None
                    else None
                )
                if anchor_clock is not None:
                    for edge in feature_edges:
                        alias = str(edge.to_input_alias or "").strip()
                        feature_clock = row_clock(edge.from_node_id)
                        if feature_clock is None or feature_clock == anchor_clock:
                            continue
                        issues.append(
                            StrategyStudioWorkflowValidationIssue(
                                severity="error",
                                path=f"nodes[{index}].inputs.features.{alias or '?'}",
                                message=(
                                    f"Node `{node.node_id}` feature set `{alias}` uses row clock "
                                    f"{feature_clock[0]} {feature_clock[1]}, but anchor `{anchor_alias}` "
                                    f"uses {anchor_clock[0]} {anchor_clock[1]}. DSL v3 requires exact "
                                    "row count and timestamps. Causally ASOF-join higher-timeframe "
                                    "features onto the anchor rows before evaluation, or keep router "
                                    "context only on routeContext/conditional branch edges."
                                ),
                                code="signal_rule_v3_row_clock_mismatch",
                                nodeId=node.node_id,
                            )
                        )
                connected_aliases = {
                    str(alias or "").strip()
                    for alias in incoming_aliases.get((node.node_id, "features"), [])
                    if str(alias or "").strip()
                }
                configured_aliases = {
                    alias
                    for group in (node.config.get("featureSets") or [])
                    if isinstance(group, Mapping)
                    for alias in (
                        [str(value).strip() for value in group.get("inputAliases", []) if str(value).strip()]
                        if isinstance(group.get("inputAliases"), list) and group.get("inputAliases")
                        else [str(group.get("inputAlias") or "").strip()]
                    )
                    if alias
                }
                if connected_aliases and connected_aliases != configured_aliases:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].config.featureSets",
                            message=(
                                f"Node `{node.node_id}` connected features aliases must exactly match "
                                "config.featureSets inputAlias values."
                            ),
                            code="signal_rule_v3_feature_set_mismatch",
                            nodeId=node.node_id,
                        )
                    )
            missing_inputs = sorted(key for key in required_inputs if key not in incoming.get(node.node_id, []))
            for key in missing_inputs:
                expected_object_types = [
                    str(item).strip()
                    for item in (definition.input_contracts.get(key) or {}).get("expectedObjectTypes", [])
                    if str(item).strip()
                ]
                expected_hint = (
                    f" producing {', '.join(expected_object_types)}"
                    if expected_object_types
                    else ""
                )
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"nodes[{index}]",
                        message=f"Node `{node.node_id}` is missing required input `{key}`.",
                        code="workflow_required_input_missing",
                        nodeId=node.node_id,
                        suggestion=(
                            f"Connect a compatible upstream node{expected_hint} to "
                            f"`{node.node_id}.{key}`. Required inputs are graph edges, not node config "
                            "properties or config templates."
                        ),
                    )
                )
            required_config = definition.config_schema.get("required", [])
            for key in required_config:
                if key not in node.config:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].config",
                            message=f"Node `{node.node_id}` is missing required config `{key}`.",
                        )
                    )
            if node.type in {
                "source.crypto_mark",
                "source.crypto_index",
                "source.crypto_funding",
                "source.option_greeks",
            }:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        code="u5_structural_node_execution_unavailable",
                        path=f"nodes[{index}]",
                        nodeId=node.node_id,
                        message=(
                            f"{node.type} is a U5 structural contract only; runtime "
                            "execution is not enabled"
                        ),
                    )
                )
            if node.type == "decision.coded_signal":
                if self._coded_signal_execution_mode != "in_process":
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="error",
                            path=f"nodes[{index}].config.sourceCode",
                            message=(
                                f"Node `{node.node_id}` uses decision.coded_signal, but coded signal execution "
                                f"mode is `{self._coded_signal_execution_mode}`. Configure an isolated coded "
                                "signal runner before enabling this node."
                            ),
                        )
                    )
                source_code = str(
                    node.config.get("sourceCode")
                    or node.config.get("code")
                    or ""
                ).strip()
                entry_function = str(node.config.get("entryFunction") or "generate_signal").strip() or "generate_signal"
                if source_code:
                    for message in _validate_coded_signal_source(source_code, entry_function=entry_function):
                        issues.append(
                            StrategyStudioWorkflowValidationIssue(
                                severity="error",
                                path=f"nodes[{index}].config.sourceCode",
                                message=f"Node `{node.node_id}` coded signal contract error: {message}",
                            )
                        )
            if node.type == "strategy.trend_tracker":
                auto_len = _coerce_int(node.config.get("autoLen"), default=600)
                bars_requirement = max(
                    auto_len + 20,
                    _coerce_int(node.config.get("hmaLen"), default=30) * 3,
                    _coerce_int(node.config.get("adxLen"), default=14) + _coerce_int(node.config.get("adxSmooth"), default=14),
                )
                source_nodes = [
                    edge.from_node_id
                    for edge in workflow.edges
                    if edge.to_node_id == node.node_id and edge.to_input_key == "bars"
                ]
                source_lookback = None
                for source_node_id in source_nodes:
                    source_node = nodes_by_id.get(source_node_id)
                    if source_node and source_node.type == "input.market_bars":
                        source_lookback = _coerce_int(source_node.config.get("lookbackBars"), default=500)
                        break
                if bars_requirement > 0 and source_lookback is not None and source_lookback < bars_requirement:
                    issues.append(
                        StrategyStudioWorkflowValidationIssue(
                            severity="warning",
                            path=f"nodes[{index}].config.autoLen",
                            message=(
                                f"TrendTracker 建议至少提供 {bars_requirement} 根 bars；运行时会自动补足，"
                                "少量数据优先走 market_data API，大窗口优先读取本地 Parquet。"
                            ),
                        )
                    )
        for source_index, source_node in enumerate(workflow.nodes):
            if source_node.type not in {"source.market_bars", "input.market_bars"}:
                continue
            required_history = self._required_lookback_for_node(workflow, source_node.node_id)
            if required_history > 5000:
                issues.append(
                    StrategyStudioWorkflowValidationIssue(
                        severity="error",
                        path=f"nodes[{source_index}].config.lookbackBars",
                        message=(
                            f"Source `{source_node.node_id}` requires {required_history} bars, exceeding the "
                            "runtime history limit of 5000. Increase the distribution timeframe or shorten the window."
                        ),
                        code="workflow_history_requirement_exceeded",
                        nodeId=source_node.node_id,
                    )
                )
        return issues

    async def debug_node(
        self,
        *,
        node_type: str,
        config: Mapping[str, Any] | None = None,
        resolved_inputs: Mapping[str, Any] | None = None,
        runtime_mode: str = "research",
        workflow_id: str | None = None,
        variables: Mapping[str, Any] | None = None,
    ) -> StrategyStudioWorkflowNodeRun:
        definition = self.get_node_definition(node_type)
        node = StrategyStudioWorkflowNode(
            nodeId="debug-node",
            type=node_type,
            title=definition.title,
            description=definition.description,
            config=dict(config or {}),
        )
        workflow = StrategyStudioWorkflowDefinition(
            workflowId=workflow_id or "debug-workflow",
            name="Debug Workflow",
            executionProfile={"mode": runtime_mode},
            nodes=[node],
            edges=[],
            outputNodeId=node.node_id,
        )
        started_at = datetime.now(UTC)
        context = WorkflowExecutionContext(
            workflow=workflow,
            inputs=dict(resolved_inputs or {}),
            variables=dict(variables or {}),
            market_data_client=self._market_data_client,
            workflow_resolver=self._workflow_resolver,
            run_recorder=self._run_recorder,
            event_emitter=self._event_emitter,
        )
        try:
            if node_type in self._framework_nodes:
                output = await self._framework_nodes[node_type].run(
                    self._build_node_context(
                        run_id="debug-run",
                        node=node,
                        workflow=workflow,
                        resolved_inputs=dict(resolved_inputs or {}),
                        workflow_inputs=dict(resolved_inputs or {}),
                        variables=dict(variables or {}),
                    ),
                    dict(resolved_inputs or {}),
                )
            else:
                output = await self._executors[node_type](node, dict(resolved_inputs or {}), context)
            finished_at = datetime.now(UTC)
            return StrategyStudioWorkflowNodeRun(
                nodeId=node.node_id,
                nodeType=node.type,
                status="completed",
                inputs=dict(resolved_inputs or {}),
                output=output,
                metrics={"debugRun": True, "explain": self._build_explain_summary(output)},
                startedAt=started_at.isoformat(),
                finishedAt=finished_at.isoformat(),
                durationMs=(finished_at - started_at).total_seconds() * 1000.0,
            )
        except Exception as exc:
            finished_at = datetime.now(UTC)
            return StrategyStudioWorkflowNodeRun(
                nodeId=node.node_id,
                nodeType=node.type,
                status="failed",
                inputs=dict(resolved_inputs or {}),
                output=None,
                metrics={"debugRun": True},
                error=str(exc),
                startedAt=started_at.isoformat(),
                finishedAt=finished_at.isoformat(),
                durationMs=(finished_at - started_at).total_seconds() * 1000.0,
            )

    def _can_reuse_position_hash(
        self, workflow: StrategyStudioWorkflowDefinition,
        precomputed: Mapping[str, Any],
    ) -> bool:
        # Cloud's schema/data adapter subclasses the engine. Permit adapters
        # only when every helper reached by the synchronous pure path is the
        # captured SDK implementation; a method-name match is not sufficient.
        from ..historical_runtime import event_trace
        if (event_trace.emit_trace is not _POSITION_HASH_TRACE_EMIT
                or event_trace.record_node_performance is not _POSITION_HASH_TRACE_RECORD):
            return False
        trace = event_trace._active.get()
        if trace is not None:
            if type(trace) is not _POSITION_HASH_TRACE_TYPE:
                return False
            for name, expected in _POSITION_HASH_TRACE_METHODS.items():
                actual = getattr(trace, name, None)
                if (getattr(actual, "__self__", None) is not trace
                        or getattr(actual, "__func__", None) is not expected):
                    return False
        for name, expected in _POSITION_HASH_PURE_HELPERS.items():
            actual = getattr(self, name, None)
            if getattr(actual, "__func__", actual) is not expected:
                return False
        for node in workflow.nodes:
            if not node.enabled or node.node_id in precomputed:
                continue
            expected = _POSITION_HASH_PURE_EXECUTORS.get(node.type)
            executor = self._executors.get(node.type)
            if (expected is None or getattr(executor, "__self__", None) is not self
                    or getattr(executor, "__func__", None) is not expected
                    or self._is_cache_enabled(node)):
                return False
        return True

    async def run(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        *,
        inputs: Mapping[str, Any] | None = None,
        variables: Mapping[str, Any] | None = None,
        run_id: str | None = None,
        validate_workflow: bool = True,
        emit_events: bool = True,
        precomputed_node_outputs: Mapping[str, Any] | None = None,
        stop_before_node_types: frozenset[str] | None = None,
        trusted_internal_replay: bool = False,
        compact_internal_replay: bool = False,
        computation_replay_states: dict[str, Any] | None = None,
    ) -> StrategyStudioWorkflowRunState:
        if compact_internal_replay and not trusted_internal_replay:
            raise ValueError("compact_internal_replay requires trusted_internal_replay")
        # ISO formatting avoids platform strftime/locale work on every replay
        # bar while preserving the existing timestamp-based run ID format.
        if not run_id:
            run_stamp = datetime.now(UTC).isoformat(timespec="microseconds")[:26]
            run_stamp = run_stamp.replace("-", "").replace(":", "").replace("T", "")
            run_id = f"workflow-run-{run_stamp}-{uuid4().hex[:6]}"
        started_at = datetime.now(UTC).isoformat()
        feedback_nodes = execution_feedback_dependent_node_ids(workflow)
        issues = self.validate(workflow) if validate_workflow else self._execution_feedback_validation_issues(workflow)
        if feedback_nodes & set(precomputed_node_outputs or {}):
            issues.append(StrategyStudioWorkflowValidationIssue(
                severity="error", path="precomputedNodeOutputs", code="execution_feedback_precompute_unsupported",
                message="Execution feedback and its dependent nodes must execute on every decision bar.",
            ))
        if feedback_nodes and stop_before_node_types and any(
            node.type in stop_before_node_types for node in workflow.nodes
        ):
            issues.append(StrategyStudioWorkflowValidationIssue(
                severity="error", path="stopBeforeNodeTypes", code="execution_feedback_partial_evaluation_unsupported",
                message="Execution feedback requires a complete decision-bar evaluation.",
            ))
        hard_errors = [item for item in issues if item.severity == "error"]
        if hard_errors:
            return StrategyStudioWorkflowRunState(
                runId=run_id,
                workflowId=workflow.workflow_id,
                status="failed",
                startedAt=started_at,
                finishedAt=datetime.now(UTC).isoformat(),
                outputNodeId=workflow.output_node_id,
                output=None,
                nodeRuns=[],
                validationIssues=issues,
                error="Workflow validation failed.",
            )

        runtime_variables = dict(variables or {})
        runtime_variables.pop("__executionFeedbackTrustedContext__", None)
        if trusted_internal_replay:
            runtime_variables["__executionFeedbackTrustedContext__"] = _TRUSTED_EXECUTION_FEEDBACK_CONTEXT
        else:
            runtime_variables.pop("__executionFeedbackWorkflowHash__", None)
        runtime_variables.pop("__nativeComputationReplayStates__", None)
        if computation_replay_states is not None:
            if not trusted_internal_replay:
                raise ValueError("computation_replay_states requires trusted_internal_replay")
            from .runtime_container_copy import _copy_runtime_containers
            runtime_variables["__nativeComputationReplayStates__"] = _copy_runtime_containers(computation_replay_states)
        workflow_stack = runtime_variables.get("__workflow_stack__")
        normalized_stack = list(workflow_stack) if isinstance(workflow_stack, Sequence) and not isinstance(workflow_stack, (str, bytes)) else []
        runtime_variables["__workflow_stack__"] = [*normalized_stack, workflow.workflow_id]
        context = WorkflowExecutionContext(
            workflow=workflow,
            inputs=dict(inputs or {}),
            variables=runtime_variables,
            market_data_client=self._market_data_client,
            workflow_resolver=self._workflow_resolver,
            run_recorder=self._run_recorder,
            event_emitter=self._event_emitter if emit_events else None,
        )
        runtime_precomputed_outputs = dict(precomputed_node_outputs or {})
        # Only exact audited, non-suspending built-ins may share this run-local
        # identity. Custom/subclass executors and callbacks can mutate workflow
        # while a run is active and must retain fresh checks at each consumer.
        context._position_hash_reuse = (
            trusted_internal_replay and not emit_events
            and StrategyStudioWorkflowEngine._can_reuse_position_hash(
                self, workflow, runtime_precomputed_outputs)
        )
        outputs: dict[str, Any] = {}
        node_runs: list[StrategyStudioWorkflowNodeRun] = []
        edges_by_target: dict[str, list[Any]] = defaultdict(list)
        for edge in workflow.edges:
            edges_by_target[edge.to_node_id].append(edge)

        order = self._topological_order(workflow) or []
        nodes_by_id = {node.node_id: node for node in workflow.nodes}
        output_node_id = workflow.output_node_id or (order[-1] if order else None)
        order_indexes = {node_id: index for index, node_id in enumerate(order)}
        last_consumer_indexes: dict[str, int] = {}
        for edge in workflow.edges:
            target_index = order_indexes.get(edge.to_node_id)
            if target_index is not None:
                last_consumer_indexes[edge.from_node_id] = max(
                    last_consumer_indexes.get(edge.from_node_id, -1),
                    target_index,
                )
        skipped_node_ids: set[str] = set()
        workflow_error: str | None = None
        status = "completed"
        self._emit_event(context, {"runId": run_id, "workflowId": workflow.workflow_id, "kind": "run_started", "status": "running"})
        for node_index, node_id in enumerate(order):
            node = nodes_by_id[node_id]
            if stop_before_node_types and node.type in stop_before_node_types:
                break
            if not node.enabled:
                skipped_node_ids.add(node.node_id)
                skipped_time = datetime.now(UTC).isoformat()
                self._emit_event(
                    context,
                    {"runId": run_id, "workflowId": workflow.workflow_id, "nodeId": node.node_id, "nodeType": node.type, "kind": "node_skipped", "status": "skipped", "timestamp": skipped_time},
                )
                node_runs.append(
                    StrategyStudioWorkflowNodeRun(
                        nodeId=node.node_id,
                        nodeType=node.type,
                        status="skipped",
                        inputs={},
                        output=None,
                        metrics={"streamEvents": 1, "cacheHit": False, "skipReason": "node_disabled"},
                        startedAt=skipped_time,
                        finishedAt=skipped_time,
                    )
                )
                continue
            if node.node_id in runtime_precomputed_outputs:
                outputs[node.node_id] = runtime_precomputed_outputs[node.node_id]
                continue
            executor = self._executors[node.type]
            incoming_edges = edges_by_target.get(node.node_id, [])
            conditional_edges = [edge for edge in incoming_edges if edge.when is not None]
            active_edges: list[Any] = []
            active_conditional_edges = 0
            for edge in incoming_edges:
                if edge.from_node_id in skipped_node_ids:
                    continue
                if edge.when is not None:
                    if not _workflow_edge_condition_matches(outputs.get(edge.from_node_id), edge.when):
                        continue
                    active_conditional_edges += 1
                active_edges.append(edge)
            skip_reason: str | None = None
            if conditional_edges and active_conditional_edges == 0:
                skip_reason = "route_not_selected"
            else:
                definition = self._definitions[node.type]
                required_keys = set(definition.input_keys) - set(definition.optional_input_keys)
                incoming_by_key = {
                    key: [edge for edge in incoming_edges if edge.to_input_key == key]
                    for key in required_keys
                }
                active_keys = {edge.to_input_key for edge in active_edges}
                if any(edges and key not in active_keys for key, edges in incoming_by_key.items()):
                    skip_reason = "required_upstream_skipped"
            if skip_reason is not None:
                skipped_node_ids.add(node.node_id)
                skipped_time = datetime.now(UTC).isoformat()
                self._emit_event(
                    context,
                    {
                        "runId": run_id,
                        "workflowId": workflow.workflow_id,
                        "nodeId": node.node_id,
                        "nodeType": node.type,
                        "kind": "node_skipped",
                        "status": "skipped",
                        "timestamp": skipped_time,
                        "reason": skip_reason,
                    },
                )
                node_runs.append(
                    StrategyStudioWorkflowNodeRun(
                        nodeId=node.node_id,
                        nodeType=node.type,
                        status="skipped",
                        inputs={},
                        output=None,
                        metrics={"streamEvents": 1, "cacheHit": False, "skipReason": skip_reason},
                        startedAt=skipped_time,
                        finishedAt=skipped_time,
                    )
                )
                continue
            resolved_inputs: dict[str, Any] = {}
            for edge in active_edges:
                input_value = _json_path_get(outputs.get(edge.from_node_id), edge.from_path)
                input_alias = str(edge.to_input_alias or "").strip()
                if input_alias:
                    alias_key = f"{edge.to_input_key}ByAlias"
                    alias_values = resolved_inputs.setdefault(alias_key, {})
                    if isinstance(alias_values, dict):
                        alias_values[input_alias] = input_value
                    source_alias_key = f"{edge.to_input_key}SourceNodeByAlias"
                    source_alias_values = resolved_inputs.setdefault(source_alias_key, {})
                    if isinstance(source_alias_values, dict):
                        source_alias_values[input_alias] = edge.from_node_id
                if edge.to_input_key in resolved_inputs:
                    list_key = f"{edge.to_input_key}List"
                    if list_key not in resolved_inputs:
                        resolved_inputs[list_key] = [resolved_inputs[edge.to_input_key]]
                    resolved_inputs[list_key].append(input_value)
                resolved_inputs[edge.to_input_key] = input_value
            node_started_at = datetime.now(UTC)
            node_started_clock = perf_counter()
            cache_key = self._build_cache_key(node, resolved_inputs)
            cache_enabled = node.node_id not in feedback_nodes and self._is_cache_enabled(node)
            stream_events = 1
            self._emit_event(
                context,
                {"runId": run_id, "workflowId": workflow.workflow_id, "nodeId": node.node_id, "nodeType": node.type, "kind": "node_started", "status": "running", "timestamp": node_started_at.isoformat()},
            )
            try:
                cached = self._node_cache.get(cache_key) if cache_enabled and cache_key else None
                cache_hit = cached is not None
                if cache_hit:
                    output = cached["output"]
                    stream_events += 1
                    self._emit_event(
                        context,
                        {"runId": run_id, "workflowId": workflow.workflow_id, "nodeId": node.node_id, "nodeType": node.type, "kind": "node_cache_hit", "status": "running", "timestamp": datetime.now(UTC).isoformat()},
                    )
                else:
                    if node.type in self._framework_nodes and not trusted_internal_replay:
                        output = await self._framework_nodes[node.type].run(
                            self._build_node_context(
                                run_id=run_id,
                                node=node,
                                workflow=workflow,
                                resolved_inputs=resolved_inputs,
                                workflow_inputs=context.inputs,
                                variables=context.variables,
                            ),
                            resolved_inputs,
                        )
                    else:
                        output = await executor(node, resolved_inputs, context)
                    if cache_enabled and cache_key:
                        self._node_cache[cache_key] = {"output": output, "cachedAt": datetime.now(UTC).isoformat()}
                from .empty_feature_context import decorate_declared_context
                output = decorate_declared_context(output, node, resolved_inputs, context)
                outputs[node.node_id] = output
                finished_at = datetime.now(UTC)
                duration_ms = (finished_at - node_started_at).total_seconds() * 1000.0
                from ..historical_runtime.event_trace import record_node_performance
                record_node_performance(node.node_id, node.type, perf_counter() - node_started_clock)
                stream_events += 1
                metrics = {
                    "cacheEnabled": cache_enabled,
                    "cacheHit": cache_hit,
                    "streamEvents": stream_events,
                    "inputKeys": sorted(resolved_inputs.keys()),
                }
                if not trusted_internal_replay:
                    metrics["explain"] = self._build_explain_summary(output)
                self._emit_event(
                    context,
                    {"runId": run_id, "workflowId": workflow.workflow_id, "nodeId": node.node_id, "nodeType": node.type, "kind": "node_completed", "status": "completed", "timestamp": finished_at.isoformat(), "metrics": metrics},
                )
                node_runs.append(
                    StrategyStudioWorkflowNodeRun(
                        nodeId=node.node_id,
                        nodeType=node.type,
                        status="completed",
                        inputs={} if compact_internal_replay else resolved_inputs,
                        output=None if compact_internal_replay else output,
                        metrics=metrics,
                        startedAt=node_started_at.isoformat(),
                        finishedAt=finished_at.isoformat(),
                        durationMs=duration_ms,
                    )
                )
                if compact_internal_replay:
                    for completed_node_id in tuple(outputs):
                        if completed_node_id == output_node_id:
                            continue
                        if last_consumer_indexes.get(completed_node_id, node_index) <= node_index:
                            outputs.pop(completed_node_id, None)
            except Exception as exc:
                workflow_error = str(exc)
                status = "failed"
                finished_at = datetime.now(UTC)
                duration_ms = (finished_at - node_started_at).total_seconds() * 1000.0
                stream_events += 1
                self._emit_event(
                    context,
                    {"runId": run_id, "workflowId": workflow.workflow_id, "nodeId": node.node_id, "nodeType": node.type, "kind": "node_failed", "status": "failed", "timestamp": finished_at.isoformat(), "error": workflow_error},
                )
                node_runs.append(
                    StrategyStudioWorkflowNodeRun(
                        nodeId=node.node_id,
                        nodeType=node.type,
                        status="failed",
                        inputs={} if compact_internal_replay else resolved_inputs,
                        output=None,
                        metrics={"cacheEnabled": cache_enabled, "cacheHit": False, "streamEvents": stream_events},
                        error=workflow_error,
                        startedAt=node_started_at.isoformat(),
                        finishedAt=finished_at.isoformat(),
                        durationMs=duration_ms,
                    )
                )
                break

        self._emit_event(
            context,
            {
                "runId": run_id,
                "workflowId": workflow.workflow_id,
                "kind": "run_completed" if status == "completed" else "run_failed",
                "status": status,
                "timestamp": datetime.now(UTC).isoformat(),
                "error": workflow_error,
            },
        )
        if status == "completed" and computation_replay_states is not None:
            computation_replay_states.clear()
            computation_replay_states.update(runtime_variables["__nativeComputationReplayStates__"])
        return StrategyStudioWorkflowRunState(
            runId=run_id,
            workflowId=workflow.workflow_id,
            status=status,
            startedAt=started_at,
            finishedAt=datetime.now(UTC).isoformat(),
            outputNodeId=output_node_id,
            output=outputs.get(output_node_id) if output_node_id else None,
            nodeRuns=node_runs,
            validationIssues=issues,
            error=workflow_error,
        )

    def _emit_event(self, context: WorkflowExecutionContext, event: dict[str, Any]) -> None:
        if context.event_emitter is not None:
            context.event_emitter(event)

    def _is_cache_enabled(self, node: StrategyStudioWorkflowNode) -> bool:
        policy = node.config.get("cachePolicy")
        if isinstance(policy, Mapping):
            return _coerce_bool(policy.get("enabled"), default=False)
        return _coerce_bool(node.config.get("useCache"), default=False)

    def _build_cache_key(self, node: StrategyStudioWorkflowNode, inputs: Mapping[str, Any]) -> str | None:
        if not self._is_cache_enabled(node):
            return None
        payload = {
            "type": node.type,
            "config": node.config,
            "inputs": inputs,
        }
        digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        return f"{node.type}:{digest}"

    def _build_explain_summary(self, output: Any) -> dict[str, Any]:
        if isinstance(output, Mapping):
            signals = _extract_signal_rows(output)
            runtime_signals = _extract_runtime_signal_rows(output)
            data = output.get("data") if isinstance(output.get("data"), Mapping) else None
            latest_signal = (
                output.get("latestSignal")
                if isinstance(output.get("latestSignal"), Mapping)
                else (
                    output.get("data", {}).get("latestSignal")
                    if isinstance(output.get("data"), Mapping) and isinstance(output.get("data", {}).get("latestSignal"), Mapping)
                    else (signals[-1] if signals else None)
                )
            )
            summary = output.get("summary")
            decision = None
            guardrails: dict[str, Any] = {}
            if isinstance(data, Mapping):
                action = data.get("action")
                reason = data.get("reason")
                if action is not None or reason is not None:
                    decision = {
                        "action": action,
                        "reason": reason,
                        "symbol": data.get("symbol"),
                        "confidence": data.get("confidence"),
                        "entryPrice": data.get("entryPrice") or data.get("price"),
                        "timestamp": data.get("timestamp"),
                    }
                pre_entry_risk = data.get("preEntryRisk")
                guardrails = {
                    "preEntryRisk": dict(pre_entry_risk) if isinstance(pre_entry_risk, Mapping) else None,
                    "quantityMultiplier": data.get("quantityMultiplier"),
                    "effectiveQuantity": data.get("effectiveQuantity"),
                    "marketPrice": data.get("marketPrice"),
                }
            return {
                "shape": "object",
                "keys": sorted(str(key) for key in output.keys()),
                "signals": len(signals),
                "runtimeSignals": len(runtime_signals),
                "latestSignalAction": (
                    latest_signal.get("action")
                    if isinstance(latest_signal, Mapping)
                    else (decision or {}).get("action")
                ),
                "decision": decision,
                "summary": dict(summary) if isinstance(summary, Mapping) else None,
                "meta": dict(output.get("meta")) if isinstance(output.get("meta"), Mapping) else None,
                "stats": dict(output.get("stats")) if isinstance(output.get("stats"), Mapping) else None,
                "trace": dict(output.get("trace")) if isinstance(output.get("trace"), Mapping) else None,
                "guardrails": guardrails,
            }
        if isinstance(output, Sequence) and not isinstance(output, (str, bytes)):
            return {"shape": "array", "rows": len(output)}
        return {"shape": type(output).__name__}

    def _topological_order(self, workflow: StrategyStudioWorkflowDefinition) -> list[str] | None:
        indegree: dict[str, int] = {node.node_id: 0 for node in workflow.nodes}
        outgoing: dict[str, list[str]] = defaultdict(list)
        for edge in workflow.edges:
            if edge.from_node_id not in indegree or edge.to_node_id not in indegree:
                continue
            indegree[edge.to_node_id] += 1
            outgoing[edge.from_node_id].append(edge.to_node_id)
        queue: deque[str] = deque(node_id for node_id, count in indegree.items() if count == 0)
        ordered: list[str] = []
        while queue:
            node_id = queue.popleft()
            ordered.append(node_id)
            for target in outgoing.get(node_id, []):
                indegree[target] -= 1
                if indegree[target] == 0:
                    queue.append(target)
        if len(ordered) != len(indegree):
            return None
        return ordered

    async def _execute_market_bars(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        config = dict(node.config)
        if config.get("requireExplicitRuntimeInput") is True:
            # Opt-in source identity fence for generated multi-timeframe graphs.
            # Generic bars must never silently become a slower context source.
            runtime_bars = context.inputs.get(node.node_id)
            if not isinstance(runtime_bars, Mapping):
                raise RuntimeError(f"explicit_market_bars_binding_required:{node.node_id}")
            expected_symbol = _normalize_symbol(config.get("symbol"))
            expected_timeframe = normalize_workflow_timeframe_token(config.get("timeframe"))
            bound_symbol = _normalize_symbol(runtime_bars.get("symbol"))
            bound_timeframe = normalize_workflow_timeframe_token(runtime_bars.get("timeframe"))
            if (not expected_symbol or not expected_timeframe or bound_symbol != expected_symbol
                    or bound_timeframe != expected_timeframe):
                raise RuntimeError(f"explicit_market_bars_identity_mismatch:{node.node_id}")
            bound_rows = runtime_bars.get("bars")
            if not isinstance(bound_rows, Sequence) or isinstance(bound_rows, (str, bytes)):
                raise RuntimeError(f"explicit_market_bars_rows_required:{node.node_id}")
            for row in bound_rows:
                if not isinstance(row, Mapping):
                    raise RuntimeError(f"explicit_market_bars_row_invalid:{node.node_id}")
                if ((row.get("symbol") is not None and _normalize_symbol(row["symbol"]) != expected_symbol)
                        or (row.get("timeframe") is not None
                            and normalize_workflow_timeframe_token(row["timeframe"]) != expected_timeframe)
                        or any(row[key] is not True for key in ("is_closed", "isClosed") if key in row)):
                    raise RuntimeError(f"explicit_market_bars_row_identity_or_closed_mismatch:{node.node_id}")
                if config.get("requireCausalSourceClocks") is True:
                    from ..strategy_semantics.feature_frame import parse_utc_timestamp
                    for clock in ("availableAt", "revisionAvailableAt"):
                        if clock in row:
                            parse_utc_timestamp(row[clock], path=clock)
                if config.get("requireAvailabilityAtBarEnd") is True:
                    # Legacy numeric formulas expose bar-end availability. Do
                    # not feed them a late/unknown source clock and silently
                    # make a delayed higher-timeframe observation actionable.
                    from ..strategy_semantics.feature_frame import parse_utc_timestamp
                    try:
                        start_at = parse_utc_timestamp(row.get("timestamp") or row.get("start"), path="timestamp")
                        end_at = (parse_utc_timestamp(row["end"], path="end") if row.get("end") is not None
                                  else start_at + timedelta(seconds=_interval_seconds(expected_timeframe)))
                        if end_at <= start_at:
                            raise ValueError("invalid_bar_end")
                        for clock in ("availableAt", "revisionAvailableAt"):
                            if clock in row and parse_utc_timestamp(row[clock], path=clock) > end_at:
                                raise ValueError("late_source_clock")
                    except ValueError as exc:
                        raise RuntimeError(f"explicit_market_bars_availability_unsupported:{node.node_id}") from exc
        else:
            runtime_bars = context.inputs.get(node.node_id) or context.inputs.get("bars")
        runtime_payload = runtime_bars if isinstance(runtime_bars, Mapping) else None
        runtime_payload_bars = runtime_payload.get("bars") if runtime_payload is not None else None
        bars = (
            runtime_payload_bars
            if isinstance(runtime_payload_bars, Sequence) and not isinstance(runtime_payload_bars, (str, bytes))
            else runtime_bars
            if isinstance(runtime_bars, Sequence) and not isinstance(runtime_bars, (str, bytes))
            else config.get("bars")
        )
        symbol = _normalize_symbol(
            (runtime_payload or {}).get("symbol")
            or context.variables.get("symbol")
            or context.inputs.get("symbol")
            or config.get("symbol")
            or context.workflow.execution_profile.symbol
        )
        timeframe = (
            str(
                (runtime_payload or {}).get("timeframe")
                # The trigger timeframe describes what woke the workflow; it
                # must not replace an explicit timeframe on another market
                # bars node in a multi-timeframe graph.
                or config.get("timeframe")
                or context.variables.get("timeframe")
                or context.inputs.get("timeframe")
                or context.workflow.execution_profile.timeframe
                or ""
            )
            .strip()
        )
        configured_lookback = max(_coerce_int(config.get("lookbackBars"), default=500), 50)
        required_history = self._required_history_for_node(context.workflow, node.node_id)
        required_lookback = required_history.bar_warmup
        # ``lookbackBars`` is the total source history budget.  A downstream
        # node's warmup is a minimum requirement within that same history, not
        # an additional window to append to it.
        lookback_bars = max(configured_lookback, required_lookback)
        runtime_mode = str(
            context.variables.get("runtimeMode") or context.workflow.execution_profile.mode or ""
        ).strip().lower()
        event_timestamp = _parse_timestamp(context.variables.get("eventTimestamp"))
        end = (
            event_timestamp
            if runtime_mode == "realtime" and event_timestamp is not None
            else datetime.now(UTC)
        )
        interval_seconds = _interval_seconds(timeframe)
        timeframe = normalize_workflow_timeframe_token(timeframe)
        trigger_timeframe = normalize_workflow_timeframe_token(
            context.variables.get("triggerTimeframe")
        )
        node_timeframe = normalize_workflow_timeframe_token(timeframe)
        # A realtime multi-timeframe workflow is evaluated as-of the bar that
        # woke it. Only that source must be current at the trigger boundary;
        # higher/lower timeframe context intentionally retains its latest
        # closed bar until its own next close. Requiring all sources to be
        # current against wall-clock time deadlocks otherwise healthy
        # deployments around weekends, holidays, and slow recovery passes.
        require_realtime_current = runtime_mode == "realtime" and (
            trigger_timeframe is None
            or node_timeframe is None
            or node_timeframe == trigger_timeframe
        )
        inline_coverage = None
        normalized_bars: list[dict[str, Any]] = []
        if isinstance(bars, Sequence) and not isinstance(bars, (str, bytes)):
            normalized_bars = _sort_bars_chronologically([dict(item) for item in bars if isinstance(item, Mapping)])
            if not normalized_bars:
                # During causal multi-timeframe replay, an explicitly supplied
                # higher-timeframe subscription is legitimately empty until
                # its first bar has closed.  Preserve that absence so an ASOF
                # join can apply its missing-match policy instead of failing
                # the entire workflow on the first primary bar.
                if runtime_mode == "backtest" and runtime_payload is not None:
                    return {
                        "symbol": symbol,
                        "timeframe": timeframe,
                        "bars": [],
                        "source": "inline",
                        "requestedBars": configured_lookback,
                        "effectiveBars": 0,
                        "minimumRequiredBars": required_lookback,
                        "requiredHistory": required_history.as_dict(),
                    }
                raise RuntimeError("Inline bars input is empty.")
            if required_history.has_calendar_windows:
                # Trading's cache admission already uses this same live-row
                # contract. Rechecking with strict batch coverage here would
                # require impossible RTH buckets (for example Sunday 21:55)
                # and stop the entire workflow, including downstream exits.
                # Only explicitly realtime execution admits inactive features;
                # active windows and all research/batch checks remain strict.
                planner = HistoryCoveragePlanner()
                evaluate_coverage = (
                    planner.evaluate_live if runtime_mode == "realtime" else planner.evaluate
                )
                inline_coverage = evaluate_coverage(
                    tuple(normalized_bars),
                    required_history,
                )
            if runtime_mode == "backtest":
                for row in normalized_bars:
                    # Arrow can materialize an absent historical flag as null
                    # when another source partition supplies the column. Let
                    # the bar output apply its existing historical default.
                    unconfirmed = False
                    for name in ("is_closed", "isClosed", "closed"):
                        if name not in row:
                            continue
                        if row[name] is None:
                            del row[name]
                        elif row[name] is not True:
                            unconfirmed = True
                    if unconfirmed:
                        # The legacy indicator frame sets its own is_closed.
                        # Preserve the explicit source rejection through it.
                        row["isClosed"] = False
                return {
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "bars": normalized_bars,
                    "source": "inline",
                    "requestedBars": configured_lookback,
                    "effectiveBars": len(normalized_bars),
                    "minimumRequiredBars": required_lookback,
                    "requiredHistory": required_history.as_dict(),
                }
            inline_current = True
            if require_realtime_current:
                inline_current = _bars_are_current_for_realtime(
                    normalized_bars,
                    symbol=symbol,
                    timeframe=timeframe,
                    interval_seconds=interval_seconds,
                    now=end,
                )
            if (
                inline_current
                and len(normalized_bars) >= lookback_bars
                and (inline_coverage is None or inline_coverage.ready)
            ):
                selected_bars = normalized_bars if required_history.has_calendar_windows else normalized_bars[-lookback_bars:]
                return {
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "bars": selected_bars,
                    "source": "inline",
                    "requestedBars": configured_lookback,
                    "effectiveBars": len(selected_bars),
                    "minimumRequiredBars": required_lookback,
                    "requiredHistory": required_history.as_dict(),
                }
        prefer_local_threshold = max(_coerce_int(config.get("preferLocalAboveBars"), default=600), 1)
        requested_window_seconds = self._resolve_history_window_seconds(
            workflow=context.workflow,
            node=node,
            symbol=symbol,
            timeframe=timeframe,
            lookback_bars=lookback_bars,
            interval_seconds=interval_seconds,
        )
        if required_history.has_calendar_windows:
            calendar_start = HistoryCoveragePlanner.conservative_start(
                end,
                required_history,
                bar_interval_seconds=interval_seconds,
            )
            requested_window_seconds = max(
                requested_window_seconds,
                int((end - calendar_start).total_seconds()),
            )
        start = datetime.fromtimestamp(end.timestamp() - requested_window_seconds, UTC)

        # Live runners must be fed from their startup-warmed, incrementally
        # maintained cache. A cache miss is a startup/runtime readiness error;
        # synchronously querying historical data here would block every bar
        # trigger and can repeatedly hit the broker for the same window.
        if runtime_mode == "realtime":
            coverage = inline_coverage
            coverage_suffix = (
                f", coverage={coverage.as_dict()}"
                if coverage is not None and not coverage.ready
                else ""
            )
            available = len(normalized_bars)
            raise RuntimeError(
                "history_cache_not_ready: Realtime market bars must be loaded from the "
                f"startup Redis cache; required {lookback_bars}, got {available}"
                f"{coverage_suffix}."
            )

        # Small windows use the market-data API only when a service endpoint is available.
        # Cloud Studio can run from mounted local cache data without depending on that service.
        if lookback_bars < prefer_local_threshold and self._market_data_api_available():
            api_result = await self._load_bars_from_api(
                symbol=symbol,
                timeframe=timeframe,
                start=start,
                end=end,
            )
            api_result = _sort_bars_chronologically(api_result)
            api_current = not require_realtime_current or _bars_are_current_for_realtime(
                api_result,
                symbol=symbol,
                timeframe=timeframe,
                interval_seconds=interval_seconds,
                now=end,
            )
            if api_current and len(api_result) >= lookback_bars and self._history_rows_ready(api_result, required_history):
                selected_bars = api_result if required_history.has_calendar_windows else api_result[-lookback_bars:]
                return {
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "bars": selected_bars,
                    "source": "market_data_service",
                    "requestedBars": configured_lookback,
                    "effectiveBars": len(selected_bars),
                    "minimumRequiredBars": required_lookback,
                    "requiredHistory": required_history.as_dict(),
                }

        local_result = await self._load_bars_from_local_cache(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            use_latest_cached_history=runtime_mode in {"", "research"},
        )
        local_result = _sort_bars_chronologically(local_result)
        local_current = not require_realtime_current or _bars_are_current_for_realtime(
            local_result,
            symbol=symbol,
            timeframe=timeframe,
            interval_seconds=interval_seconds,
            now=end,
        )
        if local_current and len(local_result) >= lookback_bars and self._history_rows_ready(local_result, required_history):
            selected_bars = local_result if required_history.has_calendar_windows else local_result[-lookback_bars:]
            return {
                "symbol": symbol,
                "timeframe": timeframe,
                "bars": selected_bars,
                "source": "local_parquet",
                "requestedBars": configured_lookback,
                "effectiveBars": len(selected_bars),
                "minimumRequiredBars": required_lookback,
                "requiredHistory": required_history.as_dict(),
            }

        if not self._market_data_api_available():
            if inline_coverage is not None and not inline_coverage.ready:
                raise RuntimeError(
                    "history_coverage_insufficient: Inline market bars do not satisfy the typed "
                    f"history requirement; coverage={inline_coverage.as_dict()}."
                )
            raise RuntimeError("Local market data cache was insufficient and market data service is not configured.")
        api_result = await self._load_required_bars_from_api(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            required_lookback=lookback_bars,
            interval_seconds=interval_seconds,
            required_history=required_history,
            source="ib",
        )
        api_result = _sort_bars_chronologically(api_result)
        api_current = not require_realtime_current or _bars_are_current_for_realtime(
            api_result,
            symbol=symbol,
            timeframe=timeframe,
            interval_seconds=interval_seconds,
            now=end,
        )
        coverage = HistoryCoveragePlanner().evaluate(api_result, required_history) if api_result else None
        if len(api_result) < lookback_bars or not api_current or (coverage is not None and not coverage.ready):
            coverage_suffix = (
                f", coverage={coverage.as_dict()}" if coverage is not None and not coverage.ready else ""
            )
            raise RuntimeError(
                "history_coverage_insufficient: Market bars are insufficient for workflow execution: "
                f"required {lookback_bars} "
                f"(configured {configured_lookback}, downstream minimum {required_lookback}), "
                f"got {len(api_result)}{coverage_suffix}."
            )
        selected_bars = api_result if required_history.has_calendar_windows else api_result[-lookback_bars:]
        return {
            "symbol": symbol,
            "timeframe": timeframe,
            "bars": selected_bars,
            "source": "market_data_service",
            "requestedBars": configured_lookback,
            "effectiveBars": len(selected_bars),
            "minimumRequiredBars": required_lookback,
            "requiredHistory": required_history.as_dict(),
        }

    def _build_market_bars_output(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        symbol = payload.get("symbol")
        raw_timeframe = payload.get("timeframe")
        interval_seconds = _interval_seconds(str(raw_timeframe or ""))
        timeframe = normalize_workflow_timeframe_token(raw_timeframe)
        bars = _sort_bars_chronologically(
            [
                {
                    **dict(item),
                    **({"symbol": symbol} if symbol and not item.get("symbol") else {}),
                    **({"timeframe": timeframe} if timeframe and not item.get("timeframe") else {}),
                    **(
                        {"end": end_at.astimezone(UTC).isoformat()}
                        if not item.get("end")
                        and (
                            start_at := _parse_timestamp(
                                item.get("timestamp") or item.get("time") or item.get("start")
                            )
                        )
                        and (end_at := start_at + timedelta(seconds=interval_seconds))
                        else {}
                    ),
                    **({"is_closed": True} if "is_closed" not in item and "isClosed" not in item else {}),
                }
                for item in payload.get("bars", [])
                if isinstance(item, Mapping)
            ]
        )
        return {
            "type": "market_bars",
            "data": {
                "symbol": symbol,
                "timeframe": timeframe,
                "bars": bars,
            },
            "meta": {
                "source": payload.get("source"),
                "requestedBars": payload.get("requestedBars"),
                "effectiveBars": payload.get("effectiveBars"),
                "requiredHistory": payload.get("requiredHistory"),
            },
            "trace": {},
            "artifacts": {},
            "stats": {"rows": len(bars)},
            "bars": bars,
            "symbol": symbol,
            "timeframe": timeframe,
            "source": payload.get("source"),
        }

    async def _execute_input_market_bars(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        payload = await self._execute_market_bars(node, inputs, context)
        return self._build_market_bars_output(payload)

    def _resolve_history_window_seconds(
        self,
        *,
        workflow: StrategyStudioWorkflowDefinition,
        node: StrategyStudioWorkflowNode,
        symbol: str | None,
        timeframe: str,
        lookback_bars: int,
        interval_seconds: int,
    ) -> int:
        config = dict(node.config)
        explicit_window = _duration_seconds(
            config.get("historyLookback") or config.get("duration")
        )
        if explicit_window:
            return max(
                explicit_window,
                _history_window_seconds_for_bars(lookback_bars, interval_seconds),
            )
        for target in workflow.execution_profile.subscription_targets:
            if target.stream != "bars":
                continue
            if symbol and str(target.symbol).strip().upper() != symbol:
                continue
            target_timeframe = str(target.timeframe or "").strip()
            if target_timeframe and target_timeframe != timeframe:
                continue
            target_window = _duration_seconds(target.history_lookback)
            if target_window:
                return max(
                    target_window,
                    _history_window_seconds_for_bars(lookback_bars, interval_seconds),
                )
        workflow_window = _duration_seconds(workflow.execution_profile.duration)
        if workflow_window:
            return max(
                workflow_window,
                _history_window_seconds_for_bars(lookback_bars, interval_seconds),
            )
        return _history_window_seconds_for_bars(lookback_bars, interval_seconds)

    async def _execute_source_market_bars(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        payload = await self._execute_market_bars(node, inputs, context)
        return self._build_market_bars_output(payload)

    async def _execute_market_quote(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        config = dict(node.config)
        snapshot = context.inputs.get(node.node_id) or context.inputs.get("quote") or config.get("quote") or {}
        if not isinstance(snapshot, Mapping):
            snapshot = {}
        symbol = _normalize_symbol(
            snapshot.get("symbol")
            or context.variables.get("symbol")
            or config.get("symbol")
            or context.workflow.execution_profile.symbol
        )
        last_price = _coerce_float(snapshot.get("last") or snapshot.get("price") or snapshot.get("markPrice")) or 0.0
        return {
            "type": "market_snapshot",
            "data": {
                "symbol": symbol,
                "price": last_price,
                "bid": _coerce_float(snapshot.get("bid")) or last_price,
                "ask": _coerce_float(snapshot.get("ask")) or last_price,
                "timestamp": _timestamp_to_iso(snapshot.get("timestamp")) or datetime.now(UTC).isoformat(),
            },
            "meta": {"snapshotType": "quote"},
            "trace": {},
            "artifacts": {},
            "stats": {"fields": 4},
        }

    async def _execute_option_chain(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        config = dict(node.config)
        snapshot = context.inputs.get(node.node_id) or context.inputs.get("optionChain") or config.get("optionChain") or {}
        contracts = snapshot.get("contracts") if isinstance(snapshot, Mapping) else None
        rows = [dict(item) for item in contracts if isinstance(item, Mapping)] if isinstance(contracts, Sequence) and not isinstance(contracts, (str, bytes)) else []
        return {
            "type": "market_snapshot",
            "data": {
                "symbol": _normalize_symbol(
                    (snapshot.get("symbol") if isinstance(snapshot, Mapping) else None)
                    or context.variables.get("symbol")
                    or config.get("symbol")
                    or context.workflow.execution_profile.symbol
                ),
                "contracts": rows,
            },
            "meta": {"snapshotType": "option_chain"},
            "trace": {},
            "artifacts": {},
            "stats": {"contracts": len(rows)},
        }

    async def _execute_u5_structural_unavailable(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        del context
        raise RuntimeError(
            f"{node.type} is a U5 structural contract only; runtime execution is unavailable"
        )

    async def _execute_realtime_subscription(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        config = dict(node.config)
        snapshot = context.inputs.get(node.node_id) or context.inputs.get("realtime") or config.get("snapshot") or {}
        if not isinstance(snapshot, Mapping):
            snapshot = {}
        symbol = _normalize_symbol(
            snapshot.get("symbol")
            or context.variables.get("symbol")
            or config.get("symbol")
            or context.workflow.execution_profile.symbol
        )
        price = _coerce_float(snapshot.get("price") or snapshot.get("last") or snapshot.get("markPrice")) or 0.0
        return {
            "type": "market_snapshot",
            "data": {
                "symbol": symbol,
                "price": price,
                "timestamp": _timestamp_to_iso(snapshot.get("timestamp")) or datetime.now(UTC).isoformat(),
                "stream": str(config.get("stream") or "market_realtime"),
            },
            "meta": {"snapshotType": "realtime"},
            "trace": {"runtimeMode": context.workflow.execution_profile.mode},
            "artifacts": {},
            "stats": {"streaming": False},
        }

    async def _execute_news_fetch(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        config = dict(node.config)
        raw_items = context.inputs.get(node.node_id) or context.inputs.get("news") or config.get("items") or []
        items = [dict(item) for item in raw_items if isinstance(item, Mapping)] if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes)) else []
        return {
            "type": "content_bundle",
            "data": {
                "items": items,
                "symbol": _normalize_symbol(context.variables.get("symbol") or config.get("symbol") or context.workflow.execution_profile.symbol),
            },
            "meta": {"contentType": "news"},
            "trace": {},
            "artifacts": {},
            "stats": {"items": len(items)},
        }

    async def _execute_news_sentiment(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        content = inputs.get("content")
        items = []
        if isinstance(content, Mapping):
            raw_items = content.get("data", {}).get("items") if isinstance(content.get("data"), Mapping) else content.get("items")
            if isinstance(raw_items, Sequence) and not isinstance(raw_items, (str, bytes)):
                items = [dict(item) for item in raw_items if isinstance(item, Mapping)]
        positive_tokens = {"beat", "bullish", "surge", "growth", "upgrade", "strong"}
        negative_tokens = {"miss", "bearish", "drop", "downgrade", "weak", "selloff"}
        score = 0
        for item in items:
            text = f"{item.get('title', '')} {item.get('summary', '')}".lower()
            score += sum(1 for token in positive_tokens if token in text)
            score -= sum(1 for token in negative_tokens if token in text)
        sentiment = "positive" if score > 0 else ("negative" if score < 0 else "neutral")
        return {
            "type": "analysis_result",
            "data": {"sentiment": sentiment, "score": score, "items": len(items)},
            "meta": {"model": "rules"},
            "trace": {"reasons": [f"news_items={len(items)}", f"score={score}"]},
            "artifacts": {},
            "stats": {"items": len(items)},
        }

    async def _execute_market_regime(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        bars_payload = inputs.get("bars")
        rows = self._extract_bars_rows(bars_payload)
        closes = [_coerce_float(item.get("close")) for item in rows]
        valid_closes = [item for item in closes if item is not None]
        trend = 0.0
        if len(valid_closes) >= 20:
            trend = float(valid_closes[-1]) - float(valid_closes[-20])
        content = inputs.get("content")
        sentiment_score = 0
        if isinstance(content, Mapping):
            data = content.get("data")
            if isinstance(data, Mapping):
                sentiment_score = _coerce_int(data.get("score"), default=0)
        regime = "bullish" if trend > 0 and sentiment_score >= 0 else ("bearish" if trend < 0 and sentiment_score <= 0 else "neutral")
        return {
            "type": "analysis_result",
            "data": {"regime": regime, "trendDelta": trend, "sentimentScore": sentiment_score},
            "meta": {"source": "bars+content"},
            "trace": {"reasons": [f"trend_delta={trend}", f"sentiment_score={sentiment_score}"]},
            "artifacts": {},
            "stats": {"bars": len(rows)},
        }

    async def _execute_indicator_pack(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        bars_payload = inputs.get("bars")
        rows = self._extract_bars_rows(bars_payload)
        if not rows:
            if str(context.variables.get("runtimeMode") or "").strip().lower() == "backtest" and "bars" in inputs:
                from .empty_feature_context import empty_computation_frame
                return empty_computation_frame(node, context, compile_runtime_computation_plan(node.config))
            raise RuntimeError("Indicator pack requires market_bars input.")
        try:
            plan = compile_runtime_computation_plan(node.config)
            if any(item.kernel is not None and item.kernel.catalog_metadata().get("inputOrderPolicy") == "preserve_event_stream" for item in plan.computations):
                # Causal event kernels must observe duplicates and unresolved
                # disorder themselves; sorting silently changes the event stream
                # and breaks alignment with externally supplied signal masks.
                rows = self._extract_bars_rows(bars_payload, preserve_event_order=True)
            states = context.variables.get("__nativeComputationReplayStates__")
            replay_state = states.setdefault(node.node_id, {}) if states is not None else None
            replay_context_rows = len(replay_state.get("previous_rows", [])) if replay_state is not None else 0
            result = ComputationExecutor().execute(
                plan,
                rows,
                variables={
                    **dict(context.variables),
                    "__executionTraceNodeId__": node.node_id,
                    "symbol": context.variables.get("symbol") or context.workflow.execution_profile.symbol,
                    "timeframe": context.variables.get("timeframe") or context.workflow.execution_profile.timeframe,
                },
                node_config=node.config,
                replay_state=replay_state,
                allow_context_only=bool(context.variables.get("__statefulIncrementalReplay__")),
            )
        except ComputationConfigError as exc:
            location = f" at `{exc.path}`" if exc.path else ""
            raise RuntimeError(f"{exc.code}{location}: {exc}") from exc
        if result.source_rows is not None:
            rows = list(result.source_rows)
        feature_rows = [dict(row) for row in result.feature_rows]
        if context.variables.get("__nativeReplayFreshRows__"):
            if replay_state is None:
                raise ValueError("bounded_feature_graph_requires_computation_checkpoints")
            feature_rows = feature_rows[replay_context_rows:]
            rows = rows[replay_context_rows:]
        latest = dict(feature_rows[-1]) if feature_rows else {}
        return {
            "type": "feature_set",
            "data": {
                "latest": latest,
                "rows": len(rows),
                "symbol": rows[-1].get("symbol"),
                "featureRows": feature_rows,
            },
            "meta": {
                "incrementalReplayContextRows": 0 if context.variables.get("__nativeReplayFreshRows__") else replay_context_rows,
                "incrementalReplayRetainedRows": len(replay_state.get("previous_rows", [])) if replay_state is not None else 0,
                "featureNames": sorted(latest),
                "indicatorConfig": dict(node.config),
                "computationPlan": {
                    "sourceVersion": plan.source_version,
                    "requiredHistory": plan.required_history.as_dict(),
                    "fingerprint": plan.fingerprint,
                    "catalogFingerprint": plan.catalog_fingerprint,
                    "implementations": [
                        f"{item.implementation_name}@{item.implementation_version}"
                        for item in plan.computations
                    ],
                },
            },
            "trace": {},
            "artifacts": {"bars": rows},
            "stats": {"rows": len(rows)},
        }

    async def _execute_feature_row_merge(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        raw_frames = inputs.get("featuresByAlias")
        if not isinstance(raw_frames, Mapping) or len(raw_frames) < 2:
            raise RuntimeError(
                "row_merge_inputs_incomplete: feature.row_merge requires at least two feature sets with stable toInputAlias values."
            )
        try:
            plan = compile_row_merge_config(node.config)
            frames = {
                str(alias): self._extract_feature_rows(payload)
                for alias, payload in raw_frames.items()
            }
            if (str(context.variables.get('runtimeMode') or '').lower() == 'backtest'
                    and all(not rows for rows in frames.values())
                    and all(isinstance((payload.get('meta') or {}).get('emptyContextSchema'), Mapping)
                            for payload in raw_frames.values() if isinstance(payload, Mapping))
                    and all(isinstance(payload, Mapping) for payload in raw_frames.values())):
                # Keep the original alias/shape admission even with zero rows.
                declared_aliases = {item.alias for item in plan.inputs}
                if set(frames) != declared_aliases:
                    missing, unexpected = sorted(declared_aliases - set(frames)), sorted(set(frames) - declared_aliases)
                    raise RowMergeError('row_merge_inputs_incomplete',
                        f'Connected aliases do not match config; missing={missing}, unexpected={unexpected}.')
                for item in plan.inputs:
                    declared = raw_frames[item.alias]['meta']['emptyContextSchema']['fields']
                    if any(field.source not in declared for field in item.fields):
                        raise RowMergeError('row_merge_projection_field_missing', 'Empty input schema lacks a selected field.')
                from types import SimpleNamespace
                from .empty_feature_context import empty_computation_frame
                fields = [*plan.join_keys, *(field.target for item in plan.inputs for field in item.fields)]
                return empty_computation_frame(node, context, SimpleNamespace(output_aliases=fields), base_fields=False)
            # Execution feedback has exactly one verified current-decision row.
            # Stateful feature sources may prepend explicitly marked old context
            # for crossovers. Drop only that proven older prefix at this narrow
            # boundary; the shared merge kernel keeps its strict row alignment.
            nodes = {item.node_id: item for item in context.workflow.nodes}
            feedback_aliases = frozenset(
                str(edge.to_input_alias) for edge in context.workflow.edges
                if edge.to_node_id == node.node_id and edge.to_input_key == "features"
                and edge.to_input_alias and edge.from_node_id in nodes
                and nodes[edge.from_node_id].type == "source.execution_feedback"
            )
            if feedback_aliases:
                frames = project_execution_feedback_merge_frames(
                    frames, raw_frames, feedback_aliases=feedback_aliases,
                    snapshot=context.inputs.get(EXECUTION_FEEDBACK_INPUT_KEY),
                )
            ordered_context_rows = None
            if context.variables.get('__orderedMtfCheckpointReplay__') and not feedback_aliases:
                from .ordered_mtf_replay import align_replay_merge_frames
                frames, ordered_context_rows = align_replay_merge_frames(frames, raw_frames)
            rows = merge_row_aligned_features(frames, plan=plan)
            if ordered_context_rows is not None:
                # Projection may omit barIndex, but receipts still refer to the
                # original source ordinal rather than the page-local index.
                primary_ordinals = {row.get('timestamp'):row.get('barIndex')
                    for row in frames[plan.primary_input_alias]}
                for row in rows:
                    ordinal = primary_ordinals.get(row.get('timestamp'))
                    if type(ordinal) is int and 'barIndex' not in row:
                        row['barIndex'] = ordinal
        except RowMergeError as exc:
            location = f" at `{exc.path}`" if exc.path else ""
            raise RuntimeError(f"{exc.code}{location}: {exc}") from exc
        latest = dict(rows[-1]) if rows else {}
        field_schemas: dict[str, dict[str, Any]] = {}
        for field_name in sorted(latest):
            values = [row.get(field_name) for row in rows]
            present = [value for value in values if value is not None]
            value_types = {
                "boolean" if isinstance(value, bool)
                else "integer" if isinstance(value, int)
                else "number" if isinstance(value, (float, Decimal))
                else "string" if isinstance(value, str)
                else "array" if isinstance(value, Sequence) and not isinstance(value, (str, bytes))
                else "object" if isinstance(value, Mapping)
                else type(value).__name__
                for value in present
            }
            field_schemas[field_name] = {
                "dataType": next(iter(value_types)) if len(value_types) == 1 else ("mixed" if value_types else "unknown"),
                "nullable": len(present) != len(values),
            }
        primary_payload = raw_frames.get(plan.primary_input_alias)
        primary_meta = (
            primary_payload.get("meta")
            if isinstance(primary_payload, Mapping) and isinstance(primary_payload.get("meta"), Mapping)
            else {}
        )
        return {
            "type": "feature_set",
            "data": {
                "latest": latest,
                "rows": len(rows),
                "symbol": latest.get("symbol"),
                "featureRows": rows,
            },
            "meta": {
                "featureNames": sorted(latest),
                "fieldOrigins": plan.field_origins,
                "fieldSchemas": field_schemas,
                "inputAliases": [item.alias for item in plan.inputs],
                "primaryInputAlias": plan.primary_input_alias,
                "joinKeys": list(plan.join_keys),
                "clock": dict(primary_meta.get("clock") or {}) if isinstance(primary_meta, Mapping) else {},
                "rowMergeVersion": "row_merge.v1",
                **({"incrementalReplayContextRows": 0} if feedback_aliases else
                   {"incrementalReplayContextRows": ordered_context_rows} if ordered_context_rows is not None else {}),
            },
            "trace": {},
            "artifacts": {},
            "stats": {"rows": len(rows), "inputFrames": len(frames)},
        }

    async def _execute_feature_computation_transform(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        rows = self._extract_feature_rows(inputs.get("features"))
        if not rows:
            features = inputs.get('features')
            if (str(context.variables.get('runtimeMode') or '').lower() == 'backtest'
                    and isinstance(features, Mapping)
                    and isinstance((features.get('meta') or {}).get('emptyContextSchema'), Mapping)):
                from .empty_feature_context import empty_computation_frame
                return empty_computation_frame(node, context, compile_runtime_computation_plan(node.config), features)
            raise RuntimeError("feature.computation_transform requires non-empty feature rows.")
        features = inputs.get("features")
        meta = features.get("meta", {}) if isinstance(features, Mapping) else {}
        raw_context_rows = meta.get("incrementalReplayContextRows", 0) if isinstance(meta, Mapping) else 0
        if type(raw_context_rows) is not int or not 0 <= raw_context_rows <= len(rows):
            raise ValueError("computation_replay_context_metadata_invalid")
        states = context.variables.get("__nativeComputationReplayStates__")
        replay_state = states.setdefault(node.node_id, {}) if states is not None else None
        output_context_rows = raw_context_rows
        try:
            plan = compile_runtime_computation_plan(node.config)
            incremental = bool(context.variables.get("__statefulIncrementalReplay__"))
            needs_history = any(item.kind == "indicator" or item.required_history.bar_warmup
                                or item.required_history.has_calendar_windows for item in plan.computations)
            if replay_state is None and needs_history and (incremental or raw_context_rows):
                # A two-row suffix cannot seed an EMA, even if its envelope is valid.
                raise ValueError("computation_incremental_checkpoint_required")
            if replay_state is not None:
                from .computation_replay import replay_timestamp
                output_context_rows = len(replay_state.get("previous_rows", []))
                if incremental or raw_context_rows:
                    last_time = replay_state.get("last_time")
                    carried = rows[:raw_context_rows]
                    prior = replay_state.get("previous_source_rows", [])
                    if carried:
                        # An upstream node can retain a longer suffix than this
                        # transform needs. Verify the overlapping rows and drop
                        # the unused prefix before handing it to the executor.
                        overlap = min(len(carried), len(prior))
                        if not overlap or carried[-overlap:] != prior[-overlap:]:
                            raise ValueError("computation_replay_context_mismatch")
                        if len(carried) > overlap:
                            times = [replay_timestamp(row) for row in carried]
                            if any(left >= right for left, right in zip(times, times[1:])):
                                raise ValueError("computation_replay_source_order_invalid")
                            rows = rows[len(carried) - overlap:]
                            raw_context_rows = overlap
                    if last_time is not None and any(replay_timestamp(row) <= last_time
                                                     for row in rows[raw_context_rows:]):
                        raise ValueError("computation_replay_unmarked_duplicate")
            result = ComputationExecutor().execute(
                plan,
                rows,
                variables={
                    **dict(context.variables),
                    "__executionTraceNodeId__": node.node_id,
                    "symbol": context.variables.get("symbol") or context.workflow.execution_profile.symbol,
                    "timeframe": context.variables.get("timeframe") or context.workflow.execution_profile.timeframe,
                },
                node_config=node.config,
                replay_state=replay_state,
                allow_context_only=bool(raw_context_rows == len(rows)),
            )
        except ComputationConfigError as exc:
            location = f" at `{exc.path}`" if exc.path else ""
            raise RuntimeError(f"{exc.code}{location}: {exc}") from exc
        feature_rows = [dict(row) for row in result.feature_rows]
        if context.variables.get("__nativeReplayFreshRows__"):
            if replay_state is None:
                raise ValueError("bounded_feature_graph_requires_computation_checkpoints")
            feature_rows = feature_rows[output_context_rows:]
            output_context_rows = 0
        latest = dict(feature_rows[-1]) if feature_rows else {}
        return {
            "type": "feature_set",
            "data": {
                "latest": latest,
                "rows": len(feature_rows),
                "symbol": latest.get("symbol"),
                "featureRows": feature_rows,
            },
            "meta": {
                "featureNames": sorted(latest),
                "incrementalReplayContextRows": output_context_rows,
                "incrementalReplayRetainedRows": len(replay_state.get("previous_rows", [])) if replay_state is not None else 0,
                "preservedInputFields": sorted(set(rows[-1]) if rows else set()),
                "computationPlan": {
                    "sourceVersion": plan.source_version,
                    "requiredHistory": plan.required_history.as_dict(),
                    "fingerprint": plan.fingerprint,
                    "catalogFingerprint": plan.catalog_fingerprint,
                    "implementations": [
                        f"{item.implementation_name}@{item.implementation_version}"
                        for item in plan.computations
                    ],
                },
            },
            "trace": {},
            "artifacts": {},
            "stats": {"rows": len(feature_rows)},
        }

    async def _execute_symbol_ranker(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        features = inputs.get("features")
        analysis = inputs.get("analysis")
        latest = {}
        if isinstance(features, Mapping):
            data = features.get("data")
            if isinstance(data, Mapping):
                latest = dict(data.get("latest") or {})
        regime_bonus = 0.0
        if isinstance(analysis, Mapping):
            data = analysis.get("data")
            if isinstance(data, Mapping):
                regime_bonus = 1.0 if data.get("regime") == "bullish" else (-1.0 if data.get("regime") == "bearish" else 0.0)
        score = (_coerce_float(latest.get("rsi")) or 50.0) + regime_bonus * 10.0 + (_coerce_float(latest.get("adx")) or 0.0)
        symbol = latest.get("symbol") or node.config.get("symbol") or "UNKNOWN"
        return {
            "type": "selection_result",
            "data": {"candidates": [{"symbol": symbol, "score": score, "reason": "feature+analysis ranker"}]},
            "meta": {},
            "trace": {},
            "artifacts": {},
            "stats": {"candidates": 1},
        }

    async def _execute_feature_volume_profile(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        anchor_rows = self._extract_bars_rows(inputs.get("anchorBars"))
        if not anchor_rows:
            if str(context.variables.get("runtimeMode") or "").strip().lower() == "backtest" and "anchorBars" in inputs:
                return {
                    "type": "feature_set",
                    "data": {"latest": {}, "rows": 0, "symbol": None, "featureRows": []},
                    "meta": {"featureNames": [], "volumeProfileVersion": "volume_profile.v1"},
                    "trace": {"reasons": ["awaiting_first_closed_anchor_bar"]},
                    "artifacts": {"bars": []},
                    "stats": {"rows": 0},
                }
            raise RuntimeError("Volume Profile requires anchorBars input.")
        distribution_rows = (
            self._extract_bars_rows(inputs.get("distributionBars"))
            if "distributionBars" in inputs
            else None
        )
        try:
            spec = compile_volume_profile_config(node.config)
            evaluation = evaluate_volume_profile(anchor_rows, distribution_rows, spec)
        except PriceDistributionError as exc:
            location = f" at `{exc.path}`" if exc.path else ""
            raise RuntimeError(f"{exc.code}{location}: {exc}") from exc
        feature_rows = [dict(row) for row in evaluation.feature_rows]
        latest = dict(feature_rows[-1]) if feature_rows else {}
        artifacts = {"bars": anchor_rows}
        if evaluation.artifact:
            artifacts.update(evaluation.artifact)
        return {
            "type": "feature_set",
            "data": {
                "latest": latest,
                "rows": len(feature_rows),
                "symbol": latest.get("symbol"),
                "featureRows": feature_rows,
            },
            "meta": {
                "featureNames": [*spec.outputs, "profileReady", "profileQuality", "profileObservationCount", "distributionCoverageRatio"],
                "volumeProfileVersion": "volume_profile.v1",
                "requiredHistory": {
                    "anchorBars": evaluation.required_anchor_bars,
                    "distributionBars": evaluation.required_distribution_bars,
                },
            },
            "trace": {},
            "artifacts": artifacts,
            "stats": {
                "rows": len(feature_rows),
                "readyRows": sum(bool(row.get("profileReady")) for row in feature_rows),
            },
        }

    async def _execute_ml_signal_score(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        """Project a host-verified inference receipt into a standard decision.

        Model execution deliberately does not happen in the workflow engine.
        The owning runtime must call the isolated inference container, validate
        its signed package identity, and inject the resulting receipt through
        the reserved variable below. Missing or malformed receipts fail closed.
        """

        if node.config.get("version") == "ml_signal_score.v2":
            return self._project_standard_ml_signal(node, inputs, context)
        if (
            node.config.get("version") != "ml_signal_score.v1"
            or node.config.get("decisionContract") != "SIGNAL_SCORE"
        ):
            raise RuntimeError("ML Signal Score node configuration is invalid.")
        receipt = context.variables.get("__mlSignalScoreDecision__")
        if not isinstance(receipt, Mapping):
            raise RuntimeError("ML Signal Score requires a verified inference receipt.")
        if (
            receipt.get("schemaVersion") != "ml-decision.v1"
            or receipt.get("decisionContract") != "SIGNAL_SCORE"
            or not str(receipt.get("packageHash") or "").strip()
            or not str(receipt.get("modelStrategyId") or "").strip()
        ):
            raise RuntimeError("ML Signal Score inference receipt identity is invalid.")
        decision = str(receipt.get("decision") or "").strip().upper()
        if decision not in {"BUY", "SELL", "NO_SCORE"}:
            raise RuntimeError("ML Signal Score inference action is invalid.")
        score = _coerce_float(receipt.get("score"))
        if score is None or not 0 <= score <= 1:
            raise RuntimeError("ML Signal Score inference score is invalid.")
        bars = self._extract_bars_rows(inputs.get("bars"))
        if not bars:
            raise RuntimeError("ML Signal Score requires a closed market-bar window.")
        latest = dict(bars[-1])
        symbol = _normalize_symbol(
            latest.get("symbol")
            or context.variables.get("symbol")
            or node.config.get("symbol")
            or context.workflow.execution_profile.symbol
        )
        timestamp = _timestamp_to_iso(
            latest.get("end") or latest.get("timestamp") or latest.get("time")
        )
        if not symbol or timestamp is None:
            raise RuntimeError("ML Signal Score bar identity is invalid.")
        action = "HOLD" if decision == "NO_SCORE" else decision
        confidence = score if decision == "BUY" else 1.0 - score if decision == "SELL" else 0.0
        return {
            "type": "decision_result",
            "data": {
                "symbol": symbol,
                "action": action,
                "side": action,
                "timestamp": timestamp,
                "entryPrice": latest.get("close"),
                "confidence": confidence,
                "reason": "verified_ml_signal_score",
                "mlDecision": dict(receipt),
            },
            "meta": {
                "engine": "ml_signal_score.v1",
                "decisionContract": "SIGNAL_SCORE",
                "packageHash": receipt.get("packageHash"),
                "modelStrategyId": receipt.get("modelStrategyId"),
            },
            "trace": {
                "inferenceLatencyMs": receipt.get("latencyMs"),
                "featureCount": len(receipt.get("features") or {}),
            },
            "artifacts": {},
            "stats": {
                "score": score,
                "signals": 0 if decision == "NO_SCORE" else 1,
            },
        }

    def _project_standard_ml_signal(self, node, inputs, context) -> dict[str, Any]:
        from ati_shared_sdk.common.ml_signal import (
            MlSignalReceipt, filter_signal, validate_signal_context, validate_signal_policy,
        )
        if node.config.get("decisionContract") != "SIGNAL_SCORE":
            raise RuntimeError("ml_signal_node_contract_invalid")
        outer = context.variables.get("__mlSignalScoreDecision__")
        policy = context.variables.get("__mlSignalPolicy__")
        if not isinstance(outer, Mapping) or outer.get("schemaVersion") != "ml-decision.v2":
            raise RuntimeError("ml_standard_signal_verified_receipt_required")
        try:
            contract, confidence_policy = validate_signal_policy(policy)
            receipt = MlSignalReceipt.model_validate(outer.get("signalReceipt"))
            bars = self._extract_bars_rows(inputs.get("bars"))
            if not bars:
                raise ValueError("ml_standard_signal_closed_bar_required")
            latest = dict(bars[-1])
            clock = _timestamp_to_iso(latest.get("end") or latest.get("timestamp") or latest.get("time"))
            consumed = context.variables.get("__mlSignalConsumedAt__")
            if not clock or not consumed or not outer.get("modelStrategyId") or outer.get("decisionContract") != "SIGNAL_SCORE":
                raise ValueError("ml_standard_signal_context_required")
            validate_signal_context(
                receipt, contract_ref=contract.ref, bundle_ref=outer["packageHash"],
                symbol=str(latest.get("symbol") or context.workflow.execution_profile.symbol),
                timeframe=context.workflow.execution_profile.timeframe,
                decision_time=datetime.fromisoformat(clock.replace("Z", "+00:00")),
                now=datetime.fromisoformat(str(consumed).replace("Z", "+00:00")),
            )
            result = filter_signal(receipt, confidence_policy)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise RuntimeError(f"ml_standard_signal_invalid:{exc}") from exc
        action = result["effectiveAction"]
        return {
            "type": "decision_result",
            "data": {"symbol": receipt.symbol, "action": action, "side": action,
                     "timestamp": clock, "entryPrice": latest.get("close"),
                     "confidence": receipt.signal.confidence if action != "HOLD" else None,
                     "reason": result["reasonCode"], "mlDecision": dict(outer),
                     "modelSignal": receipt.model_dump(by_alias=True, mode="json"), "confidenceFilter": result},
            "meta": {"engine": "ml_signal_score.v2", "packageHash": receipt.bundle_ref,
                     "modelStrategyId": outer["modelStrategyId"], "outputContractRef": contract.ref},
            "trace": {"inferenceLatencyMs": outer.get("latencyMs")}, "artifacts": {},
            "stats": {"signals": int(action != "HOLD"), "status": receipt.status, "filterReason": result["reasonCode"]},
        }

    async def _execute_ml_target_position(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        """Project a host-verified, bounded target-position receipt.

        Model execution remains outside the workflow engine. This node records
        the proposal only; the owning Strategy SPEC adapter retains all
        authority for Risk, Exit Engine and Order transitions.
        """

        if (
            node.config.get("version") != "ml_target_position.v1"
            or node.config.get("decisionContract") != "TARGET_POSITION"
        ):
            raise RuntimeError("ML Target Position node configuration is invalid.")
        receipt = context.variables.get("__mlTargetPositionDecision__")
        if not isinstance(receipt, Mapping):
            raise RuntimeError("ML Target Position requires a verified inference receipt.")
        target = receipt.get("targetPosition")
        decision = str(receipt.get("decision") or "").strip().upper()
        if (
            receipt.get("schemaVersion") != "ml-decision.v1"
            or receipt.get("decisionContract") != "TARGET_POSITION"
            or not str(receipt.get("packageHash") or "").strip()
            or not str(receipt.get("modelStrategyId") or "").strip()
            or isinstance(target, bool)
            or target not in {-1, 0, 1}
            or decision != {-1: "SHORT", 0: "FLAT", 1: "LONG"}.get(target)
        ):
            raise RuntimeError("ML Target Position inference receipt identity is invalid.")
        score = _coerce_float(receipt.get("score"))
        if score is None or not 0 <= score <= 1:
            raise RuntimeError("ML Target Position inference confidence is invalid.")
        bars = self._extract_bars_rows(inputs.get("bars"))
        if not bars:
            raise RuntimeError("ML Target Position requires a closed market-bar window.")
        latest = dict(bars[-1])
        symbol = _normalize_symbol(
            latest.get("symbol")
            or context.variables.get("symbol")
            or node.config.get("symbol")
            or context.workflow.execution_profile.symbol
        )
        timestamp = _timestamp_to_iso(
            latest.get("end") or latest.get("timestamp") or latest.get("time")
        )
        if not symbol or timestamp is None:
            raise RuntimeError("ML Target Position bar identity is invalid.")
        return {
            "type": "decision_result",
            "data": {
                "symbol": symbol,
                "action": "HOLD",
                "side": "HOLD",
                "timestamp": timestamp,
                "targetPosition": int(target),
                "confidence": score,
                "reason": "verified_ml_target_position_proposal",
                "mlDecision": dict(receipt),
            },
            "meta": {
                "engine": "ml_target_position.v1",
                "decisionContract": "TARGET_POSITION",
                "packageHash": receipt.get("packageHash"),
                "modelStrategyId": receipt.get("modelStrategyId"),
                "orderAuthority": "NONE",
            },
            "trace": {
                "inferenceLatencyMs": receipt.get("latencyMs"),
                "featureCount": len(receipt.get("features") or {}),
            },
            "artifacts": {},
            "stats": {"targetPosition": int(target), "signals": 0},
        }

    async def _execute_signal_rule_engine(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        features_by_alias = inputs.get("featuresByAlias")
        is_v3 = node.config.get("version") == DSL_V3_VERSION
        if is_v3:
            if not isinstance(features_by_alias, Mapping):
                raise RuntimeError("signal_rule_engine.dsl.v3 requires aliased features inputs.")
            anchor_alias = str(node.config.get("anchorInput") or "").strip()
            features = features_by_alias.get(anchor_alias)
        else:
            features = inputs.get("features")
        latest = self._extract_feature_latest(features)
        latest = {
            **dict(latest),
            "symbol": latest.get("symbol")
            or context.variables.get("symbol")
            or context.workflow.execution_profile.symbol,
        }
        contract_identity = (
            _extract_contract_identity(context.variables.get("contractIdentity"))
            or _extract_contract_identity(context.variables.get("contract"))
            or _extract_contract_identity(latest)
            or _extract_contract_identity(features)
        )
        if contract_identity:
            latest = {**latest, **contract_identity}
        feature_rows = self._extract_feature_rows(features)
        # Multi-asset and statistics nodes preserve the canonical bar fields in
        # each FeatureFrame row but do not carry a separate bars artifact.
        # Signal evaluation can use those rows as its causal bar clock.
        bars = self._extract_bars_rows(features) or [dict(row) for row in feature_rows]
        runtime_mode = (
            str(context.variables.get("runtimeMode") or context.workflow.execution_profile.mode or "").strip().lower()
            if context is not None
            else ""
        )
        parameters = {
            **(context.variables if isinstance(context.variables, Mapping) else {}),
            **(node.config.get("parameters") if isinstance(node.config.get("parameters"), Mapping) else {}),
        }
        feature_sets = (
            {
                str(alias): self._extract_feature_rows(payload)
                for alias, payload in features_by_alias.items()
            }
            if is_v3
            else None
        )
        if context.variables.get('__orderedMtfCheckpointReplay__'):
            states = context.variables.get('__nativeComputationReplayStates__')
            if states is None:
                raise ValueError('decision_history_requires_checkpoint_owner')
            from .ordered_mtf_replay import prepare_decision_replay_frames
            original_frames = feature_sets if is_v3 else {'main':feature_rows}
            carried_frames = prepare_decision_replay_frames(original_frames, node.config, states, node.node_id)
            if is_v3:
                feature_sets = carried_frames
                feature_rows = carried_frames[anchor_alias]
            else:
                feature_rows = carried_frames['main']
            if carried_frames is not original_frames:
                bars = [dict(row) for row in feature_rows]
        available_features = (
            {key for rows in (feature_sets or {}).values() for row in rows for key in row}
            if is_v3
            else {key for row in feature_rows for key in row}
        )
        compile_key = hashlib.sha256(
            json.dumps(
                {
                    "config": node.config,
                    "availableFeatures": sorted(available_features),
                    "nodeId": node.node_id,
                },
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        compiled_signal_rules = self._compiled_signal_rule_cache.get(compile_key)
        if compiled_signal_rules is None:
            compiled_signal_rules = compile_signal_rule_engine_config(
                node.config,
                available_features=available_features,
                node_id=node.node_id,
            )
            self._compiled_signal_rule_cache[compile_key] = compiled_signal_rules
        if is_v3:
            evaluation = evaluate_signal_rule_engine_feature_sets_vectorized(
                feature_sets or {},
                bars,
                node.config,
                symbol=str(latest.get("symbol") or ""),
                timeframe=str(latest.get("timeframe") or context.variables.get("timeframe") or ""),
                parameters=parameters,
                runtime_mode=runtime_mode,
                node_id=node.node_id,
                compiled=compiled_signal_rules,
            )
        else:
            evaluation = evaluate_signal_rule_engine_vectorized(
                bars,
                feature_rows,
                node.config,
                symbol=str(latest.get("symbol") or ""),
                timeframe=str(latest.get("timeframe") or context.variables.get("timeframe") or ""),
                parameters=parameters,
                runtime_mode=runtime_mode,
                node_id=node.node_id,
                compiled=compiled_signal_rules,
            )
        if node.config.get("requireCausalAvailability") is True:
            from ..strategy_semantics.feature_frame import parse_utc_timestamp
            allowed = set()
            for row in feature_rows:
                try:
                    decision = parse_utc_timestamp(row.get("decisionTime") or row.get("end"), path="decisionTime")
                    clocks = [parse_utc_timestamp(row.get("availableAt"), path="availableAt")]
                    if row.get("revisionAvailableAt") is not None:
                        clocks.append(parse_utc_timestamp(row["revisionAvailableAt"], path="revisionAvailableAt"))
                    if max(clocks) <= decision and row.get("is_closed", True) is True:
                        allowed.add(parse_utc_timestamp(row["timestamp"], path="timestamp"))
                except ValueError:
                    continue
            def causal(rows):
                return [r for r in rows if parse_utc_timestamp(r["timestamp"], path="timestamp") in allowed]
            signals, runtime = causal(evaluation.signals), causal(evaluation.runtime_signals)
            evaluation = replace(evaluation, signals=signals, runtime_signals=runtime,
                latest_signal=(runtime or signals or [None])[-1],
                rule_traces={**evaluation.rule_traces, 'causalAvailability': {
                    'eligibleRows': len(allowed), 'blockedSignals': len(evaluation.signals) - len(signals)}})
        gate = node.config.get("entryExecutionGate")
        if gate == "entry_capacity.v1":
            from ..historical_runtime.entry_capacity import apply_entry_capacity_gate
            evaluation = apply_entry_capacity_gate(evaluation, workflow=context.workflow,
                inputs=context.inputs, runtime_mode=context.variables.get("runtimeMode"))
        elif gate is not None:
            if gate != "flat_no_pending.v1" or context.workflow.workflow_config.evaluation_mode != "stateful_bar":
                raise ValueError("execution_position_gate_contract_invalid")
            from ..execution_position_context import EXECUTION_POSITION_INPUT_KEY, ExecutionPositionContextSnapshot
            snapshot = context.inputs.get(EXECUTION_POSITION_INPUT_KEY)
            if not isinstance(snapshot, ExecutionPositionContextSnapshot):
                raise ValueError("execution_position_provider_required")
            if (snapshot.workflow_hash != execution_feedback_workflow_hash(context.workflow)
                    or snapshot.symbol != str(context.workflow.execution_profile.symbol).upper()
                    or snapshot.timeframe != context.workflow.execution_profile.timeframe):
                raise ValueError("execution_position_scope_mismatch")
            bar = context.inputs.get("bar")
            raw = bar.get("timestamp") if isinstance(bar, Mapping) else None
            stamp = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if stamp.tzinfo is None or stamp.astimezone(UTC).isoformat() != snapshot.timestamp:
                raise ValueError("execution_position_clock_mismatch")
            blocked = bool(snapshot.quantity or snapshot.pending_entry_order_id or snapshot.pending_exit_order_id)
            def admitted(rows):
                return [row for row in rows if not blocked or str(row.get("action", "")).upper()
                        not in {"BUY", "SELL", "OPEN", "ENTRY", "REVERSE"}]
            if blocked:
                from ..historical_runtime.event_trace import emit_trace, trace_source_key
                for candidate in evaluation.signals:
                    if str(candidate.get('action', '')).upper() in {'BUY', 'SELL', 'OPEN', 'ENTRY', 'REVERSE'}:
                        emit_trace('EXECUTION_GATE', timestamp=snapshot.timestamp,
                            source_key=trace_source_key(candidate), contract=gate,
                            positionQuantity=snapshot.quantity,
                            pendingEntry=snapshot.pending_entry_order_id is not None,
                            pendingExit=snapshot.pending_exit_order_id is not None)
            signals, runtime_signals = admitted(evaluation.signals), admitted(evaluation.runtime_signals)
            evaluation = replace(evaluation, signals=signals, runtime_signals=runtime_signals,
                latest_signal=(runtime_signals or signals or [None])[-1],
                rule_traces={**evaluation.rule_traces, 'executionGate': {
                    'contract': gate, 'quantity': snapshot.quantity,
                    'pendingEntry': snapshot.pending_entry_order_id is not None,
                    'pendingExit': snapshot.pending_exit_order_id is not None,
                    'blockedEntries': len(evaluation.signals) - len(signals)}})
        from ..historical_runtime.causal_entry_observation import observe_executed_decision
        observe_executed_decision(node, evaluation.signals, feature_rows, feature_sets)
        if "__nativeComputationReplayStates__" in context.variables:
            # The DSL evaluates a bounded frame locally. Keep the immutable
            # source index in emitted receipts when that frame is continued.
            receipts = [*evaluation.signals, *evaluation.runtime_signals]
            if evaluation.latest_signal is not None:
                receipts.append(evaluation.latest_signal)
            seen_receipts = set()
            for receipt in receipts:
                if id(receipt) in seen_receipts:
                    continue
                seen_receipts.add(id(receipt))
                local_index = receipt.get("barIndex")
                if (type(local_index) is int and 0 <= local_index < len(feature_rows)
                        and type(feature_rows[local_index].get("barIndex")) is int):
                    receipt["barIndex"] = feature_rows[local_index]["barIndex"]
        latest_feature = evaluation.feature_rows[-1] if evaluation.feature_rows else latest
        if contract_identity:
            latest_feature = {**latest_feature, **contract_identity}
        latest_signal = evaluation.latest_signal
        if runtime_mode == "backtest" and evaluation.signals:
            latest_signal = evaluation.signals[-1]
        action = str(latest_signal.get("action") or "HOLD").upper() if latest_signal else "HOLD"
        confidence = _coerce_float(latest_signal.get("confidence")) if latest_signal else 0.0
        data = {
            **dict(latest_feature),
            "action": action,
            "confidence": confidence,
            "reason": latest_signal.get("reason") if latest_signal else "signal_rule_engine_no_signal",
            **(dict(latest_signal) if latest_signal else {}),
        }
        # Publish the vectorized signal contract inside `data` as well as on
        # the node envelope. Strategy graphs commonly connect the decision
        # node to execution.trade_signal_batch with `fromPath=$.data`; without
        # this projection the execution node only sees the latest scalar
        # decision and silently replays one final-bar signal.
        data["signals"] = evaluation.signals if runtime_mode in {"backtest", "research", "replay"} else []
        data["runtimeSignals"] = evaluation.runtime_signals
        data["latestSignal"] = evaluation.latest_signal
        return {
            "type": "decision_result",
            "data": data,
            "meta": {
                "engine": str(node.config.get("version") or DSL_VERSION).replace(".", "_"),
                "rules": evaluation.stats.get("rules"),
                "signals": len(evaluation.signals),
            },
            "trace": evaluation.rule_traces,
            "artifacts": {"featureRows": evaluation.feature_rows},
            "stats": evaluation.stats,
            "signals": evaluation.signals,
            "runtimeSignals": evaluation.runtime_signals,
            "latestSignal": evaluation.latest_signal,
        }

    async def _execute_feature_state_machine(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        features = inputs.get("features")
        feature_rows = self._extract_feature_rows(features)
        if (not feature_rows and node.config.get('executionPositionContext') is None
                and str(context.variables.get('runtimeMode') or '').lower() == 'backtest'
                and isinstance(features, Mapping)
                and isinstance((features.get('meta') or {}).get('emptyContextSchema'), Mapping)):
            from types import SimpleNamespace
            from .empty_feature_context import empty_computation_frame
            program = compile_state_machine_config(node.config)
            fields = (program.registered_program.outputs.values() if program.registered_program is not None
                      else program.exports.keys())
            return empty_computation_frame(node, context, SimpleNamespace(output_aliases=fields), features)
        if node.config.get('executionPositionContext') is not None:
            from ..execution_position_context import (EXECUTION_POSITION_INPUT_KEY,
                require_execution_position_snapshot, execution_position_feature_row)
            from ..execution_feedback import execution_feedback_workflow_hash
            if (node.config.get('executionPositionContext') not in {'native_flat_pending.v1', 'native_entry_capacity.v1'}
                    or context.workflow.workflow_config.stateful is not True
                    or context.workflow.workflow_config.evaluation_mode != 'stateful_bar'):
                raise ValueError('execution_position_context_invalid')
            bar = context.inputs.get('bar')
            if not isinstance(bar, Mapping):
                raise ValueError('execution_position_current_row_required')
            from ..market_data.bar_completion import closed_bar_status
            if closed_bar_status(bar) is not True:
                raise ValueError('execution_position_closed_bar_required')
            if node.config.get('executionPositionContext') == 'native_entry_capacity.v1':
                from ..historical_runtime.entry_capacity import (ENTRY_CAPACITY_INPUT_KEY,
                    require_entry_capacity_snapshot, entry_capacity_feature_row)
                EXECUTION_POSITION_INPUT_KEY = ENTRY_CAPACITY_INPUT_KEY
                require_execution_position_snapshot = require_entry_capacity_snapshot
                execution_position_feature_row = entry_capacity_feature_row
            snapshot = require_execution_position_snapshot(context.inputs.get(EXECUTION_POSITION_INPUT_KEY),
                workflow_hash=context.position_workflow_hash(),
                symbol=context.variables.get('symbol') or context.workflow.execution_profile.symbol,
                timeframe=context.variables.get('timeframe') or context.workflow.execution_profile.timeframe,
                timestamp=bar.get('timestamp'), runtime_mode=context.variables.get('runtimeMode'))
        incremental_replay = bool(context.variables.get("__statefulIncrementalReplay__"))
        checkpoints = context.variables.get("stateMachineCheckpoints")
        checkpoint_for_node = checkpoints.get(node.node_id) if isinstance(checkpoints, Mapping) else None
        if incremental_replay and node.config.get('version') == 'feature_state_machine.registered.v1':
            from ..strategy_semantics.registered_state_programs import registered_incremental_input
            registered_input_rows = feature_rows
            feature_rows, registered_program = registered_incremental_input(feature_rows, node.config, checkpoint_for_node)
            input_partitions = {tuple(row.get(k) for k in registered_program.partition_by) for row in registered_input_rows}
            if len(input_partitions) != 1:
                raise ValueError('registered incremental owner requires one nonempty partition')
            if not feature_rows:
                previous_rows = context.variables.get('stateMachinePreviousRows')
                previous = previous_rows.get(node.node_id) if isinstance(previous_rows, Mapping) else None
                if not isinstance(previous, Mapping):
                    raise ValueError('registered state context-only replay requires saved previous output')
                partition = '|'.join(str(previous.get(k)) for k in registered_program.partition_by)
                saved = (checkpoint_for_node or {}).get(partition)
                if not saved or previous.get('timestamp') != saved['lastInputTimestamp']:
                    raise ValueError('registered previous output does not match checkpoint cursor')
                from ..strategy_semantics.feature_frame import parse_utc_timestamp
                cursor_time = parse_utc_timestamp(saved['lastInputTimestamp'], path='checkpoint')
                if not any('|'.join(str(row.get(k)) for k in registered_program.partition_by) == partition and
                           parse_utc_timestamp(row['timestamp'], path='timestamp') == cursor_time
                           for row in registered_input_rows):
                    raise ValueError('registered context-only input must include its checkpoint cursor')
                carried = dict(previous)
                return {'type':'feature_set','data':{'latest':carried,'featureRows':[carried],'rows':1,'symbol':carried.get('symbol')},
                    'meta':{'featureNames':sorted(carried),'stateMachineVersion':node.config['version'],
                            'windowRequiresFixedOrigin':True,'incrementalReplayContextRows':1},
                    'trace':{'transitions':[]},'artifacts':{'bars':[carried],'stateMachineCheckpoints':checkpoint_for_node},
                    'stats':{'rows':1,'processedRows':0,'transitions':0}}
            # Rows have already been filtered by the verified owner cursor. Do
            # not subtract upstream replay-context metadata a second time.
            features = {**features, 'meta':{**features.get('meta',{}),'incrementalReplayContextRows':0}} if isinstance(features,Mapping) else features

        if incremental_replay and isinstance(features, Mapping):
            feature_meta = features.get("meta")
            raw_context_rows = (
                feature_meta.get("incrementalReplayContextRows")
                if isinstance(feature_meta, Mapping)
                else None
            )
            if raw_context_rows is not None:
                if (
                    isinstance(raw_context_rows, bool)
                    or not isinstance(raw_context_rows, int)
                    or raw_context_rows < 0
                    or raw_context_rows > len(feature_rows)
                ):
                    raise RuntimeError(
                        "feature.state_machine received invalid incremental replay context metadata."
                    )
                # An upstream state machine prepends its last emitted row so
                # non-stateful downstream consumers can evaluate crossover
                # expressions.  A chained state machine already owns that row
                # in its checkpoint and must advance with new rows only.
                carried_candidate = feature_rows[-1] if feature_rows else None
                feature_rows = feature_rows[raw_context_rows:]
                if not feature_rows:
                    # At a virtual-chunk boundary the only row may be the
                    # carried context row.  This is a valid no-op for a
                    # state-machine chain, not a malformed input: preserve the
                    # prior emitted row and checkpoint so downstream nodes can
                    # consume the same context row and wait for the next bar.
                    previous_rows = context.variables.get("stateMachinePreviousRows")
                    previous_row = (
                        previous_rows.get(node.node_id)
                        if isinstance(previous_rows, Mapping)
                        else None
                    )
                    # A worker restart or a caller that only persisted the
                    # checkpoint may not have the convenience previous-row
                    # map. The row explicitly marked as replay context is
                    # still the carried row and is safe to pass through.
                    carried_row = (
                        previous_row
                        if isinstance(previous_row, Mapping)
                        else carried_candidate
                    )
                    if isinstance(carried_row, Mapping):
                        carried = dict(carried_row)
                        return {
                            "type": "feature_set",
                            "data": {
                                "latest": carried,
                                "featureRows": [carried],
                                "rows": 1,
                                "symbol": carried.get("symbol"),
                            },
                            "meta": {
                                "featureNames": sorted(carried.keys()),
                                "stateMachineVersion": node.config.get("version", "feature_state_machine.v1"),
                                "windowDslVersion": WINDOW_DSL_VERSION,
                                "incrementalReplayContextRows": 1,
                            },
                            "trace": {"transitions": []},
                            "artifacts": {
                                "bars": [carried],
                                "stateMachineCheckpoints": checkpoint_for_node or {},
                            },
                            "stats": {"rows": 1, "processedRows": 0, "transitions": 0},
                        }
        if node.config.get('executionPositionContext') is not None:
            if len(feature_rows) != 1:
                raise ValueError('execution_position_current_row_required')
            row = dict(feature_rows[0])
            raw_stamp = row.get('timestamp')
            stamp = raw_stamp if isinstance(raw_stamp, datetime) else datetime.fromisoformat(str(raw_stamp).replace('Z','+00:00'))
            if (str(row.get('symbol', '')).upper() != snapshot.symbol
                    or normalize_workflow_timeframe_token(row.get('timeframe')) != normalize_workflow_timeframe_token(snapshot.timeframe)
                    or stamp.tzinfo is None or stamp.astimezone(UTC).isoformat() != snapshot.timestamp):
                raise ValueError('execution_position_feature_scope_mismatch')
            # Override reserved provider fields, including serialized upstream
            # spoofs. Never apply today's position snapshot to historical rows.
            row.update(execution_position_feature_row(snapshot, timezone=context.workflow.execution_profile.timezone))
            feature_rows = [row]
        if not feature_rows:
            raise RuntimeError("feature.state_machine requires a new feature row.")
        compile_key = hashlib.sha256(
            json.dumps(node.config, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        compiled_program = self._compiled_state_machine_cache.get(compile_key)
        if compiled_program is None:
            compiled_program = compile_state_machine_config(node.config)
            self._compiled_state_machine_cache[compile_key] = compiled_program
        from ..strategy_semantics import state_machine as state_machine_module
        from ..strategy_semantics.prepared_state_machine import (
            _prepare_state_machine, _scan_prepared_state_machine,
        )
        # Programs here are private compiler results, keyed by the complete
        # current config. Prepared plans own a separate AST and no bar/state
        # values; public mutable compiled-program calls keep the legacy scan.
        native_scan = (scan_state_machine is _NATIVE_STATE_MACHINE_SCAN
                       and state_machine_module.scan_state_machine is _NATIVE_STATE_MACHINE_SCAN
                       and compile_state_machine_config is _NATIVE_STATE_MACHINE_COMPILE
                       and state_machine_module.compile_state_machine_config is _NATIVE_STATE_MACHINE_COMPILE)
        prepared = self._prepared_state_machine_cache.get(compile_key) if native_scan else None
        if native_scan and prepared is None:
            prepared = _prepare_state_machine(compiled_program)
            # Bound the additional executable plans on long-lived engines.
            # Eviction changes only preparation cost, never machine state.
            if len(self._prepared_state_machine_cache) >= 32:
                self._prepared_state_machine_cache.pop(next(iter(self._prepared_state_machine_cache)))
            self._prepared_state_machine_cache[compile_key] = prepared
        scan = _scan_prepared_state_machine if native_scan else scan_state_machine
        result = scan(feature_rows, prepared if native_scan else compiled_program, checkpoints=checkpoint_for_node,
            **({'execution_position_context': snapshot,
                'execution_position_timezone': context.workflow.execution_profile.timezone,
                'execution_position_runtime_mode': context.variables.get('runtimeMode')}
               if node.config.get('executionPositionContext') is not None else {}))
        latest = dict(result.feature_rows[-1]) if result.feature_rows else {}
        output_feature_rows = list(result.feature_rows)
        output_context_rows = 0
        if incremental_replay and output_feature_rows:
            previous_rows = context.variables.get("stateMachinePreviousRows")
            previous_row = previous_rows.get(node.node_id) if isinstance(previous_rows, Mapping) else None
            if isinstance(previous_row, Mapping):
                # Incremental replay advances the machine with only the new bar.
                # Preserve one prior emitted row for downstream crossover rules
                # without feeding that row through the state machine twice.
                output_feature_rows = [dict(previous_row), *output_feature_rows]
                output_context_rows = 1
        bars = self._extract_bars_rows(features) or [dict(row) for row in feature_rows]
        if len(output_feature_rows) != len(bars):
            bars = [dict(row) for row in output_feature_rows]
        return {
            "type": "feature_set",
            "data": {
                "latest": latest,
                "featureRows": output_feature_rows,
                "rows": len(output_feature_rows),
                "symbol": latest.get("symbol"),
            },
            "meta": {
                "featureNames": sorted(latest.keys()),
                "stateMachineVersion": node.config.get("version", "feature_state_machine.v1"),
                "windowDslVersion": WINDOW_DSL_VERSION,
                "windowRequiresFixedOrigin": compiled_program.registered_program is not None or compiled_program.windows.requires_full_history or compiled_program.requires_unbounded_history,
                "requiredWarmup": result.required_warmup,
                "incrementalReplayContextRows": output_context_rows,
            },
            "trace": {"transitions": result.transition_trace},
            "artifacts": {"bars": bars, "stateMachineCheckpoints": result.checkpoints},
            "stats": {
                "rows": len(output_feature_rows),
                "processedRows": len(result.feature_rows),
                "transitions": len(result.transition_trace),
            },
        }

    @staticmethod
    def _cascaded_asof_primary_fields(node, workflow):
        """Keep explicitly wired primary fields through a projected intermediate join.

        In the state -> ASOF -> computation -> ASOF shape, outputFeatures still
        selects context features. A downstream source ref or the root join's
        output contract can also require existing columns from the primary leg.
        The context never acquires permission to overwrite these columns.
        """
        if not node.config.get("outputFeatures"):
            return frozenset()
        nodes = {item.node_id: item for item in workflow.nodes if item.enabled}
        def links(node_id, *, outgoing):
            return [edge for edge in workflow.edges if edge.from_node_id in nodes and edge.to_node_id in nodes
                    and (edge.from_node_id if outgoing else edge.to_node_id) == node_id]
        primary = [edge for edge in links(node.node_id, outgoing=False) if edge.to_input_key == "primary"]
        consumers = links(node.node_id, outgoing=True)
        # A State Machine preserves upstream fields. An explicit ASOF context
        # projection must also retain primary features actually consumed by a
        # directly wired Signal Rule Engine (e.g. greenSignal before Chandelier).
        if (len(primary) == 1 and primary[0].when is None
                and nodes[primary[0].from_node_id].type == 'feature.state_machine'):
            required = set()
            def feature_refs(value):
                if isinstance(value, Mapping):
                    if value.get('type') == 'feature' and isinstance(value.get('ref'), str):
                        required.add(value['ref'])
                    for child in value.values(): feature_refs(child)
                elif isinstance(value, list):
                    for child in value: feature_refs(child)
            for consumer_edge in consumers:
                consumer = nodes[consumer_edge.to_node_id]
                if (consumer.type != 'decision.signal_rule_engine' or consumer_edge.to_input_key != 'features'
                        or consumer_edge.when is not None or consumer_edge.from_path != '$'):
                    continue
                config = consumer.config
                if config.get('version') == 'signal_rule_engine.dsl.v3':
                    alias = consumer_edge.to_input_alias
                    for group in config.get('featureSets', []):
                        aliases = group.get('inputAliases') or [group.get('inputAlias')]
                        if alias in aliases: feature_refs(group)
                elif consumer_edge.to_input_alias is None:
                    feature_refs(config)
            if required:
                return frozenset(required)
        if (len(primary) != 1 or primary[0].when is not None
                or nodes[primary[0].from_node_id].type != "feature.state_machine" or len(consumers) != 1):
            return frozenset()
        edge = consumers[0]
        transform = nodes[edge.to_node_id]
        if (transform.type != "feature.computation_transform" or edge.to_input_key != "features"
                or edge.from_path != "$" or edge.when is not None or len(links(transform.node_id, outgoing=False)) != 1):
            return frozenset()
        targets = links(transform.node_id, outgoing=True)
        if len(targets) != 1:
            return frozenset()
        edge = targets[0]
        final = nodes[edge.to_node_id]
        if (final.type != "feature.asof_join" or edge.to_input_key != "contextFeatures"
                or edge.from_path != "$" or edge.when is not None or final.config.get("prefixByTimeframe", True)):
            return frozenset()
        refs = {source["ref"].removeprefix("source.")
                for computation in transform.config.get("computations", [])
                for source in (computation.get("inputs") or {}).values()
                if isinstance(source, Mapping) and isinstance(source.get("ref"), str)
                and source["ref"].startswith("source.")}
        return frozenset(refs | set(final.config.get("outputFeatures") or []))

    async def _execute_feature_asof_join(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        ctx: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        primary = inputs.get("primary")
        primary_rows = self._extract_feature_rows(primary)
        raw_contexts = inputs.get("contextFeaturesList")
        if not isinstance(raw_contexts, Sequence) or isinstance(raw_contexts, (str, bytes)):
            single = inputs.get("contextFeatures")
            raw_contexts = [single] if single is not None else []
        context_rows = [self._extract_feature_rows(item) for item in raw_contexts]
        if not primary_rows or not context_rows:
            raise RuntimeError("feature.asof_join requires primary and context feature frames.")
        primary_meta = primary.get("meta", {}) if isinstance(primary, Mapping) else {}
        context_count = primary_meta.get("incrementalReplayContextRows", 0)
        if type(context_count) is not int or not 0 <= context_count <= len(primary_rows):
            raise ValueError("asof_replay_context_metadata_invalid")
        required = self._cascaded_asof_primary_fields(node, ctx.workflow)
        from .asof_replay_context import join_with_replay_context
        states = ctx.variables.get("__nativeComputationReplayStates__")
        retained_rows = primary_meta.get("incrementalReplayRetainedRows", max(1, context_count))
        if states is not None and not retained_rows:
            retained_rows = max(1, context_count)
        from .empty_feature_context import join_empty_contexts
        def causal_join_with_empty_schema(left, right, **kwargs):
            return join_empty_contexts(causal_asof_join, left, right, frames=raw_contexts, **kwargs)
        joined = join_with_replay_context(primary_rows, context_rows, config=node.config,
                    required_primary_fields=required, context_count=context_count,
                    retained_rows=retained_rows, replay_states=states, node_id=node.node_id,
                    join=causal_join_with_empty_schema, retain_context=bool(states is not None and ctx.variables.get("__orderedMtfCheckpointReplay__")))
        if context_count and (len(joined) != len(primary_rows) or any(
                a.get("timestamp") != b.get("timestamp") for a, b in zip(joined, primary_rows))):
            raise ValueError("asof_replay_primary_clock_changed")
        latest = dict(joined[-1]) if joined else {}
        bars = self._extract_bars_rows(primary) or [dict(row) for row in primary_rows]
        return {
            "type": "feature_set",
            "data": {"latest": latest, "featureRows": joined, "rows": len(joined), "symbol": latest.get("symbol")},
            "meta": {"featureNames": sorted(latest.keys()), "asofJoinVersion": "feature_asof_join.v1", "incrementalReplayContextRows": context_count, "incrementalReplayRetainedRows": retained_rows if states is not None else 0},
            "trace": {}, "artifacts": {"bars": bars}, "stats": {"rows": len(joined), "contextFrames": len(context_rows)},
        }

    async def _execute_feature_multi_asset_align(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        raw_frames = inputs.get("framesByAlias")
        if not isinstance(raw_frames, Mapping) or len(raw_frames) < 2:
            raise RuntimeError(
                "feature.multi_asset_align requires at least two frames with stable toInputAlias values."
            )
        frames = {
            str(alias): self._extract_feature_rows(value)
            for alias, value in raw_frames.items()
        }
        if any(not rows for rows in frames.values()):
            raise RuntimeError("feature.multi_asset_align requires non-empty feature rows for every alias.")
        aligned = causal_multi_asset_align(frames, config=node.config)
        latest = dict(aligned[-1]) if aligned else {}
        return {
            "type": "feature_set",
            "data": {
                "latest": latest,
                "featureRows": aligned,
                "rows": len(aligned),
            },
            "meta": {
                "featureNames": sorted(latest.keys()),
                "multiAssetAlignVersion": "feature_multi_asset_align.v1",
                "inputAliases": sorted(frames),
                "anchorInput": node.config.get("anchorInput"),
            },
            "trace": {},
            "artifacts": {},
            "stats": {"rows": len(aligned), "inputFrames": len(frames)},
        }

    async def _execute_feature_synthetic_spread(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        aligned = self._extract_feature_rows(inputs.get("aligned"))
        if not aligned:
            raise RuntimeError("feature.synthetic_spread requires non-empty aligned feature rows.")
        spread = compute_synthetic_spread(aligned, config=node.config)
        latest = dict(spread[-1]) if spread else {}
        return {
            "type": "feature_set",
            "data": {"latest": latest, "featureRows": spread, "rows": len(spread)},
            "meta": {
                "featureNames": sorted(latest.keys()),
                "syntheticSpreadVersion": "feature_synthetic_spread.v1",
            },
            "trace": {},
            "artifacts": {},
            "stats": {"rows": len(spread), "legs": len(node.config.get("legs") or [])},
        }

    async def _execute_feature_rolling_statistics(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        features = self._extract_feature_rows(inputs.get("features"))
        if not features:
            raise RuntimeError("feature.rolling_statistics requires non-empty feature rows.")
        rows = compute_rolling_statistics(features, config=node.config)
        latest = dict(rows[-1]) if rows else {}
        return {
            "type": "feature_set",
            "data": {"latest": latest, "featureRows": rows, "rows": len(rows)},
            "meta": {
                "featureNames": sorted(latest.keys()),
                "rollingStatisticsVersion": "feature_rolling_statistics.v1",
            },
            "trace": {},
            "artifacts": {},
            "stats": {"rows": len(rows), "window": node.config.get("window")},
        }

    async def _execute_position_group_state_machine(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        def unwrap(value: Any) -> Any:
            if (
                isinstance(value, Mapping)
                and "schemaVersion" not in value
                and "data" in value
            ):
                return value["data"]
            return value

        strategy = unwrap(inputs.get("strategyIntent"))
        order_intents = unwrap(inputs.get("orderIntents"))
        events = unwrap(inputs.get("events"))
        if not isinstance(strategy, Mapping):
            raise RuntimeError(
                "decision.position_group_state_machine requires StrategyIntentV2 input."
            )
        if not isinstance(order_intents, Sequence) or isinstance(
            order_intents, (str, bytes)
        ):
            raise RuntimeError(
                "decision.position_group_state_machine requires OrderIntentV2 list input."
            )
        if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
            raise RuntimeError(
                "decision.position_group_state_machine requires BasketOmsEventV1 list input."
            )
        state = create_basket_portfolio_state(
            state_id=str(node.config["stateId"]),
            run_id=str(node.config["runId"]),
            strategy_intent=strategy,
            order_intents=order_intents,
        )
        state = replay_basket_oms_lifecycle(state, events)
        group = project_basket_position_group(state)
        return {
            "type": "position_group_state",
            "data": {
                "state": state.model_dump(mode="json", by_alias=True, exclude_none=True),
                "positionGroup": group.model_dump(
                    mode="json", by_alias=True, exclude_none=True
                ),
            },
            "meta": {"version": "position_group_state_machine.v1"},
            "trace": {},
            "artifacts": {},
            "stats": {"legs": len(state.legs), "stateVersion": state.state_version},
        }

    async def _execute_market_regime_classifier(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        primary = inputs.get("primary")
        primary_rows = self._extract_market_regime_rows(primary)
        if not primary_rows:
            raise RuntimeError("feature.market_regime_classifier requires non-empty primary market bars.")
        contexts_by_alias = inputs.get("contextFeaturesByAlias")
        if isinstance(contexts_by_alias, Mapping):
            context_rows = {
                str(alias): self._extract_market_regime_rows(item)
                for alias, item in contexts_by_alias.items()
            }
        else:
            raw_contexts = inputs.get("contextFeaturesList")
            if not isinstance(raw_contexts, Sequence) or isinstance(raw_contexts, (str, bytes)):
                single = inputs.get("contextFeatures")
                raw_contexts = [single] if single is not None else []
            context_rows = {
                f"context_{index}": self._extract_market_regime_rows(item)
                for index, item in enumerate(raw_contexts)
            }
        if any(not rows for rows in context_rows.values()):
            raise RuntimeError("feature.market_regime_classifier context market bars must be non-empty.")
        checkpoints = context.variables.get("marketRegimeCheckpoints")
        checkpoint_for_node = checkpoints.get(node.node_id) if isinstance(checkpoints, Mapping) else None
        result = evaluate_market_regime_series(
            primary_rows,
            context_rows,
            node.config,
            checkpoint=checkpoint_for_node,
        )
        from ..historical_runtime.causal_entry_observation import observe_executed_regime
        observe_executed_regime(node, primary_rows, context_rows, result.feature_rows)
        latest = dict(result.feature_rows[-1]) if result.feature_rows else {}
        bars = self._extract_bars_rows(primary) or [dict(row) for row in primary_rows]
        return {
            "type": "feature_set",
            "data": {
                "latest": latest,
                "featureRows": result.feature_rows,
                "rows": len(result.feature_rows),
                "symbol": latest.get("symbol"),
            },
            "meta": {
                "featureNames": sorted(latest.keys()),
                "marketRegimeVersion": "market_regime.two_axis.v1",
                "enumValues": [
                    "RANGE_LOW_VOL",
                    "TREND_LOW_VOL",
                    "RANGE_HIGH_VOL",
                    "TREND_HIGH_VOL",
                    "UNKNOWN",
                ],
                "requiredWarmup": result.required_warmup,
            },
            "trace": {"transitions": result.transition_trace},
            "artifacts": {
                "bars": bars,
                "marketRegimeCheckpoints": {node.node_id: result.checkpoint},
            },
            "stats": result.stats,
        }

    def _extract_market_regime_rows(self, payload: Any) -> list[dict[str, Any]]:
        """Accept direct market-bar inputs while preserving legacy feature envelopes."""
        rows = self._extract_feature_rows(payload)
        if rows:
            return rows
        bars = self._extract_bars_rows(payload)
        if not bars:
            return []
        symbol: Any = None
        timeframe: Any = None
        if isinstance(payload, Mapping):
            data = payload.get("data")
            symbol = payload.get("symbol")
            timeframe = payload.get("timeframe")
            if isinstance(data, Mapping):
                symbol = data.get("symbol") or symbol
                timeframe = data.get("timeframe") or timeframe
        return [
            {
                **row,
                **({"symbol": symbol} if symbol and not row.get("symbol") else {}),
                **({"timeframe": timeframe} if timeframe and not row.get("timeframe") else {}),
            }
            for row in bars
        ]

    @staticmethod
    def _indicator_config_from_features(features: Any) -> Mapping[str, Any]:
        if not isinstance(features, Mapping):
            return {}
        meta = features.get("meta")
        if isinstance(meta, Mapping) and isinstance(meta.get("indicatorConfig"), Mapping):
            return meta["indicatorConfig"]
        config = features.get("config")
        if isinstance(config, Mapping):
            return config
        return {}

    @staticmethod
    def _bars_since_timestamp(
        bars: Sequence[Mapping[str, Any]],
        timestamp: datetime,
    ) -> int | None:
        target = timestamp.astimezone(UTC)
        for index in range(len(bars) - 1, -1, -1):
            bar_time = _parse_timestamp(bars[index].get("time") or bars[index].get("timestamp"))
            if bar_time is None:
                continue
            if bar_time.astimezone(UTC) <= target:
                return len(bars) - 1 - index
        return None

    async def _execute_agent_signal(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        """Execute one bounded Agent decision and fail closed on every invalid result."""

        config = dict(node.config or {})
        if config.get("version") != "agent_signal.v1":
            raise RuntimeError("decision.agent_signal requires config.version `agent_signal.v1`.")
        if config.get("decisionContract") != "decision.agent_signal.v1":
            raise RuntimeError(
                "decision.agent_signal requires decisionContract `decision.agent_signal.v1`."
            )
        prompt = str(config.get("prompt") or "").strip()
        if not prompt:
            raise RuntimeError("decision.agent_signal requires a non-empty prompt.")

        raw_bars = inputs.get("bars")
        if isinstance(raw_bars, Mapping):
            raw_data = raw_bars.get("data")
            if isinstance(raw_data, Mapping):
                raw_bars = raw_data.get("bars") or raw_data.get("rows") or raw_data
            else:
                raw_bars = raw_bars.get("bars") or raw_bars.get("rows") or raw_bars
        if not isinstance(raw_bars, Sequence) or isinstance(raw_bars, (str, bytes)):
            return self._agent_hold("market_bars_unavailable")
        bars = self._extract_bars_rows(raw_bars)
        if not bars:
            return self._agent_hold("market_bars_empty")
        lookback = max(1, min(_coerce_int(config.get("lookbackBars"), default=64), 500))
        closed_bars = [dict(item) for item in bars[-lookback:]]
        latest_bar = closed_bars[-1]
        as_of = _parse_timestamp(latest_bar.get("timestamp") or latest_bar.get("time"))
        if as_of is None:
            return self._agent_hold("latest_bar_timestamp_invalid")
        evidence_bars = [
            {**item, "evidenceId": f"bar:{node.node_id}:{index}"}
            for index, item in enumerate(closed_bars)
        ]
        position = _unwrap_node_output_data(inputs.get("position")) or {}
        runtime_payload = {
            "workflowId": context.workflow.workflow_id,
            "nodeId": node.node_id,
            "runtimeMode": str(context.variables.get("runtimeMode") or context.workflow.execution_profile.mode),
            "asOf": as_of.astimezone(UTC).isoformat(),
            "bars": evidence_bars,
            "position": dict(position) if isinstance(position, Mapping) else {},
            "contractIdentity": dict(context.variables.get("contractIdentity") or {})
            if isinstance(context.variables.get("contractIdentity"), Mapping)
            else {},
        }
        if self._agent_decision_executor is None:
            return self._agent_hold("local_llm_provider_not_configured", timestamp=as_of)
        try:
            result = await self._agent_decision_executor(
                config=config,
                runtime=runtime_payload,
            )
            decision = dict(result)
            allowed_keys = {
                "action", "confidence", "reasonCodes", "evidenceRefs", "asOf", "validUntil"
            }
            unknown = set(decision) - allowed_keys
            if unknown:
                raise ValueError(f"unknown decision fields: {', '.join(sorted(unknown))}")
            action = str(decision.get("action") or "").upper()
            if action not in {"OPEN_LONG", "OPEN_SHORT", "CLOSE", "HOLD"}:
                raise ValueError("action does not match decision.agent_signal.v1")
            confidence = float(decision.get("confidence"))
            if confidence < 0 or confidence > 1:
                raise ValueError("confidence must be between 0 and 1")
            reasons = decision.get("reasonCodes")
            refs = decision.get("evidenceRefs")
            if not isinstance(reasons, list) or not reasons or not all(isinstance(item, str) and item for item in reasons):
                raise ValueError("reasonCodes must be a non-empty string array")
            if not isinstance(refs, list) or not all(isinstance(item, str) for item in refs):
                raise ValueError("evidenceRefs must be a string array")
            allowed_refs = {str(item["evidenceId"]) for item in evidence_bars}
            if not set(refs).issubset(allowed_refs):
                raise ValueError("decision references evidence outside the point-in-time snapshot")
            decision_as_of = _parse_timestamp(decision.get("asOf"))
            valid_until = _parse_timestamp(decision.get("validUntil"))
            if decision_as_of is None or valid_until is None:
                raise ValueError("asOf and validUntil must be valid timestamps")
            if decision_as_of.astimezone(UTC) != as_of.astimezone(UTC):
                raise ValueError("decision asOf does not match the closed-bar snapshot")
            if valid_until <= decision_as_of:
                raise ValueError("validUntil must be later than asOf")
        except Exception as exc:  # noqa: BLE001 - a malformed/failed AI response must fail closed
            return self._agent_hold(
                "agent_decision_invalid",
                timestamp=as_of,
                detail=str(exc) or type(exc).__name__,
            )

        runtime_action = action
        signal_role = "ENTRY"
        if action == "OPEN_LONG":
            runtime_action = "BUY"
        elif action == "OPEN_SHORT":
            runtime_action = "SELL"
        elif action == "CLOSE":
            position_side = str(
                position.get("side") if isinstance(position, Mapping) else ""
            ).strip().lower()
            quantity = _coerce_float(
                (position.get("quantity") or position.get("netQuantity"))
                if isinstance(position, Mapping)
                else None
            )
            if position_side == "long" or (quantity is not None and quantity > 0):
                runtime_action = "SELL"
                signal_role = "EXIT"
            elif position_side == "short" or (quantity is not None and quantity < 0):
                runtime_action = "BUY"
                signal_role = "EXIT"
            else:
                runtime_action = "HOLD"
                signal_role = "NONE"
        elif action == "HOLD":
            signal_role = "NONE"
        contract_identity = runtime_payload["contractIdentity"]
        symbol = (
            str(contract_identity.get("symbol") or "").strip()
            or str(latest_bar.get("symbol") or "").strip()
            or None
        )
        entry_price = latest_bar.get("close")
        return {
            "type": "decision_result",
            "data": {
                "action": runtime_action,
                "side": runtime_action,
                "intent": action,
                "signalRole": signal_role,
                "symbol": symbol,
                "timestamp": as_of.astimezone(UTC).isoformat(),
                "validUntil": valid_until.astimezone(UTC).isoformat(),
                "entryPrice": entry_price,
                "confidence": confidence,
                "reasonCodes": list(reasons),
                "evidenceRefs": list(refs),
                "source": "agent_strategy",
                "producerNodeId": node.node_id,
            },
            "meta": {
                "engine": "agent_signal_v1",
                "decisionContract": "decision.agent_signal.v1",
                "failClosed": True,
            },
            "trace": {"reasonCodes": list(reasons), "evidenceRefs": list(refs)},
            "artifacts": {},
            "signals": [],
            "runtimeSignals": [],
            "latestSignal": None,
            "stats": {"valid": 1, "hold": 1 if runtime_action == "HOLD" else 0},
        }

    @staticmethod
    def _agent_hold(
        reason: str,
        *,
        timestamp: datetime | None = None,
        detail: str | None = None,
    ) -> dict[str, Any]:
        return {
            "type": "decision_result",
            "data": {
                "action": "HOLD",
                "side": "HOLD",
                "intent": "HOLD",
                "signalRole": "NONE",
                "timestamp": (timestamp or datetime.now(UTC)).astimezone(UTC).isoformat(),
                "reason": reason,
                "reasonCodes": [reason],
                "source": "agent_strategy",
            },
            "meta": {
                "engine": "agent_signal_v1",
                "decisionContract": "decision.agent_signal.v1",
                "failClosed": True,
                **({"error": detail} if detail else {}),
            },
            "trace": {"reason": reason},
            "artifacts": {},
            "signals": [],
            "runtimeSignals": [],
            "latestSignal": None,
            "stats": {"valid": 0, "hold": 1},
        }

    async def _execute_coded_signal(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        if self._coded_signal_execution_mode != "in_process":
            raise RuntimeError(
                "Coded Signal execution is disabled because no isolated coded signal runner is configured."
            )
        source_code = str(
            node.config.get("sourceCode")
            or node.config.get("code")
            or ""
        ).strip()
        if not source_code:
            raise RuntimeError("Coded Signal 节点缺少 sourceCode 配置。")
        entry_function = str(node.config.get("entryFunction") or "generate_signal").strip() or "generate_signal"
        latest = self._extract_feature_latest(inputs.get("features"))
        helpers = {
            "decision_result": self._decision_result,
            "coerce_float": _coerce_float,
            "is_us_equity_option_session": _is_us_equity_option_session,
            "latest": latest,
        }
        safe_globals: dict[str, Any] = {
            "__builtins__": {
                "abs": abs,
                "all": all,
                "any": any,
                "min": min,
                "max": max,
                "sum": sum,
                "len": len,
                "range": range,
                "enumerate": enumerate,
                "getattr": getattr,
                "sorted": sorted,
                "round": round,
                "str": str,
                "int": int,
                "float": float,
                "bool": bool,
                "dict": dict,
                "list": list,
                "set": set,
                "tuple": tuple,
                "zip": zip,
                "isinstance": isinstance,
                "Exception": Exception,
                "__import__": _coded_signal_import,
            }
        }
        local_scope: dict[str, Any] = {}
        try:
            exec(source_code, safe_globals, local_scope)
        except Exception as exc:
            raise RuntimeError(f"Coded Signal 代码执行失败: {_format_coded_signal_exception(source_code, exc)}") from exc
        safe_globals.update(local_scope)
        signal_fn = local_scope.get(entry_function) or safe_globals.get(entry_function)
        if not callable(signal_fn):
            raise RuntimeError(f"Coded Signal 未定义入口函数 `{entry_function}`。")
        try:
            result = signal_fn(inputs, dict(node.config), helpers)
        except Exception as exc:
            raise RuntimeError(f"Coded Signal 运行失败: {_format_coded_signal_exception(source_code, exc)}") from exc
        if not isinstance(result, Mapping):
            raise RuntimeError("Coded Signal 必须返回 dict。")
        if isinstance(result.get("data"), Mapping) and isinstance(result.get("type"), str):
            return dict(result)
        action = str(result.get("action") or "HOLD").upper()
        confidence = _coerce_float(result.get("confidence")) or (0.0 if action == "HOLD" else 0.5)
        reason = str(result.get("reason") or "coded_signal")
        wrapped = self._decision_result(action=action, confidence=confidence, latest=latest, reason=reason)
        if isinstance(wrapped.get("data"), Mapping):
            wrapped["data"] = {
                **dict(wrapped["data"]),
                **{key: value for key, value in result.items() if key not in {"type", "data"}},
            }
        return wrapped

    async def _execute_ee_signal_engine(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        features = inputs.get("features")
        analysis = inputs.get("analysis")
        latest = self._extract_feature_latest(features)
        base = await self._execute_signal_rule_engine(node, {"features": features}, _)
        decision = dict(base["data"]) if isinstance(base.get("data"), Mapping) else {}
        if isinstance(analysis, Mapping):
            analysis_data = analysis.get("data")
            if isinstance(analysis_data, Mapping):
                sentiment = str(analysis_data.get("sentiment") or analysis_data.get("regime") or "neutral")
                if sentiment in {"positive", "bullish"} and decision.get("action") == "BUY":
                    decision["confidence"] = min(0.95, (_coerce_float(decision.get("confidence")) or 0.7) + 0.1)
                if sentiment in {"negative", "bearish"} and decision.get("action") == "BUY":
                    decision["action"] = "HOLD"
                    decision["reason"] = "ee_signal_engine vetoed buy due to negative analysis"
        return {
            "type": "decision_result",
            "data": decision or self._decision_result(action="HOLD", confidence=0.3, latest=latest, reason="ee_signal_engine")["data"],
            "meta": {"engine": "ee"},
            "trace": {},
            "artifacts": {},
            "stats": {"signals": 1},
        }

    async def _execute_exit_ee_rule(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        rule_id = str(node.config.get("ruleId") or node.config.get("rule_id") or "").strip()
        layer = str(node.config.get("layer") or "").strip().lower()
        rule_type = str(node.config.get("type") or node.config.get("ruleType") or "").strip()
        if not rule_id or layer not in {"risk", "profit", "state"} or not rule_type:
            raise RuntimeError("Exit Engine rule requires node config `ruleId`, `layer`, and `type`.")
        raw_params = node.config.get("params") or {}
        params = dict(raw_params) if isinstance(raw_params, Mapping) else {}
        raw_runtime = node.config.get("runtime") or {}
        runtime = dict(raw_runtime) if isinstance(raw_runtime, Mapping) else {}

        def _payload(value: Any) -> dict[str, Any]:
            data = _unwrap_node_output_data(value)
            if isinstance(data, Mapping):
                latest = data.get("latest")
                if isinstance(latest, Mapping):
                    return {**dict(data), **dict(latest)}
                return dict(data)
            if isinstance(value, Mapping):
                return dict(value)
            return {}

        position_payload = _payload(inputs.get("position"))
        market_payload = _payload(inputs.get("market"))
        risk_payload = {
            **position_payload,
            **_payload(inputs.get("risk")),
        }
        state_payload = _payload(inputs.get("state"))
        signal_payload = _payload(inputs.get("signal"))

        symbol = str(position_payload.get("symbol") or market_payload.get("symbol") or "").strip()
        side = str(
            position_payload.get("side")
            or position_payload.get("positionSide")
            or position_payload.get("direction")
            or ""
        ).strip().lower()
        if side in {"buy", "long"}:
            side = "long"
        elif side in {"sell", "short"}:
            side = "short"
        quantity = (
            _coerce_float(position_payload.get("quantity"))
            or _coerce_float(position_payload.get("position"))
            or _coerce_float(position_payload.get("size"))
        )
        entry_price = (
            _coerce_float(position_payload.get("entryPrice"))
            or _coerce_float(position_payload.get("avgCost"))
            or _coerce_float(position_payload.get("averagePrice"))
        )
        if not symbol or side not in {"long", "short"} or quantity is None or quantity <= 0 or entry_price is None:
            raise RuntimeError("Exit Engine rule requires position symbol, side, quantity, and entryPrice.")

        price = (
            _coerce_float(market_payload.get("price"))
            or _coerce_float(market_payload.get("lastPrice"))
            or _coerce_float(market_payload.get("close"))
            or _coerce_float(position_payload.get("currentPrice"))
        )
        if price is None:
            raise RuntimeError("Exit Engine rule requires market price.")

        enabled_value = node.config.get("enabled", True)
        enabled = enabled_value if isinstance(enabled_value, bool) else str(enabled_value).strip().lower() not in {"0", "false", "no", "off"}
        spec = ExitEngineSpec.model_validate(
            {
                "schemaVersion": "ee.v2",
                "eeSpecId": node.config.get("eeSpecId") or f"workflow-node.{node.node_id}",
                "strategyEESpec": {
                    "runtime": runtime,
                    "layers": {
                        "risk": [
                            {
                                "ruleId": rule_id,
                                "layer": "risk",
                                "type": rule_type,
                                "enabled": enabled,
                                "params": params,
                            }
                        ]
                        if layer == "risk"
                        else [],
                        "profit": [
                            {
                                "ruleId": rule_id,
                                "layer": "profit",
                                "type": rule_type,
                                "enabled": enabled,
                                "params": params,
                            }
                        ]
                        if layer == "profit"
                        else [],
                        "state": [
                            {
                                "ruleId": rule_id,
                                "layer": "state",
                                "type": rule_type,
                                "enabled": enabled,
                                "params": params,
                            }
                        ]
                        if layer == "state"
                        else [],
                    },
                },
            }
        )
        state = str(state_payload.get("state") or "ACTIVE").strip().upper()
        confirmed_raw = market_payload.get("confirmedTimeframes") or market_payload.get("confirmed_timeframes") or []
        confirmed_timeframes = [confirmed_raw] if isinstance(confirmed_raw, str) else list(confirmed_raw) if isinstance(confirmed_raw, Sequence) and not isinstance(confirmed_raw, (bytes, bytearray)) else []
        signal_action = str(signal_payload.get("action") or "").strip().upper() or None
        signal_side = str(signal_payload.get("side") or "").strip().lower() or None
        if signal_action not in {"BUY", "SELL", "HOLD"}:
            signal_action = None
        if signal_side not in {"long", "short"}:
            signal_side = None

        context = EEContext(
            state=state,  # type: ignore[arg-type]
            position=EEPosition(
                symbol=symbol,
                side=side,  # type: ignore[arg-type]
                quantity=abs(quantity),
                entryPrice=entry_price,
                currentPrice=price,
                entryTime=position_payload.get("entryTime") or position_payload.get("entryTimestamp"),
                ownerRouteKey=position_payload.get("ownerRouteKey") or position_payload.get("routeKey"),
                entryRouteEpisodeId=position_payload.get("entryRouteEpisodeId") or position_payload.get("routeEpisodeId"),
            ),
            risk=EERiskState(
                initialStopPrice=_coerce_float(risk_payload.get("initialStopPrice")),
                initialRiskPoints=_coerce_float(risk_payload.get("initialRiskPoints")),
                currentStopPrice=_coerce_float(risk_payload.get("currentStopPrice")),
                currentTakeProfitPrice=_coerce_float(risk_payload.get("currentTakeProfitPrice")),
                currentRR=_coerce_float(risk_payload.get("currentRR")) or 0.0,
                unrealizedPnLPoints=_coerce_float(risk_payload.get("unrealizedPnLPoints")) or 0.0,
            ),
            stateMetrics=EEStateMetrics(
                holdingBars=max(_coerce_int(state_payload.get("holdingBars"), default=0), 0),
                holdingSeconds=max(_coerce_int(state_payload.get("holdingSeconds"), default=0), 0),
                mfePoints=_coerce_float(state_payload.get("mfePoints")) or 0.0,
                maePoints=_coerce_float(state_payload.get("maePoints")) or 0.0,
                highWatermark=_coerce_float(state_payload.get("highWatermark")),
                lowWatermark=_coerce_float(state_payload.get("lowWatermark")),
            ),
            triggeredRules=(
                dict(state_payload.get("triggeredRules"))
                if isinstance(state_payload.get("triggeredRules"), Mapping)
                else {}
            ),
            orders=dict(state_payload.get("orders")) if isinstance(state_payload.get("orders"), Mapping) else {},
            protectionStates=state_payload.get("protectionStates") or {},
        )
        market = EEMarketSnapshot(
            price=price,
            open=_coerce_float(market_payload.get("open")),
            high=_coerce_float(market_payload.get("high")),
            low=_coerce_float(market_payload.get("low")),
            volume=_coerce_float(market_payload.get("volume")),
            averageVolume=_coerce_float(market_payload.get("averageVolume")),
            timestamp=market_payload.get("timestamp") or market_payload.get("time"),
            timeframe=market_payload.get("timeframe") or market_payload.get("interval"),
            atr=_coerce_float(market_payload.get("atr")),
            barIndex=_coerce_int(market_payload.get("barIndex"), default=0) if market_payload.get("barIndex") is not None else None,
            isBarClose=bool(market_payload.get("isBarClose", market_payload.get("is_bar_close", False))),
            confirmedTimeframes=confirmed_timeframes,
            dataAgeSeconds=_coerce_float(market_payload.get("dataAgeSeconds")),
            signalAction=signal_action,  # type: ignore[arg-type]
            signalSide=signal_side,  # type: ignore[arg-type]
            signalRouteKey=signal_payload.get("routeKey"),
            signalRouteEpisodeId=signal_payload.get("routeEpisodeId"),
        )
        decision = evaluate_ee(spec, context, market)
        payload = decision.model_dump(mode="json", by_alias=True)
        return {
            "type": "exit_decision",
            "data": payload,
            "meta": {"exitRuleApplied": True, "ruleId": rule_id, "layer": layer},
            "trace": {
                "exitEngineRule": {
                    "ruleId": rule_id,
                    "layer": layer,
                    "type": rule_type,
                    "params": params,
                    "decision": payload,
                }
            },
            "artifacts": {},
            "stats": {"actions": 0 if payload.get("action", {}).get("type") == "NO_ACTION" else 1},
        }

    async def _execute_signal_guardrails(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        decision = inputs.get("decision")
        market = inputs.get("market")
        account = inputs.get("account")
        decision_data = _unwrap_node_output_data(decision)
        if not isinstance(decision_data, Mapping):
            raise RuntimeError("Signal guardrails requires decision_result input.")
        data = dict(decision_data)
        market_price = None
        market_snapshot = _unwrap_node_output_data(market)
        if isinstance(market_snapshot, Mapping):
            market_price = _coerce_float(market_snapshot.get("price"))
        account_positions = []
        account_snapshot = _unwrap_node_output_data(account)
        if isinstance(account_snapshot, Mapping):
            raw_positions = account_snapshot.get("positions")
            if isinstance(raw_positions, Sequence) and not isinstance(raw_positions, (str, bytes)):
                account_positions = [dict(item) for item in raw_positions if isinstance(item, Mapping)]
        active_positions = [item for item in account_positions if _is_active_account_position(item)]
        if market_price is not None:
            data["marketPrice"] = market_price
        return {
            "type": "decision_result",
            "data": data,
            "meta": {"guardrailsApplied": True},
            "trace": {},
            "artifacts": {},
            **_preserve_vector_signal_contract(decision),
            "stats": {
                "positions": len(active_positions),
                "rawPositions": len(account_positions),
                "activePositions": len(active_positions),
            },
        }

    async def _execute_trend_guardrails(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        decision = inputs.get("decision")
        decision_data = _unwrap_node_output_data(decision)
        if not isinstance(decision_data, Mapping):
            raise RuntimeError("Trend guardrails requires decision_result input.")
        signal_data = dict(decision_data)
        input_trace = (
            dict(decision.get("trace"))
            if isinstance(decision, Mapping) and isinstance(decision.get("trace"), Mapping)
            else {}
        )
        feature_values = inputs.get("featuresList")
        if not isinstance(feature_values, Sequence) or isinstance(feature_values, (str, bytes)):
            single_features = inputs.get("features")
            feature_values = [single_features] if single_features is not None else []
        else:
            feature_values = list(feature_values)
        higher_timeframe_features = list(feature_values)
        legacy_trend_features = inputs.get("trendFeaturesList") or inputs.get("trendFeatures")
        if isinstance(legacy_trend_features, Sequence) and not isinstance(legacy_trend_features, (str, bytes)):
            higher_timeframe_features.extend(legacy_trend_features)
        elif legacy_trend_features is not None:
            higher_timeframe_features.append(legacy_trend_features)
        decision_features = {
            "type": "feature_set",
            "data": {
                "latest": {
                    **signal_data,
                    "direction": (
                        signal_data.get("direction")
                        or signal_data.get("side")
                        or signal_data.get("action")
                    ),
                }
            },
        }

        result = evaluate_pre_entry_trend_risk(
            decision={
                "type": "decision_result",
                "data": dict(signal_data),
            },
            signal={
                "symbol": signal_data.get("symbol"),
                "side": signal_data.get("action"),
                "intendedQty": signal_data.get("quantity") or signal_data.get("targetQuantity") or 1.0,
                "timestamp": signal_data.get("timestamp"),
            },
            features=decision_features,
            trend_features=higher_timeframe_features,
            market=inputs.get("market"),
            execution=inputs.get("execution"),
            context=inputs.get("context") or inputs.get("account"),
            config=node.config,
        )
        data = dict(signal_data)
        data["preEntryRisk"] = result.to_payload()
        if result.decision == "block":
            data["blockedAction"] = signal_data.get("action")
            data["blockedSide"] = signal_data.get("side") or signal_data.get("action")
            data["action"] = "HOLD"
            data["reason"] = "trend_guardrails blocked entry"
        elif result.decision == "degrade":
            actions = result.actions
            configured_multiplier = _coerce_float(actions.get("max_position_multiplier"))
            multiplier = configured_multiplier if configured_multiplier is not None else 0.5
            data["quantityMultiplier"] = multiplier
            data["effectiveQuantity"] = result.effective_qty
            if actions.get("require_limit_order"):
                data["executionTarget"] = "limit"
            max_slippage = _coerce_float(actions.get("cancel_if_slippage_gt_ticks"))
            if max_slippage is not None:
                data["maxSlippageTicks"] = max_slippage
            ttl_seconds = _coerce_float(actions.get("ttl_seconds"))
            if ttl_seconds is not None:
                data["ttlSeconds"] = ttl_seconds
            data["reason"] = "trend_guardrails degraded entry"
        else:
            data["reason"] = data.get("reason") or "trend_guardrails allowed entry"
        contract = _preserve_vector_signal_contract(decision)
        # The scalar decision and actionable rows must carry the same gate.
        # Keep historical research rows intact: this evaluation describes only
        # the current decision, and entry protection must never suppress exits.
        current = _extract_runtime_signal_rows(decision)
        actionable = []
        for row in current:
            if str(row.get("action") or row.get("side") or "").upper() in {"BUY", "SELL", "LONG", "SHORT", "OPEN", "ENTRY"}:
                if result.decision == "block":
                    continue
                row = {**row, **{key: data[key] for key in (
                    "preEntryRisk", "quantityMultiplier", "effectiveQuantity",
                    "executionTarget", "maxSlippageTicks", "ttlSeconds",
                ) if key in data}}
            actionable.append(row)
        contract.update(runtimeSignals=actionable, latestSignal=actionable[-1] if actionable else None)
        data.update(contract)
        return {
            "type": "decision_result",
            "data": data,
            "meta": {"guardrailsApplied": True, "preEntryDecision": result.decision},
            "trace": {
                "reasons": result.reasons,
                "guardrailReasons": result.reasons,
                "inputRuleTrace": input_trace,
            },
            "artifacts": {},
            **contract,
            "stats": {
                "score": result.score,
                "allow": 1 if result.decision == "allow" else 0,
                "degrade": 1 if result.decision == "degrade" else 0,
                "block": 1 if result.decision == "block" else 0,
            },
        }

    async def _execute_runtime_risk_rule(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        decision = inputs.get("decision")
        decision_data = _unwrap_node_output_data(decision)
        if not isinstance(decision_data, Mapping):
            raise RuntimeError("Runtime risk rule requires decision_result input.")

        scope = str(node.config.get("scope") or "").strip()
        rule_type = str(node.config.get("type") or node.config.get("ruleType") or "").strip()
        rule_id = str(node.config.get("ruleId") or node.config.get("rule_id") or "").strip()
        if not rule_id or not scope or not rule_type:
            raise RuntimeError("Runtime risk rule requires node config `ruleId`, `scope`, and `type`.")
        raw_params = node.config.get("params") or node.config.get("config") or {}
        params = dict(raw_params) if isinstance(raw_params, Mapping) else {}
        rule = {
            "ruleId": rule_id,
            "type": rule_type,
            "params": params,
        }

        def _payload(value: Any) -> dict[str, Any]:
            data = _unwrap_node_output_data(value)
            if isinstance(data, Mapping):
                return dict(data)
            if isinstance(value, Mapping):
                return dict(value)
            return {}

        market_payload = _payload(inputs.get("market"))
        account_payload = _payload(inputs.get("account"))
        context_payload = _payload(inputs.get("context"))
        signal = {
            **market_payload,
            **account_payload,
            **context_payload,
            **dict(decision_data),
        }
        if "side" not in signal and signal.get("action"):
            signal["side"] = signal.get("action")
        if "price" not in signal:
            for key in ("entryPrice", "close", "marketPrice", "lastPrice"):
                if signal.get(key) is not None:
                    signal["price"] = signal.get(key)
                    break

        positions_by_symbol: dict[str, float] = {}
        for payload in (account_payload, context_payload):
            raw_positions = payload.get("positionsBySymbol") or payload.get("positions_by_symbol")
            if isinstance(raw_positions, Mapping):
                for symbol, quantity in raw_positions.items():
                    parsed_quantity = _coerce_float(quantity)
                    if parsed_quantity is not None:
                        positions_by_symbol[str(symbol)] = parsed_quantity
            raw_list = payload.get("positions")
            if isinstance(raw_list, Sequence) and not isinstance(raw_list, (str, bytes, bytearray)):
                for item in raw_list:
                    if not isinstance(item, Mapping):
                        continue
                    symbol = item.get("symbol") or item.get("ticker") or item.get("underlyingSymbol")
                    quantity = (
                        _coerce_float(item.get("position"))
                        or _coerce_float(item.get("quantity"))
                        or _coerce_float(item.get("netPosition"))
                        or _coerce_float(item.get("netQuantity"))
                    )
                    if symbol and quantity is not None:
                        positions_by_symbol[str(symbol)] = quantity

        configured_default_qty = _coerce_float(node.config.get("defaultQuantity"))
        signal_qty = (
            _coerce_float(signal.get("riskAdjustedQuantity"))
            or _coerce_float(signal.get("quantity"))
            or _coerce_float(signal.get("targetQuantity"))
            or _coerce_float(signal.get("intendedQty"))
            or _coerce_float(signal.get("size"))
        )
        default_quantity = configured_default_qty or signal_qty or 1.0
        symbols = [str(signal.get("symbol"))] if signal.get("symbol") else []

        result = evaluate_runtime_risk_rule(
            rule,
            scope=scope,
            signal=signal,
            default_quantity=default_quantity,
            symbols=symbols,
            positions_by_symbol=positions_by_symbol,
        )
        if result is None:
            raise RuntimeError(f"Runtime risk rule `{rule_type}` is not supported by shared risk runtime.")

        data = dict(decision_data)
        data["runtimeRisk"] = result
        data["preEntryRisk"] = result
        decision_status = str(result.get("decision") or "not_evaluated")
        adjustment = result.get("adjustment") if isinstance(result.get("adjustment"), Mapping) else {}
        if decision_status == "block":
            data["blockedAction"] = decision_data.get("action")
            data["blockedSide"] = decision_data.get("side") or decision_data.get("action")
            data["action"] = "HOLD"
            data["reason"] = result.get("reason") or "runtime risk rule blocked signal"
        elif decision_status == "degrade":
            effective_quantity = _coerce_float(adjustment.get("effectiveQuantity"))
            quantity_multiplier = _coerce_float(adjustment.get("quantityMultiplier"))
            if effective_quantity is not None:
                data["effectiveQuantity"] = effective_quantity
                data["quantity"] = effective_quantity
            if quantity_multiplier is not None:
                data["quantityMultiplier"] = quantity_multiplier
            data["reason"] = result.get("reason") or "runtime risk rule degraded signal"
        else:
            data["reason"] = data.get("reason") or result.get("reason") or "runtime risk rule allowed signal"

        return {
            "type": "decision_result",
            "data": data,
            "meta": {"runtimeRiskRuleApplied": True, "runtimeRiskDecision": decision_status},
            "trace": {
                "runtimeRiskRule": result,
                "inputRuleTrace": (
                    dict(decision.get("trace"))
                    if isinstance(decision, Mapping) and isinstance(decision.get("trace"), Mapping)
                    else {}
                ),
            },
            "artifacts": {},
            **_preserve_vector_signal_contract(decision),
            "stats": {
                "allow": 1 if decision_status == "allow" else 0,
                "degrade": 1 if decision_status == "degrade" else 0,
                "block": 1 if decision_status == "block" else 0,
                "notEvaluated": 1 if decision_status == "not_evaluated" else 0,
            },
        }

    async def _execute_volatility_range_gate(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        decision = inputs.get("decision")
        decision_data = _unwrap_node_output_data(decision)
        if not isinstance(decision_data, Mapping):
            raise RuntimeError("Volatility range gate requires decision_result input.")
        data = dict(decision_data)
        action = str(data.get("action") or data.get("side") or "HOLD").upper()
        config = dict(node.config or {})
        if action not in {"BUY", "SELL", "LONG", "SHORT"} or not _coerce_bool(config.get("enabled"), default=True):
            return {
                "type": "decision_result",
                "data": data,
                "meta": {"volatilityRangeGateApplied": False},
                "trace": {},
                "artifacts": {},
                **_preserve_vector_signal_contract(decision),
                "stats": {"allow": 1, "block": 0},
            }

        raw_bars = inputs.get("bars")
        if isinstance(raw_bars, Mapping):
            raw_data = raw_bars.get("data")
            if isinstance(raw_data, Mapping):
                raw_bars = raw_data.get("bars") or raw_data.get("rows") or raw_data
            else:
                raw_bars = raw_bars.get("bars") or raw_bars.get("rows")
        if not isinstance(raw_bars, Sequence) or isinstance(raw_bars, (str, bytes)):
            raise RuntimeError("Volatility range gate requires bars input.")
        bars = self._extract_bars_rows(raw_bars)
        if not bars:
            raise RuntimeError("Volatility range gate received empty bars input.")

        gate_result = evaluate_volatility_range_gate(bars, config, signal_timestamp=data.get("timestamp"))
        reasons = list(gate_result["reasons"])
        diagnostics = dict(gate_result["diagnostics"])
        from ..historical_runtime.causal_entry_observation import observe_executed_volatility
        observed_index = diagnostics.get('barIndex')
        if type(observed_index) is int and 0 <= observed_index < len(bars):
            observe_executed_volatility(node, data, diagnostics, bars[observed_index])


        data["volatilityRangeGate"] = {
            "decision": "block" if reasons else "allow",
            "reasons": reasons,
            "diagnostics": diagnostics,
        }
        if reasons:
            upstream_pre_entry = data.get("preEntryRisk")
            data["action"] = "HOLD"
            data["side"] = "HOLD"
            data["reason"] = "volatility_range_gate blocked entry"
            data["preEntryRisk"] = {
                "decision": "block",
                "source": "risk.volatility_range_gate",
                "reason": "low_volatility_compression",
                "reasons": reasons,
                "diagnostics": diagnostics,
                **({"upstream": dict(upstream_pre_entry)} if isinstance(upstream_pre_entry, Mapping) else {}),
            }
        return {
            "type": "decision_result",
            "data": data,
            "meta": {"volatilityRangeGateApplied": True, "preEntryDecision": "block" if reasons else "allow"},
            "trace": {"volatilityRangeGateReasons": reasons, "diagnostics": diagnostics},
            "artifacts": {},
            **_preserve_vector_signal_contract(decision),
            "stats": {"allow": 0 if reasons else 1, "block": 1 if reasons else 0},
        }

    async def _execute_conditional_router(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        config = dict(node.config or {})
        if config.get("version") != "conditional_router.v1":
            raise RuntimeError("control.conditional_router requires config.version `conditional_router.v1`.")
        if config.get("selectionMode") != "single_select":
            raise RuntimeError("control.conditional_router currently requires selectionMode `single_select`.")
        route_definitions = config.get("routes")
        if not isinstance(route_definitions, Sequence) or isinstance(route_definitions, (str, bytes)) or not route_definitions:
            raise RuntimeError("control.conditional_router requires at least one configured route.")

        routed_context = inputs.get("context")
        position_payload = inputs.get("position")
        position = _unwrap_node_output_data(position_payload) or {}
        candidates: list[tuple[int, int, str, Mapping[str, Any]]] = []
        for index, raw_route in enumerate(route_definitions):
            if not isinstance(raw_route, Mapping) or raw_route.get("enabled", True) is False:
                continue
            route_key = str(raw_route.get("routeKey") or "").strip()
            if not route_key:
                raise RuntimeError(f"control.conditional_router routes[{index}] requires routeKey.")
            condition = raw_route.get("when")
            if _condition_matches(routed_context, condition):
                candidates.append((_coerce_int(raw_route.get("priority"), default=0), -index, route_key, raw_route))
        candidates.sort(reverse=True, key=lambda item: (item[0], item[1]))
        default_route_key = str(config.get("defaultRouteKey") or "NO_ROUTE").strip() or "NO_ROUTE"
        candidate_route_key = candidates[0][2] if candidates else default_route_key

        quantity = _coerce_float(
            position.get("quantity")
            or position.get("netQuantity")
            or position.get("position")
        )
        is_flat = bool(position.get("isFlat")) if "isFlat" in position else not quantity
        owner_route_key = str(position.get("ownerRouteKey") or "").strip() or None
        position_routing = config.get("positionRouting") if isinstance(config.get("positionRouting"), Mapping) else {}
        pin_owner = (
            position_routing.get("ownership") == "entry_fill_route"
            and position_routing.get("whileOpen", "pin_owner") == "pin_owner"
        )
        if not is_flat and pin_owner:
            if not owner_route_key:
                effective_route_key = default_route_key
                mode = "OWNER_UNRESOLVED"
            else:
                effective_route_key = owner_route_key
                mode = "MANAGE_POSITION"
        else:
            effective_route_key = candidate_route_key
            mode = "NO_ROUTE" if candidate_route_key == default_route_key else "ENTRY_SCAN"

        context_data = _unwrap_node_output_data(routed_context) or {}
        timestamp = (
            context_data.get("timestamp")
            or (_unwrap_node_output_data(context_data.get("latest")) or {}).get("timestamp")
            or context.variables.get("timestamp")
        )
        existing_episode = str(position.get("entryRouteEpisodeId") or "").strip() or None
        route_episode_id = (
            None
            if mode == "OWNER_UNRESOLVED"
            else existing_episode or "route-" + hashlib.sha256(
                f"{context.workflow.workflow_id}|{effective_route_key}|{timestamp or ''}".encode("utf-8")
            ).hexdigest()[:16]
        )
        data = {
            "timestamp": timestamp,
            "mode": mode,
            "candidateRouteKey": candidate_route_key,
            "effectiveRouteKey": effective_route_key,
            "positionOwnerRouteKey": owner_route_key,
            "routeChanged": bool(owner_route_key and candidate_route_key != owner_route_key),
            "routeEpisodeId": route_episode_id,
            "entryAllowed": is_flat and mode == "ENTRY_SCAN",
            "managePosition": not is_flat,
            "ownerResolved": is_flat or bool(owner_route_key),
            "diagnostic": "position_owner_unresolved" if mode == "OWNER_UNRESOLVED" else None,
            "context": routed_context,
        }
        return {
            "type": "route_context",
            "data": data,
            "meta": {"selectionMode": "single_select", "routeCount": len(route_definitions)},
            "trace": {
                "matchedRouteKeys": [item[2] for item in candidates],
                "candidateRouteKey": candidate_route_key,
                "effectiveRouteKey": effective_route_key,
                "diagnostic": data["diagnostic"],
            },
            "artifacts": {},
            "stats": {
                "matchedRoutes": len(candidates),
                "activeRoutes": 0 if mode in {"NO_ROUTE", "OWNER_UNRESOLVED"} else 1,
                "ownerResolved": 1 if data["ownerResolved"] else 0,
            },
        }

    @staticmethod
    def _decision_with_route_provenance(
        decision: Mapping[str, Any],
        *,
        route_key: str,
        route_episode_id: str | None,
        producer_node_id: str | None,
    ) -> dict[str, Any]:
        result = dict(decision)
        data = dict(_unwrap_node_output_data(decision) or {})
        provenance = {
            "routeKey": route_key,
            "routeEpisodeId": route_episode_id,
            "producerNodeId": producer_node_id,
        }
        data.update({key: value for key, value in provenance.items() if value is not None})
        result["data"] = data
        for container in (result, data):
            for key in ("signals", "runtimeSignals"):
                rows = container.get(key)
                if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
                    container[key] = [
                        {**dict(row), **{field: value for field, value in provenance.items() if value is not None}}
                        for row in rows
                        if isinstance(row, Mapping)
                    ]
            latest = container.get("latestSignal")
            if isinstance(latest, Mapping):
                container["latestSignal"] = {
                    **dict(latest),
                    **{field: value for field, value in provenance.items() if value is not None},
                }
        return result

    async def _execute_route_merge(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        if node.config.get("version") != "route_merge.v1":
            raise RuntimeError("decision.route_merge requires config.version `route_merge.v1`.")
        route_context = _unwrap_node_output_data(inputs.get("routeContext"))
        if not isinstance(route_context, Mapping):
            raise RuntimeError("decision.route_merge requires routeContext.")
        effective_route_key = str(route_context.get("effectiveRouteKey") or "").strip()
        route_episode_id = str(route_context.get("routeEpisodeId") or "").strip() or None

        aliases = inputs.get("decisionsByAlias")
        aliased_decisions = {
            str(key): value
            for key, value in aliases.items()
            if isinstance(aliases, Mapping) and isinstance(value, Mapping)
        } if isinstance(aliases, Mapping) else {}
        if effective_route_key in aliased_decisions:
            active: list[tuple[str | None, Mapping[str, Any]]] = [(effective_route_key, aliased_decisions[effective_route_key])]
        elif aliased_decisions:
            active = list(aliased_decisions.items())
        else:
            raw_list = inputs.get("decisionsList")
            candidates = raw_list if isinstance(raw_list, Sequence) and not isinstance(raw_list, (str, bytes)) else [inputs.get("decisions")]
            active = [(None, item) for item in candidates if isinstance(item, Mapping)]

        if len(active) > 1:
            raise RuntimeError("decision.route_merge received more than one active route decision.")
        if not active:
            return {
                "type": "decision_result",
                "data": {
                    "action": "HOLD",
                    "side": "HOLD",
                    "reason": "no_active_route_decision",
                    "routeKey": effective_route_key or None,
                    "routeEpisodeId": route_episode_id,
                },
                "meta": {"routeMerge": True, "activeRoutes": 0},
                "trace": {"routeContext": dict(route_context)},
                "artifacts": {},
                "signals": [],
                "runtimeSignals": [],
                "latestSignal": None,
                "stats": {"activeRoutes": 0},
            }
        alias, decision = active[0]
        route_key = alias or effective_route_key
        if not route_key:
            raise RuntimeError("decision.route_merge cannot determine routeKey for active decision.")
        source_nodes_by_alias = inputs.get("decisionsSourceNodeByAlias")
        source_node_id = (
            str(source_nodes_by_alias.get(alias) or "").strip()
            if alias and isinstance(source_nodes_by_alias, Mapping)
            else ""
        )
        return self._decision_with_route_provenance(
            decision,
            route_key=route_key,
            route_episode_id=route_episode_id,
            producer_node_id=(
                str((_unwrap_node_output_data(decision) or {}).get("producerNodeId") or "").strip()
                or source_node_id
                or alias
                or None
            ),
        )

    async def _execute_position_ownership_gate(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        _: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        if node.config.get("version") != "position_ownership_gate.v1":
            raise RuntimeError("control.position_ownership_gate requires config.version `position_ownership_gate.v1`.")
        decision = inputs.get("decision")
        decision_data = _unwrap_node_output_data(decision)
        position = _unwrap_node_output_data(inputs.get("position"))
        route_context = _unwrap_node_output_data(inputs.get("routeContext"))
        if not isinstance(decision, Mapping) or not isinstance(decision_data, Mapping):
            raise RuntimeError("Position ownership gate requires decision_result input.")
        if not isinstance(position, Mapping) or not isinstance(route_context, Mapping):
            raise RuntimeError("Position ownership gate requires position and routeContext inputs.")

        data = dict(decision_data)
        action = str(data.get("action") or data.get("side") or "HOLD").upper()
        intent = str(data.get("intent") or action).upper()
        signal_role = str(data.get("signalRole") or "").upper()
        route_key = str(data.get("routeKey") or "").strip()
        producer_node_id = str(data.get("producerNodeId") or "").strip()
        route_episode_id = str(data.get("routeEpisodeId") or "").strip()
        metadata = data.get("metadata") if isinstance(data.get("metadata"), Mapping) else {}
        signal_source = str(data.get("source") or metadata.get("source") or "").strip().lower()
        quantity = _coerce_float(position.get("quantity") or position.get("netQuantity") or position.get("position"))
        is_flat = bool(position.get("isFlat")) if "isFlat" in position else not quantity
        owner_route_key = str(position.get("ownerRouteKey") or "").strip()
        effective_route_key = str(route_context.get("effectiveRouteKey") or "").strip()
        position_side = str(position.get("side") or "").strip().lower()
        signal_side = "long" if action in {"BUY", "LONG", "EXIT_SHORT"} else "short" if action in {"SELL", "SHORT", "EXIT_LONG"} else ""
        is_exit = (
            signal_role in {"EXIT", "REDUCE"}
            or intent in {"CLOSE", "EXIT", "EXIT_LONG", "EXIT_SHORT", "REVERSE"}
            or (not is_flat and signal_side and position_side and signal_side != position_side)
        )
        safety_bypass = is_exit and signal_source in _OWNERSHIP_SAFETY_BYPASS_SOURCES
        if action != "HOLD" and not safety_bypass:
            missing_provenance = [
                field
                for field, value in (
                    ("routeKey", route_key),
                    ("producerNodeId", producer_node_id),
                    ("routeEpisodeId", route_episode_id),
                )
                if not value
            ]
            if missing_provenance:
                raise RuntimeError(
                    "Position ownership requires non-HOLD route signals to include "
                    + ", ".join(missing_provenance)
                    + "."
                )

        allowed = action == "HOLD"
        reason = "hold"
        if action != "HOLD" and is_flat:
            allowed = not is_exit and bool(route_key) and route_key == effective_route_key
            reason = "entry_route_match" if allowed else "entry_route_mismatch"
        elif action != "HOLD":
            if safety_bypass:
                allowed = True
                reason = f"safety_bypass:{signal_source}"
            else:
                allowed = is_exit and bool(route_key) and bool(owner_route_key) and route_key == owner_route_key
                reason = "exit_owner_match" if allowed else "exit_owner_mismatch"

        data["ownershipGate"] = {
            "decision": "allow" if allowed else "block",
            "reason": reason,
            "signalRouteKey": route_key or None,
            "effectiveRouteKey": effective_route_key or None,
            "ownerRouteKey": owner_route_key or None,
            "safetyBypass": safety_bypass,
            "signalSource": signal_source or None,
        }
        if allowed:
            result = dict(decision)
            result["data"] = data
            result["meta"] = {**dict(result.get("meta") or {}), "positionOwnershipGate": "allow"}
            return result
        data["blockedAction"] = action
        data["action"] = "HOLD"
        data["side"] = "HOLD"
        data["reason"] = reason
        result = dict(decision)
        result["data"] = data
        result["meta"] = {**dict(result.get("meta") or {}), "positionOwnershipGate": "block"}
        for container in (result, data):
            container["signals"] = []
            container["runtimeSignals"] = []
            container["latestSignal"] = None
        return result

    async def _execute_trade_signal_batch(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        decision = inputs.get("decision")
        data = _unwrap_node_output_data(decision)
        if not isinstance(decision, Mapping) and not isinstance(data, Mapping):
            raise RuntimeError("Trade signal batch requires decision_result input.")
        if not isinstance(data, Mapping):
            raise RuntimeError("Trade signal batch requires decision_result.data.")
        action = str(data.get("action") or "HOLD").upper()
        timestamp = _timestamp_to_iso(data.get("timestamp")) or datetime.now(UTC).isoformat()
        decision_trace = (
            dict(decision.get("trace"))
            if isinstance(decision, Mapping) and isinstance(decision.get("trace"), Mapping)
            else {}
        )
        decision_meta = (
            dict(decision.get("meta"))
            if isinstance(decision, Mapping) and isinstance(decision.get("meta"), Mapping)
            else {}
        )
        runtime_mode = (
            str(context.variables.get("runtimeMode") or context.workflow.execution_profile.mode or "").strip().lower()
            if context is not None
            else ""
        )
        if runtime_mode in {"backtest", "research", "replay"}:
            passthrough_rows = _extract_signal_rows(decision)
            engine_name = str(decision_meta.get("engine") or "").strip()
            has_signal_rows_contract = False
            if isinstance(decision, Mapping) and "signals" in decision:
                has_signal_rows_contract = True
            if isinstance(data, Mapping) and "signals" in data:
                has_signal_rows_contract = True
            if runtime_mode == "backtest" and engine_name == "signal_rule_engine_dsl_v1" and not has_signal_rows_contract:
                raise RuntimeError(
                    "execution.trade_signal_batch expected vectorized signal rows from "
                    "decision.signal_rule_engine in backtest mode."
                )
        else:
            passthrough_rows = _extract_runtime_signal_rows(decision)

        def normalize_signal(raw: Mapping[str, Any]) -> dict[str, Any]:
            row = dict(raw)
            row_action = str(row.get("action") or row.get("side") or action or "HOLD").upper()
            row["action"] = row_action
            row["side"] = row.get("side") or ("long" if row_action in {"BUY", "EXIT_SHORT"} else "short" if row_action in {"SELL", "EXIT_LONG"} else row_action)
            row["timestamp"] = _timestamp_to_iso(row.get("timestamp") or row.get("time")) or timestamp
            if "entryPrice" not in row and "price" in row:
                row["entryPrice"] = row.get("price")
            return row

        signals = [
            normalize_signal(item)
            for item in passthrough_rows
            if str(item.get("action") or item.get("side") or "").upper() not in {"", "HOLD"}
        ]
        if not passthrough_rows:
            signal = {
                "symbol": data.get("symbol"),
                "action": action,
                "side": action,
                "timestamp": timestamp,
                "entryPrice": data.get("entryPrice") or data.get("price"),
                "reason": data.get("reason"),
                "confidence": data.get("confidence"),
            }
            for key in (
                "signalId",
                "routeKey",
                "routeEpisodeId",
                "producerNodeId",
                "signalRole",
                "intent",
                "source",
                "ownershipBypassReason",
                "contract",
                "direction",
                "secType",
                "underlyingSymbol",
                "executionTarget",
                "metadata",
                "limitPrice",
                "effectiveQuantity",
                "quantityMultiplier",
                "maxSlippageTicks",
                "ttlSeconds",
                "preEntryRisk",
            ):
                if key in data:
                    signal[key] = data.get(key)
            signals = [] if action == "HOLD" else [signal]
        # Historical research/replay rows remain available to historical
        # consumers. Only the upstream runtime contract is actionable now;
        # copying history here promotes every old entry/exit into a new signal.
        runtime_signals = [
            normalize_signal(item)
            for item in _extract_runtime_signal_rows(decision)
            if str(item.get("action") or item.get("side") or "").upper() not in {"", "HOLD"}
        ] if runtime_mode in {"research", "replay"} else list(signals)
        ownership_enabled = any(
            candidate.type == "control.conditional_router"
            and isinstance(candidate.config.get("positionRouting"), Mapping)
            and candidate.config["positionRouting"].get("ownership") == "entry_fill_route"
            for candidate in context.workflow.nodes
        )
        if ownership_enabled:
            for signal in signals:
                source = str(
                    signal.get("source")
                    or ((signal.get("metadata") or {}).get("source") if isinstance(signal.get("metadata"), Mapping) else "")
                    or ""
                ).strip().lower()
                if source in _OWNERSHIP_SAFETY_BYPASS_SOURCES:
                    continue
                missing = [
                    key
                    for key in ("routeKey", "producerNodeId", "routeEpisodeId")
                    if not str(signal.get(key) or "").strip()
                ]
                if missing:
                    raise RuntimeError(
                        "Routed trade signal is missing required provenance: " + ", ".join(missing) + "."
                    )
        latest_signal = (signals[-1] if signals else None) if runtime_mode == "backtest" else (
            runtime_signals[-1] if runtime_signals else None
        )
        summary = {
            "symbol": data.get("symbol"),
            "action": action,
            "reason": data.get("reason"),
            "confidence": data.get("confidence"),
            "entryPrice": data.get("entryPrice") or data.get("price"),
            "timestamp": timestamp,
            "signals": len(signals),
        }
        if decision_trace:
            summary["ruleTrace"] = decision_trace
        if decision_meta:
            summary["decisionMeta"] = decision_meta
        if isinstance(data.get("preEntryRisk"), Mapping):
            summary["preEntryRisk"] = dict(data["preEntryRisk"])
        return {
            "type": "trade_signal_batch",
            "data": {"signals": signals, "runtimeSignals": runtime_signals, "latestSignal": latest_signal},
            "meta": {"count": len(signals)},
            "trace": decision_trace,
            "artifacts": {},
            "stats": {"signals": len(signals)},
            "signals": signals,
            "runtimeSignals": runtime_signals,
            "latestSignal": latest_signal,
            "summary": summary,
        }

    async def _execute_account_positions(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        config = dict(node.config)
        raw_positions = context.inputs.get(node.node_id) or context.inputs.get("positions") or config.get("positions") or []
        positions = [dict(item) for item in raw_positions if isinstance(item, Mapping)] if isinstance(raw_positions, Sequence) and not isinstance(raw_positions, (str, bytes)) else []
        return {
            "type": "market_snapshot",
            "data": {"positions": positions, "accountId": config.get("accountId")},
            "meta": {"snapshotType": "account_positions"},
            "trace": {},
            "artifacts": {},
            "stats": {"positions": len(positions)},
        }

    async def _execute_execution_feedback(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        if (context.workflow.workflow_config.stateful is not True
                or context.workflow.workflow_config.evaluation_mode != "stateful_bar"):
            raise ValueError("execution_feedback_stateful_runtime_required")
        if dict(node.config) != {"version": EXECUTION_FEEDBACK_VERSION}:
            raise ValueError("execution_feedback_config_invalid")
        if context.variables.get("runtimeMode") in {"live", "paper"}:
            raise ValueError("execution_feedback_runtime_unsupported")
        snapshot = context.inputs.get(EXECUTION_FEEDBACK_INPUT_KEY)
        if not isinstance(snapshot, ExecutionFeedbackSnapshot):
            raise ValueError("execution_feedback_provider_unavailable")
        expected_hash = (context.variables.get("__executionFeedbackWorkflowHash__")
                         if context.variables.get("__executionFeedbackTrustedContext__") is _TRUSTED_EXECUTION_FEEDBACK_CONTEXT
                         else None)
        if expected_hash is None:
            expected_hash = execution_feedback_workflow_hash(context.workflow)
        if snapshot.scope.workflow_hash != expected_hash:
            raise ValueError("execution_feedback_workflow_scope_mismatch")
        symbol = str(context.variables.get("symbol") or context.workflow.execution_profile.symbol or "").upper()
        timeframe = str(context.variables.get("timeframe") or context.workflow.execution_profile.timeframe or "")
        if (snapshot.scope.symbol != symbol
                or normalize_workflow_timeframe_token(snapshot.scope.timeframe) != normalize_workflow_timeframe_token(timeframe)):
            raise ValueError("execution_feedback_scope_mismatch")
        bar = context.inputs.get("bar")
        if not isinstance(bar, Mapping):
            raise ValueError("execution_feedback_primary_clock_missing")
        try:
            timestamp = bar.get("timestamp") or bar.get("time")
            stamp = timestamp if isinstance(timestamp, datetime) else datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
            if stamp.tzinfo is None or stamp.utcoffset() is None:
                raise ValueError("timezone required")
            if stamp.astimezone(UTC).isoformat() != snapshot.timestamp:
                raise ValueError("timestamp mismatch")
        except (TypeError, ValueError) as exc:
            raise ValueError("execution_feedback_primary_clock_mismatch") from exc
        if bar.get("symbol") and str(bar["symbol"]).upper() != symbol:
            raise ValueError("execution_feedback_primary_symbol_mismatch")
        return snapshot.to_feature_set()

    async def _execute_position_context(
        self,
        node: StrategyStudioWorkflowNode,
        _: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        raw = (
            context.inputs.get(node.node_id)
            or context.inputs.get("positionContext")
            or context.inputs.get("position")
            or node.config.get("position")
        )
        if isinstance(raw, Mapping) and isinstance(raw.get("data"), Mapping):
            raw = raw.get("data")
        symbol = str(
            node.config.get("symbol")
            or context.variables.get("symbol")
            or context.workflow.execution_profile.symbol
            or ""
        ).strip().upper()
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            positions = [item for item in raw if isinstance(item, Mapping)]
            raw = next(
                (
                    item
                    for item in positions
                    if not symbol or str(item.get("symbol") or "").strip().upper() == symbol
                ),
                None,
            )
        position = dict(raw) if isinstance(raw, Mapping) else {}
        quantity = _coerce_float(
            position.get("quantity")
            or position.get("netQuantity")
            or position.get("position")
        )
        is_flat = bool(position.get("isFlat")) if "isFlat" in position else not quantity
        data = {
            **position,
            "symbol": str(position.get("symbol") or symbol).strip().upper(),
            "isFlat": is_flat,
            "side": None if is_flat else str(position.get("side") or "").strip().lower() or None,
            "quantity": 0.0 if is_flat else abs(float(quantity or 0.0)),
            "ownerRouteKey": None if is_flat else str(position.get("ownerRouteKey") or "").strip() or None,
            "entryRouteEpisodeId": None if is_flat else str(position.get("entryRouteEpisodeId") or "").strip() or None,
            "entryProducerNodeId": None if is_flat else str(position.get("entryProducerNodeId") or "").strip() or None,
            "ownerResolved": is_flat or bool(str(position.get("ownerRouteKey") or "").strip()),
        }
        return {
            "type": "position_context",
            "data": data,
            "meta": {"snapshotType": "position_context"},
            "trace": {},
            "artifacts": {},
            "stats": {"positions": 0 if is_flat else 1, "ownerResolved": bool(data["ownerResolved"])},
        }

    def _extract_bars_rows(self, payload: Any, *, preserve_event_order: bool = False) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
            rows = [dict(item) for item in payload if isinstance(item, Mapping)]
        elif isinstance(payload, Mapping):
            data = payload.get("data")
            if isinstance(data, Mapping):
                bars = data.get("bars")
                if isinstance(bars, Sequence) and not isinstance(bars, (str, bytes)):
                    rows = [dict(item) for item in bars if isinstance(item, Mapping)]
                data_rows = data.get("rows")
                if not rows and isinstance(data_rows, Sequence) and not isinstance(data_rows, (str, bytes)):
                    rows = [dict(item) for item in data_rows if isinstance(item, Mapping)]
            artifacts = payload.get("artifacts")
            if not rows and isinstance(artifacts, Mapping):
                bars = artifacts.get("bars")
                if isinstance(bars, Sequence) and not isinstance(bars, (str, bytes)):
                    rows = [dict(item) for item in bars if isinstance(item, Mapping)]
            payload_rows = payload.get("bars")
            if not rows and isinstance(payload_rows, Sequence) and not isinstance(payload_rows, (str, bytes)):
                rows = [dict(item) for item in payload_rows if isinstance(item, Mapping)]
        return rows if preserve_event_order else _sort_bars_chronologically(rows)

    def _extract_feature_latest(self, payload: Any) -> dict[str, Any]:
        if isinstance(payload, Mapping):
            latest = payload.get("latest")
            if isinstance(latest, Mapping):
                merged = dict(latest)
                symbol = payload.get("symbol")
                if symbol is not None and merged.get("symbol") is None:
                    merged["symbol"] = symbol
                return merged
            data = payload.get("data")
            if isinstance(data, Mapping):
                latest = data.get("latest")
                if isinstance(latest, Mapping):
                    merged = dict(latest)
                    symbol = data.get("symbol")
                    if symbol is None:
                        symbol = payload.get("symbol")
                    if symbol is not None and merged.get("symbol") is None:
                        merged["symbol"] = symbol
                    return merged
        return {}

    def _extract_feature_rows(self, payload: Any) -> list[dict[str, Any]]:
        if isinstance(payload, Mapping):
            # Workflow edges commonly pass `$.data` directly.  In that case
            # the feature payload itself (rather than the outer node result)
            # contains featureRows/features.  Accept both shapes so the
            # state machine does not report a false "requires a new feature
            # row" failure on the first bar.
            rows = payload.get("featureRows") or payload.get("features")
            if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
                return [dict(item) for item in rows if isinstance(item, Mapping)]
            data = payload.get("data")
            if isinstance(data, Mapping):
                rows = data.get("featureRows") or data.get("features")
                if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
                    return [dict(item) for item in rows if isinstance(item, Mapping)]
            artifacts = payload.get("artifacts")
            if isinstance(artifacts, Mapping):
                rows = artifacts.get("featureRows")
                if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
                    return [dict(item) for item in rows if isinstance(item, Mapping)]
        return []

    def _decision_result(
        self,
        *,
        action: str,
        confidence: float,
        latest: Mapping[str, Any],
        reason: str,
        timestamp: Any | None = None,
        trace: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        resolved_timestamp = (
            _timestamp_to_iso(timestamp)
            or _timestamp_to_iso(latest.get("timestamp"))
            or _timestamp_to_iso(latest.get("time"))
            or _timestamp_to_iso(latest.get("end"))
            or datetime.now(UTC).isoformat()
        )
        contract_identity = _extract_contract_identity(latest)
        metadata = {"engine": "rules"}
        if contract_identity:
            metadata["contractIdentity"] = contract_identity
        return {
            "type": "decision_result",
            "data": {
                "symbol": latest.get("symbol"),
                "action": action,
                "confidence": confidence,
                "price": latest.get("close"),
                "entryPrice": latest.get("close"),
                "timestamp": resolved_timestamp,
                "reason": reason,
                **contract_identity,
            },
            "meta": metadata,
            "trace": dict(trace or {}),
            "artifacts": {},
            "stats": {"signals": 0 if action == "HOLD" else 1},
        }

    async def _load_bars_from_api(
        self,
        *,
        symbol: str | None,
        timeframe: str,
        start: datetime,
        end: datetime,
        source: str | None = "cache",
    ) -> list[dict[str, Any]]:
        if not self._market_data_api_available():
            return []
        interval_seconds = _interval_seconds(timeframe)
        request_end = end
        if interval_seconds >= 86400 and _is_cme_index_future_symbol(symbol):
            # IB daily bars use a provider timestamp that can be later than
            # their explicit session boundary. Query one interval beyond the
            # evaluation time, then retain only bars whose actual end closed.
            request_end = end + timedelta(seconds=interval_seconds)
        response = await self._market_data_client.fetch_historical(
            symbol=symbol or "",
            timeframe=timeframe,
            start=start,
            end=request_end,
            source=source,
            schedule_backfill=False,
        )
        bars = _bars_to_dicts(response.items)
        interval = timedelta(seconds=max(interval_seconds, 1))
        closed: list[dict[str, Any]] = []
        for bar in bars:
            if bar.get("is_closed") is False:
                continue
            timestamp = _parse_timestamp(bar.get("timestamp") or bar.get("time"))
            start_at = _parse_timestamp(bar.get("start")) or timestamp
            end_at = _parse_timestamp(bar.get("end"))
            if start_at is None:
                continue
            if end_at is None:
                end_at = start_at + interval
            elif start_at + interval != end_at:
                continue
            if end_at <= end:
                closed.append(bar)
        return closed

    def _market_data_api_available(self) -> bool:
        client = self._market_data_client
        if client is None:
            return False
        base_url = getattr(client, "base_url", None)
        if isinstance(base_url, str):
            return bool(base_url.strip())
        return True

    async def _load_required_bars_from_api(
        self,
        *,
        symbol: str | None,
        timeframe: str,
        start: datetime,
        end: datetime,
        required_lookback: int,
        interval_seconds: int,
        required_history: HistoryRequirement | None = None,
        source: str | None = None,
    ) -> list[dict[str, Any]]:
        history_requirement = required_history or HistoryRequirement()

        def history_ready(rows: Sequence[Mapping[str, Any]]) -> bool:
            if len(rows) < required_lookback:
                return False
            if not history_requirement.has_calendar_windows:
                return True
            return HistoryCoveragePlanner().evaluate(
                tuple(rows),
                history_requirement,
            ).ready

        window_seconds = max(
            int((end - start).total_seconds()),
            _history_window_seconds_for_bars(required_lookback, interval_seconds),
        )
        merged = await self._load_bars_from_api(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            source=source,
        )
        if history_ready(merged):
            return merged

        cursor_end = end
        interval_delta = timedelta(seconds=max(interval_seconds, 1))
        comparable_sessions = max(
            (
                window.minimum_comparable_sessions or window.sessions
                for window in history_requirement.calendar_windows
            ),
            default=0,
        )
        max_pages = max(
            12,
            min(48, max(int(required_lookback / 20) + 8, comparable_sessions * 2 + 8)),
        )
        empty_pages = 0
        for _ in range(max_pages):
            timestamps = [_bar_timestamp(item) for item in merged]
            earliest = min((item for item in timestamps if item is not None), default=None)
            if earliest is not None:
                cursor_end = earliest - interval_delta
            else:
                cursor_end = cursor_end - timedelta(seconds=window_seconds)
            cursor_start = cursor_end - timedelta(seconds=window_seconds)
            if cursor_start >= cursor_end:
                break
            previous = await self._load_bars_from_api(
                symbol=symbol,
                timeframe=timeframe,
                start=cursor_start,
                end=cursor_end,
                source=source,
            )
            if previous:
                before_count = len(merged)
                merged = _merge_bars_by_timestamp(previous, merged)
                if history_ready(merged):
                    return merged
                if len(merged) == before_count:
                    empty_pages += 1
                else:
                    empty_pages = 0
            else:
                empty_pages += 1
                cursor_end = cursor_start
            if empty_pages >= 10:
                break
        return merged

    async def _load_bars_from_local_cache(
        self,
        *,
        symbol: str | None,
        timeframe: str,
        start: datetime,
        end: datetime,
        use_latest_cached_history: bool = False,
    ) -> list[dict[str, Any]]:
        if not symbol:
            return []
        provider = self._get_local_bar_provider()
        if provider is None:
            return []
        try:
            rows = await provider.fetch_bars(symbol, timeframe, start=start, end=end)
        except DataUnavailableError as exc:
            # A designer research run has no explicit historical date range.  When
            # its recent window lands outside a weekend/holiday or an older local
            # cache, preview the latest cached bars rather than reporting an empty
            # successful market-bars node. Backtest and runtime modes keep their
            # requested window strict.
            if not use_latest_cached_history or exc.reason != "window_empty":
                return []
            try:
                rows = await provider.fetch_bars(symbol, timeframe, end=end)
            except (DataUnavailableError, ImportError):
                return []
        except ImportError:
            return []
        normalized: list[dict[str, Any]] = []
        for row in rows:
            timestamp = row.get("timestamp")
            normalized.append(
                {
                    "symbol": row.get("symbol", symbol),
                    "timestamp": timestamp.isoformat() if isinstance(timestamp, datetime) else timestamp,
                    "time": timestamp.isoformat() if isinstance(timestamp, datetime) else timestamp,
                    "open": row.get("open"),
                    "high": row.get("high"),
                    "low": row.get("low"),
                    "close": row.get("close"),
                    "volume": row.get("volume"),
                }
            )
        return normalized

    def _get_local_bar_provider(self) -> HistoricalDataProvider | None:
        if self._local_bar_provider is not None:
            return self._local_bar_provider
        base_path = os.environ.get("MARKET_DATA_PERSISTENCE_BASE_PATH", "data/market-data").strip() or "data/market-data"
        bars_subdir = os.environ.get("MARKET_DATA_PERSISTENCE_BARS_SUBDIR", "").strip()
        if bars_subdir:
            base_path = os.path.join(base_path, bars_subdir)
        try:
            self._local_bar_provider = HistoricalDataProvider(base_path=base_path)
        except ImportError:
            self._local_bar_provider = None
        return self._local_bar_provider

    def _required_history_for_node(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        node_id: str,
    ) -> HistoryRequirement:
        outgoing_by_source: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for edge in workflow.edges:
            outgoing_by_source[edge.from_node_id].append((edge.to_node_id, edge.to_input_key))
        nodes_by_id = {node.node_id: node for node in workflow.nodes}

        def _required_for_target(
            target_id: str,
            via_input_key: str,
            visited: set[str],
        ) -> HistoryRequirement:
            if target_id in visited:
                return HistoryRequirement()
            visited = {*visited, target_id}
            target = nodes_by_id.get(target_id)
            if target is None:
                return HistoryRequirement()
            required = 0
            typed_required = HistoryRequirement()
            if target.type in {"feature.indicator_pack", "feature.computation_transform"}:
                try:
                    typed_required = typed_required.union(
                        compile_runtime_computation_plan(target.config).required_history
                    )
                except ComputationConfigError:
                    pass
            history_scale = 1
            if target.type == "feature.volume_profile":
                try:
                    profile_spec = compile_volume_profile_config(target.config)
                    profile_required = profile_spec.required_anchor_bars
                    if via_input_key == "distributionBars":
                        anchor_edge = next(
                            (
                                edge
                                for edge in workflow.edges
                                if edge.to_node_id == target.node_id and edge.to_input_key == "anchorBars"
                            ),
                            None,
                        )
                        anchor_node = nodes_by_id.get(anchor_edge.from_node_id) if anchor_edge is not None else None
                        source_node = nodes_by_id.get(node_id)
                        anchor_seconds = workflow_timeframe_seconds(anchor_node.config.get("timeframe")) if anchor_node else None
                        distribution_seconds = workflow_timeframe_seconds(source_node.config.get("timeframe")) if source_node else None
                        if anchor_seconds and distribution_seconds and anchor_seconds % distribution_seconds == 0:
                            history_scale = anchor_seconds // distribution_seconds
                    required = max(required, profile_required)
                except PriceDistributionError:
                    pass
            if target.type == "feature.rolling_statistics":
                config = dict(target.config)
                required = max(
                    required,
                    _coerce_int(config.get("window"), default=2),
                    _coerce_int(config.get("minimumPeriods"), default=2),
                )
            if target.type == "feature.market_regime_classifier":
                try:
                    required = max(required, compile_market_regime_config(target.config).required_lookback)
                except ValueError:
                    pass
            if target.type == "feature.state_machine":
                try:
                    required = max(
                        required,
                        compile_runtime_state_machine_program(target.config).required_lookback,
                    )
                except ValueError:
                    pass
            if target.type == "decision.signal_rule_engine":
                config = dict(target.config)
                for key in ("entryRules", "exitRules"):
                    rules = config.get(key)
                    if not isinstance(rules, Sequence) or isinstance(rules, (str, bytes)):
                        continue
                    for rule in rules:
                        if not isinstance(rule, Mapping):
                            continue
                        required = max(
                            required,
                            _coerce_int(rule.get("lookback"), default=1) + 1,
                            _coerce_int(rule.get("window"), default=1) + 1,
                        )
            if target.type == "strategy.trend_tracker":
                config = dict(target.config)
                auto_len = max(_coerce_int(config.get("autoLen"), default=600), 10)
                hma_len = max(_coerce_int(config.get("hmaLen"), default=30), 1)
                slope_lookback = max(_coerce_int(config.get("slopeLookback"), default=4), 1)
                adx_len = max(_coerce_int(config.get("adxLen"), default=14), 1)
                adx_smooth = max(_coerce_int(config.get("adxSmooth"), default=14), 1)
                atr_len_trade = max(_coerce_int(config.get("atrLenTrade"), default=14), 1)
                required = max(
                    required,
                    auto_len + 20,
                    hma_len + slope_lookback + 20,
                    adx_len + adx_smooth + 20,
                    atr_len_trade + 20,
                )
            typed_required = typed_required.union(HistoryRequirement.bars(required))
            downstream = HistoryRequirement()
            for child_id, child_input_key in outgoing_by_source.get(target_id, []):
                downstream = downstream.union(
                    _required_for_target(child_id, child_input_key, visited)
                )
            composed = typed_required.then(downstream)
            if history_scale != 1:
                composed = HistoryRequirement(
                    bar_warmup=composed.bar_warmup * history_scale,
                    calendar_windows=composed.calendar_windows,
                )
            return composed

        required = HistoryRequirement()
        for target_id, input_key in outgoing_by_source.get(node_id, []):
            required = required.union(
                _required_for_target(target_id, input_key, {node_id})
            )
        return required

    def _required_lookback_for_node(
        self,
        workflow: StrategyStudioWorkflowDefinition,
        node_id: str,
    ) -> int:
        """Bars-only compatibility view for existing data providers."""

        return self._required_history_for_node(workflow, node_id).bar_warmup

    @staticmethod
    def _history_rows_ready(
        rows: Sequence[Mapping[str, Any]],
        requirement: HistoryRequirement,
    ) -> bool:
        if not requirement.has_calendar_windows:
            return True
        try:
            return HistoryCoveragePlanner().evaluate(tuple(rows), requirement).ready
        except (TypeError, ValueError, ZoneInfoNotFoundError):
            return False

    async def _execute_trend_tracker(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        raw_bars = inputs.get("bars")
        if not isinstance(raw_bars, Sequence) or isinstance(raw_bars, (str, bytes)):
            raise RuntimeError("TrendTracker node requires `bars` input.")
        bars = _sort_bars_chronologically([dict(item) for item in raw_bars if isinstance(item, Mapping)])
        if not bars:
            raise RuntimeError("TrendTracker received empty bars input.")
        config = dict(node.config)
        hma_len = max(_coerce_int(config.get("hmaLen"), default=30), 1)
        adx_len = max(_coerce_int(config.get("adxLen"), default=14), 1)
        adx_smooth = max(_coerce_int(config.get("adxSmooth"), default=14), 1)
        slope_lookback = max(_coerce_int(config.get("slopeLookback"), default=4), 1)
        auto_len = max(_coerce_int(config.get("autoLen"), default=600), 10)
        atr_len_trade = max(_coerce_int(config.get("atrLenTrade"), default=14), 1)
        minimum_bars = max(auto_len + 5, hma_len + slope_lookback + 5, adx_len + adx_smooth + 5, atr_len_trade + 5)
        if len(bars) < minimum_bars:
            raise RuntimeError(f"TrendTracker requires at least {minimum_bars} bars, received {len(bars)}.")

        symbol = _normalize_symbol(context.variables.get("symbol") or context.workflow.execution_profile.symbol)
        signals = emit_trendtracker_state_machine_signals(
            bars,
            config,
            symbol=symbol,
            replay_source="workflow_engine_trendtracker",
        )

        event_timestamp = _timestamp_to_iso(context.variables.get("eventTimestamp"))
        latest_bar = bars[-1] if bars else {}
        latest_bar_timestamp = (
            _timestamp_to_iso(latest_bar.get("time"))
            or _timestamp_to_iso(latest_bar.get("timestamp"))
            if isinstance(latest_bar, Mapping)
            else None
        )
        runtime_signal_timestamps = {
            stamp
            for stamp in (event_timestamp, latest_bar_timestamp)
            if isinstance(stamp, str) and stamp.strip()
        }
        runtime_signals = [
            dict(signal)
            for signal in signals
            if _timestamp_to_iso(signal.get("timestamp")) in runtime_signal_timestamps
        ]
        latest_signal = runtime_signals[-1] if runtime_signals else None
        latest_historical_signal = signals[-1] if signals else None
        if latest_signal is not None:
            action = str(latest_signal.get("action") or "HOLD").upper()
            confidence = _coerce_float(latest_signal.get("confidence")) or 0.0
            reason = str(latest_signal.get("reason") or "trendtracker_signal")
            data = {
                **dict(latest_signal),
                "symbol": latest_signal.get("symbol") or symbol,
                "action": action,
                "confidence": confidence,
                "reason": reason,
            }
        else:
            action = "HOLD"
            confidence = 0.32 if latest_historical_signal is not None else 0.0
            reason = (
                "trendtracker_spacing_or_threshold_blocked"
                if latest_historical_signal is not None
                else "trendtracker_no_signal"
            )
            data = {
                "symbol": symbol,
                "action": action,
                "confidence": confidence,
                "price": latest_bar.get("close"),
                "entryPrice": latest_bar.get("close"),
                "timestamp": latest_bar_timestamp,
                "reason": reason,
            }
        return {
            "type": "decision_result",
            "data": data,
            "meta": {
                "engine": "workflow_engine_trendtracker",
                "signals": len(signals),
                "runtimeSignals": len(runtime_signals),
            },
            "trace": {
                "rule": "strategy.trend_tracker",
                "acceptedSignals": [
                    {
                        "index": item.get("barIndex"),
                        "side": item.get("side") or item.get("action"),
                    }
                    for item in signals
                ],
                "latest": (
                    dict(latest_historical_signal)
                    if latest_historical_signal is not None
                    else None
                ),
                "reasons": [] if latest_signal is not None else [reason],
            },
            "artifacts": {"bars": bars},
            "signals": signals,
            "runtimeSignals": runtime_signals,
            "latestSignal": latest_signal,
            "latestHistoricalSignal": latest_historical_signal,
            "stats": {
                "bars": len(bars),
                "signals": len(signals),
                "runtimeSignals": len(runtime_signals),
            },
        }

    async def _execute_trade_plan(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        strategy_payload = inputs.get("strategy")
        if not isinstance(strategy_payload, Mapping):
            raise RuntimeError("Trade plan node requires strategy input.")
        latest_signal = strategy_payload.get("latestSignal")
        if not isinstance(latest_signal, Mapping):
            data = strategy_payload.get("data")
            if isinstance(data, Mapping):
                latest_signal = data.get("latestSignal")
        if not isinstance(latest_signal, Mapping):
            signal_rows = _extract_runtime_signal_rows(strategy_payload)
            latest_signal = signal_rows[-1] if signal_rows else None
        if not isinstance(latest_signal, Mapping) and str(context.variables.get("runtimeMode") or "").strip().lower() == "backtest":
            latest_historical_signal = strategy_payload.get("latestHistoricalSignal")
            if isinstance(latest_historical_signal, Mapping):
                latest_signal = latest_historical_signal
            else:
                signal_rows = _extract_signal_rows(strategy_payload)
                latest_signal = signal_rows[-1] if signal_rows else None
        if not isinstance(latest_signal, Mapping):
            return {
                "status": "no_signal",
                "latestSignal": None,
                "summary": strategy_payload.get("summary"),
            }
        take_profits = latest_signal.get("takeProfits")
        return {
            "status": "ready",
            "latestSignal": {
                "symbol": latest_signal.get("symbol"),
                "action": latest_signal.get("action"),
                "entryPrice": latest_signal.get("price"),
                "stopLoss": latest_signal.get("stopLoss"),
                "takeProfit": take_profits[0] if isinstance(take_profits, Sequence) and take_profits else None,
                "takeProfits": list(take_profits) if isinstance(take_profits, Sequence) else [],
                "timestamp": latest_signal.get("timestamp"),
                "reason": "trend_tracker_workflow",
            },
            "summary": strategy_payload.get("summary"),
            "signals": strategy_payload.get("signals"),
        }

    async def _execute_subflow(
        self,
        node: StrategyStudioWorkflowNode,
        inputs: dict[str, Any],
        context: WorkflowExecutionContext,
    ) -> dict[str, Any]:
        workflow_id = str(node.config.get("workflowId") or "").strip()
        if not workflow_id:
            raise RuntimeError("Subflow node requires `workflowId` config.")
        if context.workflow_resolver is None:
            raise RuntimeError("Workflow resolver is not configured for subflow execution.")
        workflow_stack = context.variables.get("__workflow_stack__")
        normalized_stack = list(workflow_stack) if isinstance(workflow_stack, Sequence) and not isinstance(workflow_stack, (str, bytes)) else []
        if workflow_id in normalized_stack:
            raise RuntimeError(f"Subflow recursion is not allowed: `{workflow_id}` is already in the execution stack.")

        child_workflow = await context.workflow_resolver(workflow_id)
        input_mapping = node.config.get("inputMapping")
        child_inputs = self._map_subflow_inputs(inputs, input_mapping)
        child_run = await self.run(
            child_workflow,
            inputs=child_inputs,
            variables=dict(context.variables),
        )
        if context.run_recorder is not None:
            await context.run_recorder(child_run)
        if child_run.status != "completed":
            raise RuntimeError(
                f"Subflow `{workflow_id}` failed with status `{child_run.status}`: {child_run.error or 'unknown error'}"
            )
        output_path = str(node.config.get("outputPath") or "$").strip() or "$"
        return {
            "subflowWorkflowId": workflow_id,
            "subflowRunId": child_run.run_id,
            "subflowStatus": child_run.status,
            "result": _json_path_get(child_run.output, output_path),
        }

    def _map_subflow_inputs(
        self,
        inputs: dict[str, Any],
        input_mapping: Any,
    ) -> dict[str, Any]:
        if not isinstance(input_mapping, Mapping) or not input_mapping:
            return dict(inputs)
        mapped: dict[str, Any] = {}
        source_envelope = dict(inputs)
        for target_key, source_spec in input_mapping.items():
            if not isinstance(target_key, str) or not target_key.strip():
                continue
            if isinstance(source_spec, str):
                if source_spec.startswith("$"):
                    mapped[target_key] = _json_path_get(source_envelope, source_spec)
                else:
                    mapped[target_key] = inputs.get(source_spec)
                continue
            if not isinstance(source_spec, Mapping):
                continue
            source_key = source_spec.get("inputKey") or source_spec.get("fromInput")
            source_path = str(source_spec.get("path") or source_spec.get("fromPath") or "$").strip() or "$"
            source_payload = inputs.get(source_key) if isinstance(source_key, str) and source_key.strip() else source_envelope
            mapped[target_key] = _json_path_get(source_payload, source_path)
        return mapped




# Capture exact audited implementations, not a caller-supplied name or a
# replaceable instance attribute. These coroutines have no await/yield and do
# not mutate workflow/config. Adding a node here requires the same proof.
_POSITION_HASH_PURE_EXECUTORS = {
    "feature.state_machine": StrategyStudioWorkflowEngine._execute_feature_state_machine,
    "decision.signal_rule_engine": StrategyStudioWorkflowEngine._execute_signal_rule_engine,
    "execution.trade_signal_batch": StrategyStudioWorkflowEngine._execute_trade_signal_batch,
}

_POSITION_HASH_PURE_HELPERS = {
    name: getattr(StrategyStudioWorkflowEngine, name) for name in (
        "_build_cache_key", "_emit_event", "_is_cache_enabled",
        "_extract_bars_rows", "_extract_feature_latest", "_extract_feature_rows",
    )
}

# Native passive diagnostics run even with emit_events=False. An extension can
# mutate workflow from these hooks, so it is never eligible for identity reuse.
from ..historical_runtime import event_trace as _position_hash_event_trace
_POSITION_HASH_TRACE_TYPE = _position_hash_event_trace.NativeExecutionTrace
_POSITION_HASH_TRACE_METHODS = {
    name: getattr(_POSITION_HASH_TRACE_TYPE, name)
    for name in ("emit", "record_node_performance")
}
_POSITION_HASH_TRACE_EMIT = _position_hash_event_trace.emit_trace
_POSITION_HASH_TRACE_RECORD = _position_hash_event_trace.record_node_performance


# Capture the native implementation; custom scan adapters retain their call path.
_NATIVE_STATE_MACHINE_SCAN = scan_state_machine
_NATIVE_STATE_MACHINE_COMPILE = compile_state_machine_config
