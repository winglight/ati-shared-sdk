"""Isolated, prepared single-asset historical replay; no service or broker clients.

Acquisition and publication belong to the caller. Call run_prepared from a worker
thread. Warmup is available only to Workflow inputs, never the economic bar loop.
"""

from __future__ import annotations
import asyncio
import copy
import hashlib
import json
import math
import re
from datetime import datetime, UTC, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, TZPATH
from functools import lru_cache
import importlib.metadata
import importlib.resources
import platform
from types import SimpleNamespace
from typing import Mapping
from ati_shared_sdk.common.execution_feedback import has_execution_feedback
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.history_requirements import HistoryCoveragePlanner, HistoryRequirement
from ati_shared_sdk.common.strategy_v3_runtime import (
    compile_strategy_v3_risk,
    compile_strategy_v3_exit,
)
from .contracts import HistoricalReplayPolicies
from .economics import (
    HistoricalEconomicsMixin,
    frozen_entry_quantities,
    apply_frozen_account_limits,
)
from .signals import HistoricalWorkflowSignalsMixin
from .owner_helpers import HistoricalOwnerHelpers, normalize_utc_datetime
from .replay import replay_history_batch
from .warmup import ExecutionBars
from .prices import execution_price_increment
from .instrument_context import with_frozen_instrument
from ati_shared_sdk.common.ee_engine import extract_ee_atr_period
from ati_shared_sdk.common.execution_templates import resolve_fee_profile

from ati_shared_sdk.common.node_semantics_registry import WORKFLOW_NODE_REPLAY_REQUIREMENTS
from ati_shared_sdk.common.risk_runtime import (
    SUPPORTED_RUNTIME_RISK_RULE_SCOPES, RUNTIME_RISK_CONTEXT_REQUIREMENTS,
)

ENGINE_VERSION = "prepared-historical-report.v1"
# Context supplied by this single-asset, next-bar-open, flat-at-close adapter.
_PREPARED_NODE_CONTEXT = frozenset({"causal_single_asset_bars"})
_PREPARED_RISK_CONTEXT = frozenset({
    "entry_counts", "clock", "session_calendar", "position_lifecycle",
    "pending_order_lifecycle", "order_history", "realized_loss_history",
    "entry_quantity", "causal_stop_context", "positions",
})



