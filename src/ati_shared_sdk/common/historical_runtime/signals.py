"""Canonical full-vector workflow execution and historical signal projection.

Consumers supply the SDK workflow engine; no per-bar approximation or empty
signal fallback is permitted. The Cloud adapter retains feature trace capture.
"""
from __future__ import annotations
import asyncio
import contextlib
import json
import time
from datetime import UTC, datetime
from functools import partial
from typing import Any, Mapping
from ati_shared_sdk.common.strategy_semantics.signal_rule_engine_dsl import SignalRuleEngineDslError
from ati_shared_sdk.common.workflow_runtime.workflow_engine import _extract_signal_rows as _engine_extract_signal_rows
from .state import _OpenPosition
BACKTEST_MARKET_TIMEZONE = "America/New_York"
HISTORICAL_BAR_SIGNAL_SELECTION_VERSION = "position-aware-candidates.v1"
StudioBacktestRunCreateRequest = Any
_BacktestMarketData = Any


def record_historical_signal_batch(state, raw_signal, timestamp_of):
    if not isinstance(raw_signal, Mapping):
        return
    state.emitted_signal_count += 1
    timestamp = timestamp_of(raw_signal)
    if timestamp:
        text = timestamp.isoformat() if isinstance(timestamp, datetime) else str(timestamp)
        state.first_signal_time = state.first_signal_time or text
        state.last_signal_time = text
    counts = getattr(state, "emitted_signal_types", None)
    if counts is None:
        return
    for signal in raw_signal.get("_backtestCandidates", [raw_signal]):
        if not isinstance(signal, Mapping):
            continue
        intent = str(signal.get("intent") or signal.get("action") or signal.get("side") or "").strip().upper()
        if intent == "REVERSE":
            counts["reverseCount"] += 1
        elif intent in {"EXIT", "EXIT_LONG", "EXIT_SHORT", "CLOSE", "CLOSE_LONG", "CLOSE_SHORT", "REDUCE", "REDUCE_ONLY"}:
            counts["exitCount"] += 1
        elif intent in {"OPEN", "ENTRY", "BUY", "SELL", "LONG", "SHORT"}:
            counts["entryCount"] += 1
        else:
            counts["unclassifiedCount"] += 1


