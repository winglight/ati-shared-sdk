"""Execute compiled feature plans without knowing any indicator implementation name."""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from decimal import Decimal, InvalidOperation
from typing import Any

from ati_shared_sdk.common.strategy_semantics.indicator_kernels.base import KernelExecutionContext

from .computation_contracts import (
    COMPUTATION_TRANSFORM_V1,
    CompiledComputation,
    CompiledComputationPlan,
    ComputationExecutionResult,
)
from .formula_feature_engine import evaluate_formula_expression, evaluate_formula_expression_with_quality, formula_feature_market_time
from .formula_vectorized import try_evaluate_formula_vectorized
from .runtime_container_copy import _copy_runtime_containers


class ComputationExecutor:
    def __init__(self) -> None:
        self._kind_executors: dict[str, Callable[..., Mapping[str, Sequence[Any]]]] = {
            "indicator": self._execute_indicator,
            "formula": self._execute_formula,
        }

    def execute(self, plan, rows, *, variables, node_config, replay_state=None,
                allow_context_only=False):
        # A failed downstream kernel must not partially advance a checkpoint.
        staged = _copy_runtime_containers(replay_state) if replay_state is not None else None
        result = self._execute(plan, rows, variables=variables, node_config=node_config,
                               replay_state=staged, allow_context_only=allow_context_only)
        if replay_state is not None:
            replay_state.clear()
            replay_state.update(staged)
        return result

    def _execute(
        self,
        plan: CompiledComputationPlan,
        rows: Sequence[Mapping[str, Any]],
        *,
        variables: Mapping[str, Any],
        node_config: Mapping[str, Any],
        replay_state: dict[str, Any] | None = None,
        allow_context_only: bool = False,
    ) -> ComputationExecutionResult:
        if replay_state is not None:
            # Replay belongs to this node's admitted source partition, not the
            # workflow's decision clock (which can be a different timeframe).
            variables = _source_replay_variables(rows, variables)
        replay_offset = 0
        prior_rows = []
        if replay_state is not None:
            from .computation_replay import supports_computation_replay, replay_timestamp
            if not supports_computation_replay(plan):
                raise ValueError("computation_replay_plan_unsupported")
            if replay_state.setdefault("fingerprint", plan.fingerprint) != plan.fingerprint:
                raise ValueError("computation_replay_plan_changed")
            owner = (variables.get("symbol"), variables.get("timeframe"), variables.get("timezone"),
                     variables.get("__replayIntervalSeconds__"))
            if replay_state.setdefault("owner", owner) != owner:
                raise ValueError("computation_replay_source_changed")
            times = [replay_timestamp(row) for row in rows]
            if times != sorted(set(times)):
                raise ValueError("computation_replay_source_order_invalid")
            last_time = replay_state.get("last_time")
            rows = [row for row, stamp in zip(rows, times) if last_time is None or stamp > last_time]
            if not rows:
                if allow_context_only and replay_state.get("previous_rows"):
                    # An unchanged HTF stream may carry its closed context, but
                    # a stale/empty window must never synthesize a future row.
                    if last_time is None or last_time not in times:
                        raise ValueError("computation_replay_context_cursor_missing")
                    return ComputationExecutionResult(
                        feature_rows=tuple(_copy_runtime_containers(replay_state["previous_rows"])),
                        feature_names=plan.output_aliases,
                        required_history=plan.required_history,
                        source_rows=tuple(_copy_runtime_containers(replay_state["previous_source_rows"])),
                    )
                raise ValueError("computation_replay_page_not_advanced")
            if any(item.implementation_name in {"atr", "keltner_channels", 'pivot_high_low', 'confirmed_pivot_pools', 'liquidity_sweep', 'online_draw_on_liquidity_feature_set', 'ucb_threshold_by_trend_strength_regime'} for item in plan.computations):
                # Ordinary ATR infers its interval from the entire prefix.
                # Prove the median remains equal to the frozen timeframe.
                interval = variables.get("__replayIntervalSeconds__")
                if type(interval) is not int or interval <= 0:
                    raise ValueError("computation_replay_atr_interval_required")
                new_times = [replay_timestamp(row) for row in rows]
                clocks = ([last_time] if last_time is not None else []) + new_times
                deltas = [int((b - a).total_seconds()) for a, b in zip(clocks, clocks[1:])]
                count = replay_state.get("interval_count", 0) + len(deltas)
                nominal = replay_state.get("nominal_interval_count", 0) + deltas.count(interval)
                if any(delta < interval for delta in deltas) or (count and nominal * 2 <= count):
                    raise ValueError("computation_replay_atr_interval_unproven")
                replay_state.update(interval_count=count, nominal_interval_count=nominal)
            prior_rows = replay_state.get("previous_rows", [])
            replay_offset = len(prior_rows)
            rows = [*replay_state.get("previous_source_rows", []), *rows]
        feature_rows = _base_feature_rows(rows, variables)
        if plan.source_version == COMPUTATION_TRANSFORM_V1:
            # Feature transforms preserve upstream causal evidence. A later
            # availability or an open bar cannot become closed/on-time merely
            # because the same row passes through a mathematical projection.
            for target, source in zip(feature_rows, rows):
                for field in ("eventTime", "availableAt", "is_closed", "isClosed", "closed"):
                    if field in source:
                        target[field] = source[field]
                closure = [source[field] for field in ("is_closed", "isClosed", "closed") if field in source]
                if closure:
                    target["is_closed"] = all(value is True for value in closure)
        if replay_state is not None:
            feature_rows[:replay_offset] = [_copy_runtime_containers(row) for row in prior_rows]
            for index in range(replay_offset, len(feature_rows)):
                feature_rows[index]["barIndex"] = replay_state.get("count", 0) + index - replay_offset
        if plan.source_version == COMPUTATION_TRANSFORM_V1:
            source_fields = {str(name) for row in rows for name in row}
            collisions = sorted(source_fields & set(plan.output_aliases))
            if collisions:
                raise RuntimeError(
                    "Computation Transform output aliases collide with preserved source fields: "
                    + ", ".join(collisions)
                    + "."
                )
        series = _series_map(feature_rows, rows)
        context = KernelExecutionContext(
            rows=rows,
            variables=variables,
            node_config=_kernel_node_config(plan, node_config),
        )
        if replay_offset:
            context.memoize(("formula_replay_context",), lambda: (
                replay_offset, replay_state["count"] - replay_offset,
            ))
        # Carry opt-in causal quality across node boundaries, not just across
        # computations in one plan. Legacy frames without the sidecar are unchanged.
        inherited_aliases = {str(alias) for row in rows if isinstance(row.get("computationEvidence"), Mapping) for alias in row["computationEvidence"]}
        if inherited_aliases:
            quality = context.memoize(("feature_source_quality",), lambda: {})
            clocks = context.memoize(("causal_output_clocks",), lambda: {})
            for alias in inherited_aliases:
                quality[alias] = [dict(row.get("computationEvidence", {}).get(alias) or {"value": None, "status": "invalid", "reason": "missing_input", "reasons": ["missing_input"]}) for row in rows]
            for index, source in enumerate(rows):
                if source.get("availableAt") is not None:
                    clocks[index] = [source["availableAt"]]
        if plan.source_version == COMPUTATION_TRANSFORM_V1:
            clocks = context.memoize(("causal_output_clocks",), lambda: {})
            for index, source in enumerate(rows):
                if source.get("availableAt") is not None:
                    clocks[index] = [source["availableAt"]]
        indicator_cache: dict[tuple[Any, ...], Any] = {}
        for computation in plan.computations:
            resolved_inputs = {
                name: [self._resolve_series(ref, series, rows) for ref in reference.refs]
                if reference.value_type == "seriesList"
                else self._resolve_series(reference.refs[0], series, rows)
                for name, reference in computation.inputs.items()
            }
            executor = self._kind_executors[computation.kind]
            if replay_state is not None and computation.kind == "indicator":
                kernel_context = KernelExecutionContext(
                    rows=rows[replay_offset:], variables=variables, node_config=context.node_config,
                    _cache=indicator_cache,
                    replay_state=replay_state.setdefault("kernels", {}).setdefault(computation.computation_id, {}),
                )
                outputs = dict(executor(computation, kernel_context,
                    {key: ([list(value)[replay_offset:] for value in values]
                           if computation.inputs[key].value_type == "seriesList"
                           else values[replay_offset:])
                     for key, values in resolved_inputs.items()},
                    {key: values[replay_offset:] for key, values in series.items()}, feature_rows[replay_offset:]))
                for port, alias in computation.outputs.items():
                    outputs[port] = [row.get(alias) for row in prior_rows] + list(outputs[port])
                effective = kernel_context.cached(("causal_effective_rows",))
                if effective is not None:
                    context._cache[("causal_effective_rows",)] = [*prior_rows, *effective]
                for name in ("causal_output_clocks", "causal_output_ends"):
                    values = kernel_context.cached((name,))
                    if values is not None:
                        destination = context.memoize((name,), lambda: {})
                        destination.update({index + replay_offset: value for index, value in values.items()})
            else:
                outputs = dict(executor(computation, context, resolved_inputs, series, feature_rows))
                if replay_state is not None:
                    for port, alias in computation.outputs.items():
                        outputs[port] = [row.get(alias) for row in prior_rows] + list(outputs[port])[replay_offset:]
            quality = context.memoize(("feature_source_quality",), lambda: {})
            if "evidence" in outputs and "value" in outputs and "value" in computation.outputs:
                evidence = outputs["evidence"]
                if all(isinstance(item, Mapping) and "status" in item for item in evidence):
                    quality[computation.outputs["value"]] = evidence
            expected_ports = set(computation.outputs)
            if set(outputs) != expected_ports:
                raise RuntimeError(
                    f"Kernel {computation.implementation_name}@{computation.implementation_version} "
                    f"returned ports {sorted(outputs)}; expected {sorted(expected_ports)}."
                )
            conditioned = self._apply_condition(computation, outputs, resolved_inputs, series, feature_rows, context=context)
            for port, alias in computation.outputs.items():
                values = list(conditioned[port])
                if len(values) != len(feature_rows):
                    raise RuntimeError(
                        f"Kernel {computation.implementation_name}@{computation.implementation_version} "
                        f"port {port} returned {len(values)} rows; expected {len(feature_rows)}."
                    )
                series[alias] = values
                for index, value in enumerate(values):
                    feature_rows[index][alias] = value
        # New causal kernels supply their actual availability, including late data
        # and revisions. Legacy plans have no clock entry and retain their output.
        causal_clocks = context.cached(("causal_output_clocks",))
        effective_rows = context.cached(("causal_effective_rows",))
        if effective_rows is not None:
            for index, effective in enumerate(effective_rows):
                closure = [effective[key] for key in ("is_closed", "closed", "isClosed") if key in effective]
                feature_rows[index]["is_closed"] = bool(closure) and all(value is True for value in closure)
                for field in ("availableAt", "revisionAvailableAt", "sourceAvailableAt", "sourceRevisionAvailableAt", "availabilityBasis", "actualPIT", "barEnd", "sessionId", "contract", "snapshotObservedAt", "referencePreparedAt", "referenceSelectionStartedAt", "sourceDatasetVersion", "sourceManifestHash", "symbol", "timeframe", "session", "calendarId", "calendarVersion", "dataVersion"):
                    if field in effective:
                        feature_rows[index][field] = effective[field]
                    elif field == "revisionAvailableAt":
                        feature_rows[index].pop(field, None)
        if isinstance(causal_clocks, Mapping):
            for index, clock_values in causal_clocks.items():
                source_clock = _timestamp_to_iso((effective_rows or rows)[index].get("availableAt"))
                candidates = [_timestamp_to_iso(value) for value in clock_values]
                candidates.append(source_clock)
                available = [value for value in candidates if value is not None]
                if available:
                    feature_rows[index]["availableAt"] = max(available, key=_clock_order_key)
                if effective_rows is None and any(key in rows[index] for key in ("is_closed", "closed", "isClosed")):
                    feature_rows[index]["is_closed"] = all(rows[index][key] is True for key in ("is_closed", "closed", "isClosed") if key in rows[index])
        causal_ends = context.cached(("causal_output_ends",))
        if isinstance(causal_ends, Mapping):
            for index, end in causal_ends.items():
                feature_rows[index]["end"] = _timestamp_to_iso(end)
        quality = context.cached(("feature_source_quality",))
        if quality:
            for index, row in enumerate(feature_rows):
                row["computationEvidence"] = {alias: evidence[index] for alias, evidence in quality.items()}
        legacy_structure_rows = context.cached(("ae_smf", "1.0.0"))
        if plan.source_version == "indicator_pack.v2" and isinstance(legacy_structure_rows, Sequence):
            for index, compatibility_row in enumerate(legacy_structure_rows):
                if index < len(feature_rows) and isinstance(compatibility_row, Mapping):
                    for name, value in compatibility_row.items():
                        feature_rows[index].setdefault(name, value)
        if replay_state is not None and replay_offset:
            # Retained rows are context, not freshly evaluated observations.
            # In particular do not rewrite their causal evidence as cold-start
            # warmup while evaluating a formula on the bounded suffix.
            feature_rows[:replay_offset] = [_copy_runtime_containers(row) for row in prior_rows]
        if replay_state is not None and len(feature_rows) > replay_offset:
            from .computation_replay import replay_timestamp, formula_replay_history
            replay_state["last_time"] = replay_timestamp(rows[-1])
            replay_state["count"] = replay_state.get("count", 0) + len(feature_rows) - replay_offset
            keep = max(1, max((
                max(item.required_history.bar_warmup, formula_replay_history(item.formula_tree))
                for item in plan.computations if item.kind == "formula"
            ), default=0))
            replay_state["previous_rows"] = [dict(row) for row in feature_rows[-keep:]]
            replay_state["previous_source_rows"] = [dict(row) for row in rows[-keep:]]
        return ComputationExecutionResult(
            feature_rows=tuple(feature_rows),
            feature_names=plan.output_aliases,
            required_history=plan.required_history,
            source_rows=tuple(rows) if replay_state is not None else None,
        )

    @staticmethod
    def _resolve_series(ref: str, series: Mapping[str, Sequence[Any]], rows: Sequence[Mapping[str, Any]]) -> Sequence[Any]:
        if ref == "bar.frame":
            return rows
        name = ref.split(".", 1)[1]
        try:
            return series[name]
        except KeyError as exc:
            raise RuntimeError(f"Unknown compiled input reference `{ref}`.") from exc

    @staticmethod
    def _execute_indicator(
        computation: CompiledComputation,
        context: KernelExecutionContext,
        resolved_inputs: Mapping[str, Sequence[Any] | Sequence[Sequence[Any]]],
        series: Mapping[str, Sequence[Any]],
        rows: Sequence[Mapping[str, Any]],
    ) -> Mapping[str, Sequence[Any]]:
        if computation.kernel is None:
            raise RuntimeError(f"Indicator computation `{computation.computation_id}` has no resolved kernel.")
        from ..historical_runtime.event_trace import emit_trace
        emit_trace('COMPUTATION', nodeId=context.variables.get('__executionTraceNodeId__'),
            computationId=computation.computation_id, implementation=computation.implementation_name,
            implementationVersion=computation.implementation_version, rowCount=len(context.rows),
            mode='RECURSIVE_CHECKPOINT' if context.replay_state is not None else 'FULL_REPLAY',
            numericOperations='NOT_COUNTED')
        all_outputs = computation.kernel.compute(context, resolved_inputs, computation.parameters)
        selected = {port: all_outputs[port] for port in computation.outputs}
        definitions = {port.name: port for port in computation.kernel.definition.output_ports}
        for port, values in selected.items():
            _validate_kernel_port_values(
                values,
                data_type=definitions[port].data_type,
                nullable=definitions[port].nullable,
                implementation=f"{computation.implementation_name}@{computation.implementation_version}",
                port=port,
            )
        return selected

    @staticmethod
    def _execute_formula(
        computation: CompiledComputation,
        context: KernelExecutionContext,
        resolved_inputs: Mapping[str, Sequence[Any] | Sequence[Sequence[Any]]],
        series: Mapping[str, Sequence[Any]],
        rows: Sequence[Mapping[str, Any]],
    ) -> Mapping[str, Sequence[Any]]:
        from ..historical_runtime.event_trace import emit_trace
        emit_trace('COMPUTATION', nodeId=context.variables.get('__executionTraceNodeId__'),
            computationId=computation.computation_id, implementation=computation.implementation_name,
            implementationVersion=computation.implementation_version, rowCount=len(rows),
            mode='FORMULA_EVALUATION', numericOperations='NOT_COUNTED')
        if computation.formula_tree is None:
            raise RuntimeError(f"Formula computation `{computation.computation_id}` has no compiled AST.")
        expression_series = dict(series)
        if not bool(computation.parameters.get("legacyFormula")):
            for name, values in resolved_inputs.items():
                if isinstance(values, Sequence) and (not values or not isinstance(values[0], Sequence) or isinstance(values[0], (str, bytes))):
                    expression_series[f"__input_{name}"] = values
        values: list[Any] = []
        uses_safe_log = any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"ln", "log"} for node in ast.walk(computation.formula_tree))
        preserve_source_clock = context.node_config.get("preserveSourceAvailability") is True
        needs_quality = uses_safe_log or preserve_source_clock or context.cached(("causal_output_clocks",)) is not None
        if not needs_quality:
            batched_values = try_evaluate_formula_vectorized(
                computation.formula_tree, expression_series, len(rows),
            )
            if batched_values is not None:
                return {"value": batched_values}
        if needs_quality:
            clocks = context.memoize(("causal_output_clocks",), lambda: {})
            quality = context.memoize(("feature_source_quality",), lambda: {})
            source_quality = dict(quality)
            for name, reference in computation.inputs.items():
                if len(reference.refs) == 1 and reference.refs[0].startswith(("feature.", "source.")):
                    alias = reference.refs[0].split(".", 1)[1]
                    if alias in quality:
                        source_quality[f"__input_{name}"] = quality[alias]
            output_quality = []
            actual_availability = []
            effective_rows = context.cached(("causal_effective_rows",)) or context.rows
            for index, source in enumerate(effective_rows):
                times = [_timestamp_to_iso(source.get("availableAt")), _timestamp_to_iso(source.get("revisionAvailableAt"))]
                if preserve_source_clock:
                    times.append(_timestamp_to_iso(source.get("end")))
                times.extend(_timestamp_to_iso(value) for value in clocks.get(index, []))
                times = [value for value in times if value is not None]
                actual_availability.append(max(times, key=_clock_order_key) if times else None)
            expression_series["availableAt"] = actual_availability
            expression_series["revisionAvailableAt"] = [source.get("revisionAvailableAt") for source in effective_rows]
            if uses_safe_log:
                # Existing raw normalization coerces numeric strings and bools;
                # the new typed log contract must validate the original inputs.
                for field in ("open", "high", "low", "close", "volume"):
                    expression_series[field] = [source.get(field) for source in context.rows]
                for name, reference in computation.inputs.items():
                    if len(reference.refs) == 1 and reference.refs[0].startswith(("bar.", "source.")):
                        field = reference.refs[0].split(".", 1)[1]
                        if field in {"open", "high", "low", "close", "volume"}:
                            expression_series[f"__input_{name}"] = expression_series[field]
        replay_offset, index_origin = context.cached(("formula_replay_context",)) or (0, 0)
        for index, row in enumerate(rows):
            if needs_quality:
                # A retained row was evaluated with its own complete window.
                # Recomputing it on this page can turn valid lagged evidence
                # into warmup and change a later formula's decision clock.
                evidence = (row.get("formulaEvidence", {}).get(computation.computation_id)
                            if index < replay_offset else None)
                if evidence is None:
                    evidence = evaluate_formula_expression_with_quality(
                        computation.formula_tree, row, series=expression_series, index=index, source_quality=source_quality,
                    )
                    if index_origin:
                        for event in evidence["functionDiagnostics"]:
                            event["rowIndex"] += index_origin
                            event["sourceIndex"] += index_origin
                            event["sourceIndices"] = [position + index_origin for position in event["sourceIndices"]]
                # Additive evidence only for the new extension; existing formula
                # rows and outputs remain byte-for-byte shape compatible.
                row.setdefault("formulaEvidence", {})[computation.computation_id] = evidence
                output_quality.append(evidence)
                if evidence.get("availableAt") is not None:
                    clocks.setdefault(index, []).append(evidence["availableAt"])
                values.append(evidence["value"])
                continue
            values.append(
                evaluate_formula_expression(
                    computation.formula_tree,
                    row,
                    series=expression_series,
                    index=index,
                )
            )
        if needs_quality:
            quality[computation.outputs["value"]] = output_quality
        return {"value": values}

    @staticmethod
    def _apply_condition(
        computation: CompiledComputation,
        outputs: Mapping[str, Sequence[Any]],
        resolved_inputs: Mapping[str, Sequence[Any] | Sequence[Sequence[Any]]],
        series: Mapping[str, Sequence[Any]],
        rows: Sequence[Mapping[str, Any]],
        *,
        context: KernelExecutionContext | None = None,
    ) -> Mapping[str, Sequence[Any]]:
        if computation.condition.condition_type == "always":
            return outputs
        if computation.condition.tree is None:
            raise RuntimeError(f"Condition for `{computation.computation_id}` has no compiled AST.")
        condition_series = dict(series)
        for name, values in resolved_inputs.items():
            if isinstance(values, Sequence) and (not values or not isinstance(values[0], Sequence) or isinstance(values[0], (str, bytes))):
                condition_series[f"__input_{name}"] = values
        mask: list[bool] = []
        source_quality = dict(context.cached(("feature_source_quality",)) or {}) if context is not None else {}
        for name, reference in computation.inputs.items():
            if len(reference.refs) == 1 and reference.refs[0].startswith(("feature.", "source.")):
                alias = reference.refs[0].split(".", 1)[1]
                if alias in source_quality:
                    source_quality[f"__input_{name}"] = source_quality[alias]
        batched_values = (
            try_evaluate_formula_vectorized(computation.condition.tree, condition_series, len(rows))
            if not source_quality else None
        )
        for index, row in enumerate(rows):
            value = batched_values[index] if batched_values is not None else evaluate_formula_expression_with_quality(
                computation.condition.tree, row, series=condition_series, index=index,
                source_quality=source_quality,
            )["value"] if source_quality else evaluate_formula_expression(
                computation.condition.tree,
                row,
                series=condition_series,
                index=index,
            )
            if value is None and computation.condition.on_null == "fail":
                raise RuntimeError(f"Condition for `{computation.computation_id}` evaluated to null at row {index}.")
            mask.append(bool(value) if value is not None else False)
        return {
            port: [value if mask[index] else None for index, value in enumerate(values)]
            for port, values in outputs.items()
        }