@lru_cache(maxsize=1)
def engine_digest():
    root = Path(__file__).resolve().parents[2]
    manifest = [
        (str(path.relative_to(root)), hashlib.sha256(path.read_bytes()).hexdigest())
        for path in sorted(root.rglob("*.py"))
    ]
    dependencies = {"python": platform.python_version()}
    for name in ("pydantic", "pydantic-core", "numpy", "pandas", "numba", "llvmlite", "scipy", "tzdata"):
        try:
            dependencies[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            dependencies[name] = None
    # ZoneInfo prefers system TZif over an installed tzdata wheel.
    for directory in TZPATH:
        tzif = Path(directory) / "America/New_York"
        if tzif.is_file():
            timezone_bytes = tzif.read_bytes()
            break
    else:
        timezone_bytes = importlib.resources.files("tzdata.zoneinfo").joinpath("America/New_York").read_bytes()
    dependencies["America/New_York.TZif"] = hashlib.sha256(timezone_bytes).hexdigest()
    return hashlib.sha256(
        json.dumps({"sources": manifest, "dependencies": dependencies}, sort_keys=True).encode()
    ).hexdigest()


def prepared_manifest(*, workflow, execution, instrument, bars, warmup_bars, session, selected_at):
    payload = {
        "workflow": _workflow(workflow).model_dump(mode="json", by_alias=True),
        "execution": execution,
        "instrument": instrument,
        "bars": bars,
        "warmupBars": warmup_bars,
        "session": session,
        "selectedAt": selected_at,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    return {
        "preparedHash": digest,
        "engineDigest": engine_digest(),
        "engineVersion": ENGINE_VERSION,
    }


def _workflow(value):
    if isinstance(value, StrategyStudioWorkflowDefinition):
        return value
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json", by_alias=True)
    return StrategyStudioWorkflowDefinition.model_validate(value)


def capability(workflow, execution):
    try:
        if execution.get("entryCapacitySpec") is not None:
            raise ValueError("entry_capacity_native_stream_required")
        if has_execution_feedback(workflow):
            raise ValueError("execution_feedback_runtime_unsupported:prepared_report")
        workflow = _workflow(workflow)
        allowed_execution = {
            "strategyEntryGeometry",
            "initialCash",
            "defaultQuantity",
            "feeProfileId",
            "commissionModel",
            "fillModel",
            "flattenAtEnd",
            "slippageModel",
            "currency",
            "hardLimits",
            "intradayFlatPolicy",
            "researchQuantity",
            "commissionPerContract",
            "allowPyramiding",
            "maxHoldingBars",
            "maxHoldingMinutes",
            "max_holding_minutes",
        }
        if set(execution) - allowed_execution:
            raise ValueError("unsupported_execution_field")
        geometry = None
        if execution.get("strategyEntryGeometry") is not None:
            from ati_shared_sdk.common.strategy_execution import StrategyEntryGeometry
            geometry = StrategyEntryGeometry.model_validate(execution["strategyEntryGeometry"])
        if "allowPyramiding" in execution and execution["allowPyramiding"] is not False:
            raise ValueError("unsupported_pyramiding")
        slippage = execution.get("slippageModel", {})
        if (
            not isinstance(slippage, Mapping)
            or set(slippage) - {"type", "ticks", "tickSize"}
            or slippage.get("type", "fixed_ticks") != "fixed_ticks"
        ):
            raise ValueError("unsupported_slippage_model")
        for key, default in (("ticks", 0), ("tickSize", 0.01)):
            value = slippage.get(key, default)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
                or (key == "tickSize" and value == 0)
            ):
                raise ValueError("invalid_slippage_value")
        if execution.get("currency", "USD") != "USD":
            raise ValueError("unsupported_execution_currency")
        for key in ("initialCash", "defaultQuantity"):
            value = execution.get(key)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError("invalid_execution_" + key)
        if execution.get("commissionModel") != "IBKR_DEFAULT" or not execution.get("feeProfileId"):
            raise ValueError("unsupported_fee_configuration")
        override = execution.get("commissionPerContract")
        if override is not None and (
            isinstance(override, bool)
            or not isinstance(override, (int, float))
            or not math.isfinite(override)
            or override < 0
        ):
            raise ValueError("invalid_commission_override")
        if (
            execution.get("maxHoldingBars", 0)
            or execution.get("maxHoldingMinutes", 0)
            or execution.get("max_holding_minutes", 0)
        ):
            raise ValueError("unsupported_task_holding_override")
        if execution.get("allowPyramiding") is True:
            raise ValueError("unsupported_execution_overlay")
        limits = execution.get("hardLimits", {})
        if (not isinstance(limits, dict) or set(limits) - {"allowShort", "maxGrossLeverage", "maxPositionFraction", "maxDailyLossFraction"}
                or any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0
                       for k,v in limits.items() if k != "allowShort")
                or ("allowShort" in limits and type(limits["allowShort"]) is not bool)
                or limits.get("maxDailyLossFraction", 1) > 1):
            raise ValueError("unsupported_frozen_account_limits")
        flat = execution.get("intradayFlatPolicy")
        if flat is not None:
            from ati_shared_sdk.common.session_risk import normalize_no_overnight_params, no_overnight_rule_params
            params = normalize_no_overnight_params(flat)
            existing = no_overnight_rule_params(compile_strategy_v3_risk(workflow.runtime_specs.risk_spec))
            if existing is not None and existing != params:
                raise ValueError("frozen_intraday_policy_conflicts_with_workflow")
        quantity = execution.get("researchQuantity")
        if quantity is not None and quantity != {"mode":"FIXED", "fixed":execution["defaultQuantity"]}:
            raise ValueError("unsupported_frozen_quantity")
        if getattr(workflow.workflow_config, "evaluation_mode", None) not in {None, "vectorized"}:
            raise ValueError("unsupported_stateful_workflow")
        if not workflow.nodes or any(
            not n.enabled or not WORKFLOW_NODE_REPLAY_REQUIREMENTS.get(
                n.type, frozenset({"unknown_node"})
            ).issubset(_PREPARED_NODE_CONTEXT) for n in workflow.nodes
        ):
            raise ValueError("unsupported_node_type_or_disabled_node")
        sources = [
            n for n in workflow.nodes if n.type in {"source.market_bars", "input.market_bars"}
        ]
        if not sources:
            raise ValueError("missing_bar_source")
        timeframe = workflow.execution_profile.timeframe
        symbol = workflow.execution_profile.symbol
        if not symbol or not timeframe:
            raise ValueError("missing_execution_identity")
        if not re.fullmatch(r"[1-9][0-9]*(s|m|h)", timeframe):
            raise ValueError("invalid_timeframe")
        seconds = HistoricalOwnerHelpers._timeframe_seconds(timeframe)
        if seconds <= 0 or 1200 % seconds or 23400 % seconds or 12600 % seconds:
            raise ValueError("unsupported_report_bar_alignment")
        for node in sources:
            if (
                node.config.get("symbol", symbol) != symbol
                or node.config.get("timeframe", timeframe) != timeframe
            ):
                raise ValueError("unsupported_multi_asset_or_timeframe")
        if execution.get("flattenAtEnd") is not True:
            raise ValueError("daily_report_requires_flatten_at_end")
        fill = execution.get("fillModel")
        if isinstance(fill, Mapping):
            if set(fill) != {"type"}:
                raise ValueError("unsupported_fill_configuration")
            fill = fill.get("type")
        if fill != "next_bar_open":
            raise ValueError("unsupported_report_fill_model")
        risk = compile_strategy_v3_risk(workflow.runtime_specs.risk_spec)
        for scope, rules in risk.get("rules", {}).items():
            for rule in rules:
                if rule.get("enabled") is not False and (
                    scope not in {"preEntry", "order", "position", "pendingOrder"}
                    or scope not in SUPPORTED_RUNTIME_RISK_RULE_SCOPES.get(rule.get("type"), frozenset())
                    or not RUNTIME_RISK_CONTEXT_REQUIREMENTS.get(
                        rule.get("type"), frozenset({"unknown_rule"})
                    ).issubset(_PREPARED_RISK_CONTEXT)
                    or rule.get("action", "block") != "block"
                ):
                    raise ValueError("unsupported_risk_context:" + str(rule.get("type")))
        if execution.get("feeProfileId"):
            resolve_fee_profile(execution["feeProfileId"])
        effective_ee = compile_strategy_v3_exit(workflow.runtime_specs.ee_spec, timeframe=timeframe)
        if geometry is not None:
            from ati_shared_sdk.common.strategy_execution import validate_strategy_entry_geometry_ee
            if geometry.openingRangeProtection is not None and timeframe != "1m":
                raise ValueError("opening_range_protection_requires_single_1m_next_open")
            validate_strategy_entry_geometry_ee(effective_ee, geometry)
        engine = StrategyStudioWorkflowEngine()
        issues = engine.validate(workflow)
        if any(getattr(i, "severity", None) == "error" for i in issues):
            raise ValueError("invalid_workflow")
        return {
            "available": True,
            "reason": None,
            "engineVersion": ENGINE_VERSION,
            "engineDigest": engine_digest(),
        }
    except (ValueError, TypeError, AttributeError) as exc:
        return {
            "available": False,
            "reason": str(exc),
            "engineVersion": ENGINE_VERSION,
            "engineDigest": engine_digest(),
        }


