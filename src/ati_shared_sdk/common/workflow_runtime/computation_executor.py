"""Execute compiled feature plans without knowing any indicator implementation name."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from ati_shared_sdk.common.strategy_semantics.indicator_kernels.base import KernelExecutionContext

from .computation_contracts import (
    COMPUTATION_TRANSFORM_V1,
    CompiledComputation,
    CompiledComputationPlan,
    ComputationExecutionResult,
)
from .formula_feature_engine import evaluate_formula_expression, formula_feature_market_time


class ComputationExecutor:
    def __init__(self) -> None:
        self._kind_executors: dict[str, Callable[..., Mapping[str, Sequence[Any]]]] = {
            "indicator": self._execute_indicator,
            "formula": self._execute_formula,
        }

    def execute(
        self,
        plan: CompiledComputationPlan,
        rows: Sequence[Mapping[str, Any]],
        *,
        variables: Mapping[str, Any],
        node_config: Mapping[str, Any],
    ) -> ComputationExecutionResult:
        feature_rows = _base_feature_rows(rows, variables)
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
        for computation in plan.computations:
            resolved_inputs = {
                name: [self._resolve_series(ref, series, rows) for ref in reference.refs]
                if reference.value_type == "seriesList"
                else self._resolve_series(reference.refs[0], series, rows)
                for name, reference in computation.inputs.items()
            }
            executor = self._kind_executors[computation.kind]
            outputs = dict(executor(computation, context, resolved_inputs, series, feature_rows))
            expected_ports = set(computation.outputs)
            if set(outputs) != expected_ports:
                raise RuntimeError(
                    f"Kernel {computation.implementation_name}@{computation.implementation_version} "
                    f"returned ports {sorted(outputs)}; expected {sorted(expected_ports)}."
                )
            conditioned = self._apply_condition(computation, outputs, resolved_inputs, series, feature_rows)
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
        legacy_structure_rows = context.cached(("ae_smf", "1.0.0"))
        if plan.source_version == "indicator_pack.v2" and isinstance(legacy_structure_rows, Sequence):
            for index, compatibility_row in enumerate(legacy_structure_rows):
                if index < len(feature_rows) and isinstance(compatibility_row, Mapping):
                    for name, value in compatibility_row.items():
                        feature_rows[index].setdefault(name, value)
        return ComputationExecutionResult(
            feature_rows=tuple(feature_rows),
            feature_names=plan.output_aliases,
            required_history=plan.required_history,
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
        if computation.formula_tree is None:
            raise RuntimeError(f"Formula computation `{computation.computation_id}` has no compiled AST.")
        expression_series = dict(series)
        if not bool(computation.parameters.get("legacyFormula")):
            for name, values in resolved_inputs.items():
                if isinstance(values, Sequence) and (not values or not isinstance(values[0], Sequence) or isinstance(values[0], (str, bytes))):
                    expression_series[f"__input_{name}"] = values
        values: list[Any] = []
        for index, row in enumerate(rows):
            values.append(
                evaluate_formula_expression(
                    computation.formula_tree,
                    row,
                    series=expression_series,
                    index=index,
                )
            )
        return {"value": values}

    @staticmethod
    def _apply_condition(
        computation: CompiledComputation,
        outputs: Mapping[str, Sequence[Any]],
        resolved_inputs: Mapping[str, Sequence[Any] | Sequence[Sequence[Any]]],
        series: Mapping[str, Sequence[Any]],
        rows: Sequence[Mapping[str, Any]],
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
        for index, row in enumerate(rows):
            value = evaluate_formula_expression(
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
        timestamp = _timestamp_to_iso(row.get("time") or row.get("timestamp") or row.get("end") or row.get("start"))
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
                "time": formula_feature_market_time(row.get("time") or row.get("timestamp") or row.get("end") or row.get("start")),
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
    return {"version": "indicator_pack.v2", "features": features}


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
        elif semantic_type.endswith(".v1"):
            valid = isinstance(value, Mapping)
        if not valid:
            raise RuntimeError(
                f"Kernel {implementation} port {port} returned invalid {semantic_type} at row {index}."
            )


__all__ = ["ComputationExecutor"]