def _base_feature_rows(rows: Sequence[Mapping[str, Any]], variables: Mapping[str, Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        # Feature rows carry local HH:MM:SS in `time`; it must not shadow the
        # canonical instant when another computation node consumes the frame.
        timestamp = _timestamp_to_iso(row.get("timestamp") or row.get("time") or row.get("end") or row.get("start"))
        timeframe = str(row.get("timeframe") or row.get("interval") or variables.get("timeframe") or "5m")
        end = _timestamp_to_iso(row.get("end"))
        if end is None and timestamp is not None:
            parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            end = (parsed + timedelta(seconds=_interval_seconds(timeframe))).astimezone(UTC).isoformat()
        normalized = dict(row)
        normalized.update(
            {
                "symbol": row.get("symbol") or variables.get("symbol"),
                "barIndex": index,
                "open": _number(row.get("open")),
                "high": _number(row.get("high")),
                "low": _number(row.get("low")),
                "close": _number(row.get("close")),
                "volume": _number(row.get("volume")),
                "timestamp": timestamp,
                "end": end,
                "eventTime": timestamp,
                "availableAt": end,
                "is_closed": True,
                "time": formula_feature_market_time(timestamp),
                "timeframe": timeframe,
            }
        )
        result.append(normalized)
    return result


def _series_map(feature_rows: Sequence[Mapping[str, Any]], source_rows: Sequence[Mapping[str, Any]]) -> dict[str, Sequence[Any]]:
    field_names = {
        str(name)
        for row in (*feature_rows, *source_rows)
        for name in row
    }
    result: dict[str, Sequence[Any]] = {
        name: [row.get(name) for row in feature_rows]
        for name in sorted(field_names)
    }
    result["hlc3"] = [
        None if row.get("high") is None or row.get("low") is None or row.get("close") is None else (float(row["high"]) + float(row["low"]) + float(row["close"])) / 3.0
        for row in feature_rows
    ]
    result["ohlc4"] = [
        None if any(row.get(name) is None for name in ("open", "high", "low", "close")) else sum(float(row[name]) for name in ("open", "high", "low", "close")) / 4.0
        for row in feature_rows
    ]
    result["frame"] = source_rows
    return result


def _kernel_node_config(plan: CompiledComputationPlan, original: Mapping[str, Any]) -> Mapping[str, Any]:
    if plan.source_version == "indicator_pack.v2":
        return original
    features = [
        {
            "type": item.implementation_name,
            "params": dict(item.parameters),
            "outputs": list(item.outputs.values()),
        }
        for item in plan.computations
        if item.kind == "indicator"
    ]
    return {"version": "indicator_pack.v2", "features": features,
            **({'preserveSourceAvailability': True} if original.get('preserveSourceAvailability') is True else {})}


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _timestamp_to_iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        parsed = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat()
    if not isinstance(value, str) or not value.strip():
        return None
    return _timestamp_text_to_iso(value)


@lru_cache(maxsize=65_536)
def _clock_order_key(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@lru_cache(maxsize=65_536)
def _timestamp_text_to_iso(value: str) -> str | None:
    # Formula chains repeatedly inspect the same immutable source clocks.
    # Cache conversion only; availability and revision decisions remain per row.
    normalized = value.strip().replace("Z", "+00:00") if value.strip().endswith("Z") else value.strip()
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def _interval_seconds(value: str) -> int:
    text = value.strip().lower()
    if text.endswith("m") and text[:-1].isdigit():
        return int(text[:-1]) * 60
    if text.endswith("h") and text[:-1].isdigit():
        return int(text[:-1]) * 3600
    if text.endswith("d") and text[:-1].isdigit():
        return int(text[:-1]) * 86400
    return 300


def _validate_kernel_port_values(
    values: Sequence[Any],
    *,
    data_type: str,
    nullable: bool,
    implementation: str,
    port: str,
) -> None:
    semantic_type = data_type.removeprefix("series<").removesuffix(">").split("|", 1)[0]
    for index, value in enumerate(values):
        if value is None:
            if nullable or "null" in data_type:
                continue
            raise RuntimeError(f"Kernel {implementation} port {port} returned null at row {index}.")
        valid = True
        if semantic_type == "number":
            valid = isinstance(value, (int, float)) and not isinstance(value, bool)
        elif semantic_type == "integer":
            valid = isinstance(value, int) and not isinstance(value, bool)
        elif semantic_type == "string":
            valid = isinstance(value, str)
        elif semantic_type == "decimal-string":
            try:
                valid = isinstance(value, str) and Decimal(value).is_finite()
            except (InvalidOperation, ValueError):
                valid = False
        elif semantic_type == "boolean":
            valid = isinstance(value, bool)
        elif semantic_type == "liquidityLevelEvents.v1":
            import math
            valid = isinstance(value, list) and len(value) <= 1024
            if valid:
                for event in value:
                    if (not isinstance(event, Mapping) or set(event) != {"level","originBarIndex","side","sourceClass","kind"}
                            or type(event["originBarIndex"]) is not int or event["originBarIndex"] < 0
                            or type(event["side"]) is not int or event["side"] not in (-1,1)
                            or type(event["sourceClass"]) is not int or not 0 <= event["sourceClass"] <= 1000000
                            or not isinstance(event["kind"], str) or len(event["kind"]) > 128
                            or (event["level"] is not None and (isinstance(event["level"],bool)
                                or not isinstance(event["level"],(int,float)) or not math.isfinite(event["level"])))):
                        valid = False
                        break
        elif semantic_type.endswith(".v1"):
            valid = isinstance(value, Mapping)
        if not valid:
            raise RuntimeError(
                f"Kernel {implementation} port {port} returned invalid {semantic_type} at row {index}."
            )


__all__ = ["ComputationExecutor"]



def _source_replay_variables(rows, variables):
    from ..market_data.timeframes import normalise_bar_timeframe
    import re
    result = dict(variables)
    for field in ('symbol', 'timeframe'):
        values = {row.get(field) for row in rows if row.get(field) is not None}
        if len(values) > 1 or (values and any(row.get(field) is None for row in rows)):
            raise ValueError('computation_replay_mixed_source_partition')
        if values:
            result[field] = next(iter(values))
    timeframe = result.get('timeframe')
    if timeframe is not None:
        token = normalise_bar_timeframe(timeframe)
        match = re.fullmatch(r'bar_(\d+)(s|m|h|d|w)', token)
        # Calendar months/years cannot be approximated as a fixed interval.
        if match:
            result['__replayIntervalSeconds__'] = int(match[1]) * {'s':1,'m':60,'h':3600,'d':86400,'w':604800}[match[2]]
        else:
            result.pop('__replayIntervalSeconds__', None)
    return result