def history_requirements(workflow):
    workflow = _workflow(workflow)
    engine = StrategyStudioWorkflowEngine()
    ee = compile_strategy_v3_exit(
        workflow.runtime_specs.ee_spec, timeframe=workflow.execution_profile.timeframe
    )
    period = extract_ee_atr_period(ee)
    return {
        node.node_id: engine._required_history_for_node(workflow, node.node_id).union(
            HistoryRequirement.bars(period + 1 if period > 0 else 0)
        )
        for node in workflow.nodes
        if node.type in {"source.market_bars", "input.market_bars"}
    }


def _stamp(value):
    value = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    )
    if value.tzinfo is None:
        raise ValueError("timezone_required")
    return value.astimezone(UTC)


def _bars(rows):
    result = []
    for item in rows:
        row = dict(item)
        allowed = {
            "timestamp",
            "start",
            "end",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "is_closed",
            "symbol",
            "timeframe",
            "availableAt",
            "available_at",
            "eventTime",
            "revisionAvailableAt",
            "revision_available_at",
        }
        if set(row) - allowed:
            raise ValueError("unsupported_bar_field")
        row["timestamp"] = _stamp(row["timestamp"])
        if row.get("is_closed") is not True:
            raise ValueError("incomplete_bar")
        if any(
            not math.isfinite(float(row[k])) for k in ("open", "high", "low", "close", "volume")
        ):
            raise ValueError("nonfinite_bar")
        if (
            min(float(row[k]) for k in ("open", "high", "low", "close")) <= 0
            or float(row["volume"]) < 0
        ):
            raise ValueError("invalid_bar")
        if float(row["low"]) > min(float(row["open"]), float(row["close"])) or float(
            row["high"]
        ) < max(float(row["open"]), float(row["close"])):
            raise ValueError("invalid_ohlc")
        result.append(row)
    if any(a["timestamp"] >= b["timestamp"] for a, b in zip(result, result[1:])):
        raise ValueError("unordered_bars")
    return result