class HistoricalWorkflowSignalsMixin:
    def _try_compute_full_workflow_signal_rows(
        self,
        workflow: Any,
        bars: list[dict[str, Any]],
        request: StudioBacktestRunCreateRequest,
        market_data: _BacktestMarketData | None = None,
        *,
        feature_trace_sink: Any | None = None,
        computation_replay_states: dict[str, Any] | None = None,
        feature_checkpoint_replay: Any | None = None,
    ) -> list[Mapping[str, Any] | None] | None:
        preparation_started = time.perf_counter()
        inputs = self._build_vector_workflow_inputs(bars, request, market_data, workflow=workflow)
        engine = self._historical_workflow_engine
        from ..workflow_runtime.workflow_replay_plan import compile_workflow_replay_plan
        from .feature_trace_pages import HistoricalFeatureTracePages
        plan = compile_workflow_replay_plan(workflow) if feature_checkpoint_replay is not None else None
        page_trace = (HistoricalFeatureTracePages(feature_trace_sink, self._extract_historical_feature_trace)
                      if feature_trace_sink is not None and plan is not None
                      and plan.pageable and plan.signal_output_supported else None)
        prepare = (feature_checkpoint_replay.run_signal_pages
                   if feature_checkpoint_replay is not None and (feature_trace_sink is None or page_trace is not None)
                   else feature_checkpoint_replay.run if feature_checkpoint_replay is not None else None)
        run_workflow = (partial(prepare, engine)
                        if feature_checkpoint_replay is not None else engine.run)
        try:
            run = asyncio.run(
                run_workflow(
                    workflow,
                    inputs=inputs,
                    **({"primary_bars": bars, "source_identity": feature_checkpoint_replay.source_identity}
                       if feature_checkpoint_replay is not None else {}),
                    variables={
                        **request.parameters.workflow_variables,
                        "runtimeMode": "backtest",
                        "symbol": request.symbols[0],
                        "timeframe": request.timeframe,
                        "timezone": BACKTEST_MARKET_TIMEZONE,
                        **({"__replayIntervalSeconds__": self._timeframe_seconds(request.timeframe)}
                           if computation_replay_states is not None else {}),
                    },
                    trusted_internal_replay=True,
                    compact_internal_replay=feature_trace_sink is None or page_trace is not None,
                    **({"feature_trace_page_sink": page_trace} if page_trace is not None else {}),
                    **({"computation_replay_states": computation_replay_states, "emit_events": False,
                        "validate_workflow": False} if computation_replay_states is not None else {}),
                )
            )
        except SignalRuleEngineDslError as exc:
            raise ValueError(
                "Backtest signal computation cannot compile decision.signal_rule_engine DSL "
                f"at node {exc.node_id or '-'}, rule {exc.rule_id or '-'}, path {exc.path}: {exc}"
            ) from exc
        except Exception as exc:
            if exc.__class__.__name__ == "SignalRuleEngineDslError":
                raise ValueError(
                    "Backtest signal computation cannot compile decision.signal_rule_engine DSL "
                    f"at node {getattr(exc, 'node_id', '-') or '-'}, rule {getattr(exc, 'rule_id', '-') or '-'}, "
                    f"path {getattr(exc, 'path', '-') or '-'}: {exc}"
                ) from exc
            raise RuntimeError(
                "Backtest vectorized workflow execution failed; per-bar signal replay is disabled: "
                f"{exc.__class__.__name__}: {exc}"
            ) from exc
        if run.status != "completed":
            dsl_error = self._workflow_run_signal_dsl_error(run)
            if dsl_error:
                raise ValueError(dsl_error)
            failure_detail = self._workflow_run_failure_detail(run)
            if failure_detail:
                raise ValueError(
                    "Backtest vectorized workflow execution did not complete: "
                    f"{failure_detail}"
                )
            raise RuntimeError("Backtest vectorized workflow execution did not complete without an error detail.")
        from .event_trace import record_node_performance
        record_node_performance("__signal_preparation__", "workflow", time.perf_counter() - preparation_started)
        if feature_trace_sink is not None and page_trace is None:
            feature_trace_sink.extend(self._extract_historical_feature_trace(run))
        rows = _engine_extract_signal_rows(run.output)
        if not rows and self._has_signal_rows_contract(run.output):
            # An empty trade_signal_batch is a valid all-HOLD outcome, not a
            # malformed workflow. Preserve the one-signal-per-bar replay contract
            # so the execution ledger can finish with zero trades.
            return [None] * len(bars)
        if not rows:
            raise ValueError("Backtest workflow did not emit vectorized signal rows.")
        by_timestamp: dict[str, list[Mapping[str, Any]]] = {}
        for row in rows:
            timestamp = self._normalize_signal_timestamp(self._signal_timestamp_value(row))
            if timestamp:
                by_timestamp.setdefault(timestamp, []).append(row)
        if not by_timestamp:
            raise ValueError("Backtest workflow signal rows do not contain usable timestamps.")
        signals: list[Mapping[str, Any] | None] = []
        matched = 0
        for bar in bars:
            timestamp = self._normalize_signal_timestamp(bar.get("timestamp") or bar.get("time"))
            raw_candidates = by_timestamp.get(timestamp) if timestamp else None
            signal = HistoricalWorkflowSignalsMixin._signal_batch_for_bar(raw_candidates or [], bar)
            if signal is not None:
                matched += 1
            signals.append(signal)
        if matched <= 0:
            requested_times = [
                self._coerce_timestamp(item.get("timestamp") or item.get("time"))
                for item in bars
            ]
            requested_times = [item for item in requested_times if item is not None]
            emitted_times = [
                self._coerce_timestamp(self._signal_timestamp_value(item))
                for item in rows
            ]
            emitted_times = [item for item in emitted_times if item is not None]
            if (
                requested_times
                and emitted_times
                and all(
                    item < min(requested_times)
                    for item in emitted_times
                )
            ):
                # Vector inputs include causal warmup rows. Signals emitted only
                # before the requested range mean the current batch is
                # legitimately all-HOLD. Signals after the requested range are
                # never warmup; treating them as HOLD would hide a lost row clock
                # such as feature rows stamped with the Workflow execution time.
                return [None] * len(bars)
            raise ValueError("Backtest workflow signal rows do not match the requested historical bar timestamps.")
        return signals

    @classmethod
    def _signal_batch_for_bar(
        cls,
        rows: list[Mapping[str, Any]],
        bar: Mapping[str, Any],
    ) -> Mapping[str, Any] | None:
        """Preserve the current bar's candidates until position-aware admission.

        A stateful graph can emit several rows on its current bar, just like a
        vectorized graph. A final opposite-side exit must not erase an entry.
        Historical rows emitted by a causal prefix are never retimed as current
        signals. Legacy entirely untimed outputs still belong to this bar.
        """
        timestamp = cls._normalize_signal_timestamp(bar.get("timestamp") or bar.get("time"))
        timed_rows = [(row, cls._normalize_signal_timestamp(cls._signal_timestamp_value(row)))
                      for row in rows if isinstance(row, Mapping)]
        has_row_clock = any(row_time is not None for _, row_time in timed_rows)
        candidates: list[Mapping[str, Any]] = []
        seen: set[str] = set()
        for row, row_time in timed_rows:
            if timestamp is not None and has_row_clock and row_time != timestamp:
                continue
            fingerprint = json.dumps(row, ensure_ascii=False, sort_keys=True, default=str)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            candidates.append(cls._signal_with_bar_timestamp(row, bar))
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        return {"timestamp": bar.get("timestamp") or bar.get("time"),
                "_backtestCandidates": candidates}

    @staticmethod
    def _select_backtest_signal(
        signal: Mapping[str, Any] | None,
        *,
        position: _OpenPosition | None,
    ) -> Mapping[str, Any] | None:
        """Choose the executable row when a vectorized DSL emits entry and exit on one bar."""
        if not isinstance(signal, Mapping):
            return None
        raw_candidates = signal.get("_backtestCandidates")
        if not isinstance(raw_candidates, list):
            return signal
        candidates = [item for item in raw_candidates if isinstance(item, Mapping)]
        if position is None:
            return next(
                (
                    item
                    for item in candidates
                    if str(item.get("intent") or item.get("action") or "").upper()
                    in {"OPEN", "ENTRY", "BUY", "SELL", "REVERSE"}
                ),
                None,
            )
        expected_exit = "EXIT_LONG" if position.side == "LONG" else "EXIT_SHORT"
        return next(
            (
                item
                for item in candidates
                if str(item.get("intent") or item.get("action") or "").upper()
                in {expected_exit, "CLOSE", "EXIT", "REVERSE"}
            ),
            None,
        )

    @staticmethod
    def _is_entry_signal(signal: Mapping[str, Any] | None) -> bool:
        if not isinstance(signal, Mapping):
            return False
        action = str(signal.get("action") or signal.get("side") or "").strip().upper()
        return action in {"BUY", "SELL", "LONG", "SHORT", "OPEN", "ENTRY", "REVERSE"}

    @staticmethod
    def _has_signal_rows_contract(payload: Any) -> bool:
        if not isinstance(payload, Mapping):
            return False
        if "signals" in payload:
            return True
        data = payload.get("data")
        return isinstance(data, Mapping) and "signals" in data

    @staticmethod
    def _workflow_run_signal_dsl_error(run: Any) -> str | None:
        for node_run in getattr(run, "node_runs", []) or []:
            if str(getattr(node_run, "nodeType", "") or "") != "decision.signal_rule_engine":
                continue
            error = str(getattr(node_run, "error", "") or "").strip()
            if not error:
                continue
            return (
                "Backtest signal computation cannot compile decision.signal_rule_engine DSL "
                f"at node {getattr(node_run, 'nodeId', '-') or '-'}: {error}"
            )
        return None

    @staticmethod
    def _workflow_run_failure_detail(run: Any) -> str | None:
        """Return the engine's failed-node context for a persisted backtest error."""
        for node_run in getattr(run, "node_runs", []) or []:
            if str(getattr(node_run, "status", "") or "") != "failed":
                continue
            error = str(getattr(node_run, "error", "") or "").strip()
            node_id = str(getattr(node_run, "nodeId", "") or "-")
            node_type = str(getattr(node_run, "nodeType", "") or "-")
            if error:
                return f"node {node_id} ({node_type}) failed: {error}"
            return f"node {node_id} ({node_type}) failed without an error detail"
        error = str(getattr(run, "error", "") or "").strip()
        return error or None

    @staticmethod
    def _signal_timestamp_value(row: Mapping[str, Any]) -> Any:
        return row.get("barTime") or row.get("bar_time") or row.get("time") or row.get("timestamp")

    @staticmethod
    def _signal_with_bar_timestamp(
        row: Mapping[str, Any],
        bar: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        timestamp = bar.get("timestamp") or bar.get("time")
        if timestamp is None:
            return row
        patched = dict(row)
        patched["timestamp"] = timestamp
        return patched

    def _build_vector_workflow_inputs(
        self,
        bars: list[dict[str, Any]],
        request: StudioBacktestRunCreateRequest,
        market_data: _BacktestMarketData | None = None,
        *, workflow: Any | None = None,
    ) -> dict[str, Any]:
        inputs: dict[str, Any] = {
            "bars": bars,
            "bar": bars[-1] if bars else None,
            "symbol": request.symbols[0],
            "timeframe": request.timeframe,
            **request.parameters.strategy_inputs,
        }
        if market_data is None:
            return inputs
        inputs["barsBySubscription"] = {
            f"{item.symbol}|{item.timeframe}": market_data.bars_by_subscription.get(item.node_id or "")
            or (
                market_data.primary_bars
                if item.symbol == market_data.primary_symbol and item.timeframe == market_data.primary_timeframe
                else []
            )
            for item in market_data.subscriptions
        }
        for subscription in market_data.subscriptions:
            if not subscription.node_id:
                continue
            node_bars = market_data.bars_by_subscription.get(subscription.node_id, [])
            inputs[subscription.node_id] = {
                "symbol": subscription.symbol,
                "timeframe": subscription.timeframe,
                "bars": node_bars,
            }
        return inputs

    @staticmethod
    def _normalize_signal_timestamp(value: Any) -> str | None:
        if isinstance(value, datetime):
            timestamp = value if value.tzinfo else value.replace(tzinfo=UTC)
            return timestamp.astimezone(UTC).isoformat()
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        with contextlib.suppress(ValueError):
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.astimezone(UTC).isoformat()
        return text.replace("Z", "+00:00")