class _PreparedOwner(
    HistoricalEconomicsMixin, HistoricalWorkflowSignalsMixin, HistoricalOwnerHelpers
):
    def __init__(self, request, workflow, policies, state, cancellation):
        self.request, self.workflow, self._historical_policies, self.state = (
            request,
            workflow,
            policies,
            state,
        )
        self._historical_workflow_engine = StrategyStudioWorkflowEngine()
        self._repository = None
        self._signal_locks = {}
        self.cancellation = cancellation
        self.rounds = {}
        self.round_count = 0

    def _apply_signal(self, **kwargs):
        previous = kwargs["position"]
        position, cash = super()._apply_signal(**kwargs)
        if position is not None and position is not previous:
            identity = f"position_{len(self.rounds) + 1:06d}"
            position.entry_order["reportPositionGroupId"] = identity
            self.rounds[identity] = {
                "entryQuantity": float(position.quantity),
                "closedQuantity": 0.0,
                "closed": False,
            }
        return position, cash

    def _close_position(self, **kwargs):
        position = kwargs["position"]
        identity = position.entry_order.get("reportPositionGroupId")
        if identity not in self.rounds:
            raise ValueError("missing_position_round_identity")
        ledger = self.rounds[identity]
        if ledger["closed"]:
            raise ValueError("position_round_already_closed")
        result = super()._close_position(**kwargs)
        ledger["closedQuantity"] += float(position.quantity)
        if ledger["closedQuantity"] > ledger["entryQuantity"] + 1e-12:
            raise ValueError("position_round_overclosed")
        final = math.isclose(
            ledger["closedQuantity"], ledger["entryQuantity"], rel_tol=1e-12, abs_tol=1e-12
        )
        trade = kwargs["state"].trades[-1]
        trade.positionGroupId = identity
        trade.filledEntryQuantity = ledger["entryQuantity"]
        trade.finalClose = final
        if final:
            ledger["closed"] = True
            self.round_count += 1
        return result

    def _state(self, run_id):
        return self.state

    def _effective_risk_spec(self, workflow, request):
        from . import session_policy

        risk = compile_strategy_v3_risk(workflow.runtime_specs.risk_spec)
        flat = getattr(request.execution, "intradayFlatPolicy", None)
        if flat is not None:
            from ati_shared_sdk.common.strategy_v3_runtime import merge_effective_risk_specs
            from ati_shared_sdk.common.session_risk import normalize_no_overnight_params
            params = normalize_no_overnight_params(flat)
            risk = merge_effective_risk_specs(risk, {"enabled":True,"rules":{"position":[
                {"ruleId":"study.intraday-flat","type":"no_overnight_positions","enabled":True,"params":params}]}})
        risk = apply_frozen_account_limits(risk, request.execution)
        session_policy.configure(request.execution, risk, default_symbol=request.symbols[0])
        return risk

    def _try_compute_fast_signals(self, *args, **kwargs):
        if getattr(self, "feature_replay", None) is not None:
            kwargs.update(feature_checkpoint_replay=self.feature_replay,
                          computation_replay_states=self.computation_states)
            # Economics still receives the complete causal warmup. The graph
            # receives only unconsumed source rows, with native recursive state.
            workflow, bars, request, market = args
            if self.feature_source_offset:
                market = SimpleNamespace(**vars(market))
                market.bars_by_subscription = {
                    key: values[self.feature_source_offset:]
                    for key, values in market.bars_by_subscription.items()
                }
                args = (workflow, bars, request, market)
        signals = self._try_compute_full_workflow_signal_rows(*args, **kwargs)
        for signal in signals:
            if not isinstance(signal, Mapping):
                continue
            for row in signal.get("_backtestCandidates", [signal]):
                if row.get("symbol", self.request.symbols[0]) != self.request.symbols[0]:
                    raise ValueError("signal_instrument_mismatch")
        return signals

    def _signal_cache_key(self, *args, **kwargs):
        return "isolated"

    def _replay_notify_interval(self, *args):
        return 1

    def _report_series_interval(self, *args):
        return 1

    def _virtual_chunk_status_prefix(self, *args):
        return ""

    async def _append_log(self, *args, **kwargs):
        self._check_cancel()

    async def _persist_pending_trades(self, *args):
        self._check_cancel()

    async def _persist_run_now(self, *args):
        self._check_cancel()

    async def _notify(self, *args):
        self._check_cancel()

    async def _heartbeat_status(self, *args, **kwargs):
        self._check_cancel()

    def _check_cancel(self):
        if self.cancellation is not None and self.cancellation.is_set():
            raise asyncio.CancelledError()


@with_frozen_instrument
def run_prepared(
    *,
    workflow,
    execution,
    instrument,
    bars,
    warmup_bars,
    session,
    selected_at,
    expected_manifest,
    cancellation=None,
    feature_checkpoint=None,
    _forward_prefix_end=None,
):
    """Run frozen data synchronously in a dedicated thread; return JSON-safe facts."""
    from .models import HistoricalExecutionConfig
    from . import session_policy, entry_budget
    from .session_equity import ResearchSessionEquity, overnight_equity_allowed

    workflow = _workflow(workflow)
    execution = copy.deepcopy(execution)
    supported = capability(workflow, execution)
    if not supported["available"]:
        raise ValueError(supported["reason"])
    if (
        instrument.get("assetClass") not in {"equity", "etf"}
        or instrument.get("currency") != "USD"
        or instrument.get("pointValue") != 1
        or not instrument.get("instrumentId")
    ):
        raise ValueError("unsupported_instrument")
    tick = instrument.get("tickSize")
    if (
        not isinstance(tick, (int, float))
        or isinstance(tick, bool)
        or not math.isfinite(tick)
        or tick <= 0
    ):
        raise ValueError("missing_tick_size_evidence")
    symbol = workflow.execution_profile.symbol
    if execution.get("slippageModel", {}).get("tickSize", tick) != tick:
        raise ValueError("slippage_tick_evidence_mismatch")
    if instrument.get("symbol") != symbol:
        raise ValueError("instrument_symbol_mismatch")
    if HistoricalEconomicsMixin._point_value(symbol) != 1 or not math.isclose(
        execution_price_increment(symbol), tick, rel_tol=0, abs_tol=1e-12
    ):
        raise ValueError("unsupported_instrument_price_grid")
    score = _bars(bars)
    warmup = _bars(warmup_bars)
    start, close, opening = (
        _stamp(selected_at),
        _stamp(session["sessionClose"]),
        _stamp(session["sessionOpen"]),
    )
    step = timedelta(
        seconds=HistoricalOwnerHelpers._timeframe_seconds(workflow.execution_profile.timeframe)
    )
    if (
        not opening <= start < close
        or session.get("timeZone") != "America/New_York"
        or not re.fullmatch(r"[0-9a-f]{64}", str(session.get("calendarHash", "")))
    ):
        raise ValueError("invalid_frozen_session")
    local_open, local_close = (
        opening.astimezone(ZoneInfo("America/New_York")),
        close.astimezone(ZoneInfo("America/New_York")),
    )
    if (
        local_open.date() != local_close.date()
        or any(value.second or value.microsecond for value in (local_open, local_close, start))
        or (local_open.hour, local_open.minute) != (9, 30)
        or (local_close.hour, local_close.minute) not in {(16, 0), (13, 0)}
    ):
        raise ValueError("unsupported_cash_session")
    scored_end = close if _forward_prefix_end is None else _stamp(_forward_prefix_end)
    if not start < scored_end <= close:
        raise ValueError("invalid_forward_prefix_end")
    expected = []
    timestamp = start
    while timestamp < scored_end:
        expected.append(timestamp)
        timestamp += step
    if timestamp != scored_end or [b["timestamp"] for b in score] != expected:
        raise ValueError("incomplete_scored_window")
    if any(b["timestamp"] + step > start for b in warmup):
        raise ValueError("warmup_leaks_into_scored_window")
    all_bars = warmup + score
    for row in all_bars:
        if row.get("start") is not None and _stamp(row["start"]) != row["timestamp"]:
            raise ValueError("bar_start_mismatch")
        if row.get("end") is not None and _stamp(row["end"]) != row["timestamp"] + step:
            raise ValueError("bar_end_mismatch")
        for field in (
            "availableAt",
            "available_at",
            "eventTime",
            "revisionAvailableAt",
            "revision_available_at",
        ):
            if row.get(field) is not None and _stamp(row[field]) > row["timestamp"] + step:
                raise ValueError("bar_not_causally_available")
        if (
            row.get("symbol") != symbol
            or row.get("timeframe") != workflow.execution_profile.timeframe
        ):
            raise ValueError("bar_instrument_or_timeframe_mismatch")
    ee = compile_strategy_v3_exit(
        workflow.runtime_specs.ee_spec, timeframe=workflow.execution_profile.timeframe
    )
    if extract_ee_atr_period(ee) > 0 and len(warmup) < extract_ee_atr_period(ee) + 1:
        raise ValueError("insufficient_ee_warmup")
    requirements = history_requirements(workflow)
    for requirement in requirements.values():
        report = HistoryCoveragePlanner().first_evaluation(all_bars, requirement, start)
        if report.gaps:
            raise ValueError("insufficient_causal_warmup")
    actual_manifest = prepared_manifest(
        workflow=workflow,
        execution=execution,
        instrument=instrument,
        bars=bars,
        warmup_bars=warmup_bars,
        session=session,
        selected_at=selected_at,
    )
    digest = actual_manifest["preparedHash"]
    if any(expected_manifest.get(key) != value for key, value in actual_manifest.items()):
        raise ValueError("prepared_manifest_mismatch")
    execution["fillModel"] = {"type": "next_bar_open"}
    execution.setdefault("slippageModel", {})["tickSize"] = float(tick)
    execution["noOvernightSessionWindows"] = [
        {
            **session,
            "symbol": symbol,
            "startTime": session["sessionOpen"],
            "endTime": session["sessionClose"],
        }
    ]
    request = SimpleNamespace(
        execution=HistoricalExecutionConfig.model_validate(execution),
        symbols=[symbol],
        timeframe=workflow.execution_profile.timeframe,
        start_time=start,
        end_time=close,
        unified_runtime_shadow=None,
        parameters=SimpleNamespace(strategy_inputs={}, workflow_variables={}),
    )
    request.execution.migrate_holding_limit(request.timeframe)
    state = SimpleNamespace(
        request=request,
        summary=SimpleNamespace(progress=0, processed_bars=0),
        daily_equity={},
        max_drawdown=0.0,
        max_drawdown_pct=0.0,
        persisted_trade_count=0,
        emitted_signal_count=0,
        first_signal_time=None,
        last_signal_time=None,
        stateful_signal_count=0,
        stateful_signal_log_count=0,
    )
    for name in (
        "trades",
        "markers",
        "equity_curve",
        "account_equity_path",
        "account_risk_transitions",
        "drawdown_curve",
        "buy_and_hold_curve",
        "daily_pnl",
        "report_bars",
        "runtime_shadow_features",
        "runtime_shadow_signals",
    ):
        setattr(state, name, [])

    def progress(state, **kwargs):
        state.summary.progress = kwargs["processed_bars"] / max(kwargs["total_bars"], 1)

    policies = HistoricalReplayPolicies(
        session_policy,
        frozen_entry_quantities,
        ResearchSessionEquity,
        overnight_equity_allowed,
        entry_budget.trading_timezone,
        entry_budget.limit,
        normalize_utc_datetime,
        progress,
        lambda state, **kw: "Prepared replay",
    )
    owner = _PreparedOwner(request, workflow, policies, state, cancellation)
    from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import (
        FeatureCheckpointReplay, supports_native_computation_replay,
    )
    from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import compile_runtime_state_machine_program
    owner.feature_replay = None
    owner.feature_source_offset = 0
    owner.computation_states = {}
    feature_identity = None
    feature_replay_status = "unsupported"
    if (supports_native_computation_replay(workflow)
            and all(not compile_runtime_state_machine_program(node.config).requires_unbounded_history
                    for node in workflow.nodes if node.type == "feature.state_machine")):
        feature_identity = _feature_identity(workflow, execution, instrument, all_bars[0])
        owner.feature_replay = FeatureCheckpointReplay(workflow, feature_identity)
        feature_replay_status = "rebuilt"
        if feature_checkpoint is not None:
            try:
                count = feature_checkpoint["sourceCount"]
                if (feature_checkpoint.get("schemaVersion") != "prepared-feature-prefix.v1"
                        or feature_checkpoint.get("identity") != feature_identity
                        or type(count) is not int or not 0 < count <= len(warmup)
                        or feature_checkpoint.get("sourceHash") != _feature_source_hash(all_bars[:count])):
                    raise ValueError("feature_prefix_changed")
                owner.computation_states = owner.feature_replay.restore_state(feature_checkpoint["state"])
                # This source is single-asset and all bars must have passed the
                # computation owner. Never skip unchecked or score-window rows.
                if (not owner.computation_states
                        or any(saved.get("last_time") != all_bars[count - 1]["timestamp"]
                               for saved in owner.computation_states.values())):
                    raise ValueError("feature_prefix_clock_mismatch")
                owner.feature_source_offset = count
                feature_replay_status = "restored"
            except (KeyError, TypeError, ValueError, AttributeError, IndexError):
                # Derived state is an optional accelerator. Rebuild at the same
                # immutable origin when source, kernel, plan or encoding changes.
                owner.feature_replay = FeatureCheckpointReplay(workflow, feature_identity)
                owner.computation_states = {}
                feature_replay_status = "invalidated"
    market = SimpleNamespace(
        primary_bars=ExecutionBars(score, history_context=all_bars),
        primary_symbol=symbol,
        primary_timeframe=request.timeframe,
        bars_by_subscription={key: all_bars for key in requirements},
        subscriptions=[
            SimpleNamespace(node_id=key, symbol=symbol, timeframe=request.timeframe)
            for key in requirements
        ],
    )
    ee = compile_strategy_v3_exit(workflow.runtime_specs.ee_spec, timeframe=request.timeframe)
    if (workflow.metadata or {}).get("researchExitBaselineMode") == "strategy_signal":
        ee = None
    owner._check_cancel()
    result = asyncio.run(
        replay_history_batch(owner, "prepared", workflow, market, ee, policies=policies,
                             final_chunk=scored_end == close)
    )
    owner._check_cancel()
    if scored_end == close and (result.position is not None or any(not row["closed"] for row in owner.rounds.values())):
        raise ValueError("daily_report_position_not_flat")
    output = {
        "engineVersion": ENGINE_VERSION,
        "engineDigest": engine_digest(),
        "preparedHash": digest,
        "trades": [t.model_dump(mode="json", by_alias=True) for t in state.trades],
        "initialCash": request.execution.initial_cash,
        "endingCash": result.cash,
        "netPnl": result.cash - request.execution.initial_cash if result.position is None else None,
        "netRealizedPnl": sum(float(t.grossPnl) - float(t.commission) for t in state.trades),
        "equityCurve": state.equity_curve,
        "accountRiskTransitions": state.account_risk_transitions,
        "processedBars": result.processed_bars,
        "positionFlat": result.position is None,
        "position": None if result.position is None else {
            "side": result.position.side, "quantity": result.position.quantity,
            "entryPrice": result.position.entry_price,
            "entryOrder": result.position.entry_order,
        },
        "pendingEntry": result.pending_order is not None,
        "pendingExit": result.pending_exit_order is not None,
        "scoredThroughExclusive": scored_end.isoformat(),
        "windowComplete": scored_end == close,
        "roundCount": owner.round_count,
        "closedLotCount": len(state.trades),
        "manifest": dict(expected_manifest),
    }
    output["featureReplay"] = {"status": feature_replay_status,
                              "reusedSourceRows": owner.feature_source_offset}
    if owner.feature_replay is not None:
        output["featureCheckpoint"] = {
            "schemaVersion": "prepared-feature-prefix.v1", "identity": feature_identity,
            "sourceCount": len(all_bars), "sourceHash": _feature_source_hash(all_bars),
            "state": owner.feature_replay.export_state(owner.computation_states),
        }

    return json.loads(
        json.dumps(
            output,
            allow_nan=False,
            default=lambda value: value.isoformat() if isinstance(value, datetime) else str(value),
        )
    )


def _feature_identity(workflow, execution, instrument, origin):
    value = {
        "workflow": workflow.model_dump(mode="json", by_alias=True), "execution": execution,
        "instrument": {key: instrument.get(key) for key in (
            "instrumentId", "symbol", "assetClass", "currency", "pointValue", "tickSize", "contract")},
        "origin": origin["timestamp"], "engineDigest": engine_digest(),
    }
    # Session bounds belong to economics, not the continuous feature source.
    value["execution"] = {key: item for key, item in execution.items() if key != "noOvernightSessionWindows"}
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()


def _feature_source_hash(rows):
    digest = hashlib.sha256()
    for row in rows:
        digest.update(json.dumps(row, sort_keys=True, default=str, separators=(",", ":")).encode())
        digest.update(b"\n")
    return digest.hexdigest()


def run_forward_prefix(*, observed_through, **kwargs):
    """Canonical economics over an immutable *observed* causal prefix.

    The adapter must attest acquisition after the frozen forward start. This
    kernel has no clock or feed access. Recovery replays the complete journal
    from its fixed origin; no truncated warmup or end-of-prefix liquidation.
    Full-session historical callers retain their strict completeness contract.
    """
    if "_forward_prefix_end" in kwargs:
        raise ValueError("reserved_prefix_argument")
    return run_prepared(**kwargs, _forward_prefix_end=observed_through)
