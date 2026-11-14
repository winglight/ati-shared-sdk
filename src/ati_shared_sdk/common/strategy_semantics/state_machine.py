"""Deterministic batch and incremental declarative feature state machines."""

from __future__ import annotations

import ast
import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from .feature_frame import normalize_feature_frame, partition_feature_frame
from ..market_clock_context import (MARKET_CLOCK_FEATURES, MARKET_CLOCK_VERSION,
    validate_market_clock_config, project_market_clock_rows, market_clock_partition_scope)
from .window_dsl import (
    CompiledExpression,
    coerce_expression_number,
    compile_expression,
    compile_window_program,
    evaluate_expression,
    evaluate_window_program,
    expression_required_lookback,
    expression_requires_unbounded_history,
    WINDOW_FUNCTIONS,
    WINDOW_DSL_VERSION,
    _PREFIX_VALUE_ERRORS,
    _prepare_scalar_expression,
)


STATE_MACHINE_VERSION = "feature_state_machine.v1"
_HISTORY_VALUE_ENCODING = "window_values.v1"

_CONFIG_FIELDS = frozenset(
    {"version", "partitionBy", "orderBy", "evaluation", "parameters", "windows", "stores", "machines", "exports", "executionPositionContext", "marketClockContext"}
)
_EVALUATION_FIELDS = frozenset({"trigger", "transitionPolicy", "assignments", "nullConditionPolicy"})
_MACHINE_FIELDS = frozenset({"id", "initialState", "variables", "stores", "transitions"})
_TRANSITION_FIELDS = frozenset({"id", "from", "to", "priority", "when", "set", "storeOps"})
_STORE_FIELDS = frozenset({"type", "maxItems", "maxAgeBars", "deduplicateBy", "overflowPolicy"})
_STORE_OPERATION_FIELDS = frozenset({"store", "op", "value", "when", "mark"})


class StateMachineError(ValueError):
    def __init__(self, message: str, *, code: str, path: str, machine_id: str | None = None, transition_id: str | None = None) -> None:
        super().__init__(message)
        self.code, self.path, self.machine_id, self.transition_id = code, path, machine_id, transition_id


def _reject_unknown_fields(
    value: Mapping[str, Any],
    allowed: frozenset[str],
    *,
    path: str,
    machine_id: str | None = None,
    transition_id: str | None = None,
) -> None:
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise StateMachineError(
            f"Unsupported field(s): {', '.join(unknown)}.",
            code="state_machine_unknown_field",
            path=f"{path}.{unknown[0]}",
            machine_id=machine_id,
            transition_id=transition_id,
        )


def _reject_bare_parameter_references(
    expression: CompiledExpression,
    parameter_names: frozenset[str],
    *,
    path: str,
    machine_id: str | None = None,
    transition_id: str | None = None,
) -> None:
    bare_parameters = sorted(expression.names & parameter_names)
    if bare_parameters:
        name = bare_parameters[0]
        raise StateMachineError(
            f"State-machine parameter '{name}' must be referenced as 'parameters.{name}'.",
            code="state_machine_parameter_reference_invalid",
            path=path,
            machine_id=machine_id,
            transition_id=transition_id,
        )


def _reject_unknown_expression_references(
    expression: CompiledExpression,
    available_names: frozenset[str],
    *,
    path: str,
    machine_id: str | None = None,
    transition_id: str | None = None,
) -> None:
    builtins = WINDOW_FUNCTIONS | {"True", "False", "None", "true", "false", "null"}
    unknown = sorted(expression.names - available_names - builtins)
    if unknown:
        name = unknown[0]
        raise StateMachineError(
            f"Expression references '{name}', but no upstream node or state-machine scope declares it.",
            code="state_machine_expression_reference_unknown",
            path=path,
            machine_id=machine_id,
            transition_id=transition_id,
        )


@dataclass(frozen=True)
class CompiledTransition:
    transition_id: str
    from_states: tuple[str, ...]
    to_state: str
    priority: int
    declaration_index: int
    when: CompiledExpression
    assignments: Mapping[str, CompiledExpression]
    store_ops: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class CompiledMachine:
    machine_id: str
    initial_state: str
    variables: Mapping[str, Any]
    stores: Mapping[str, Mapping[str, Any]]
    transitions: tuple[CompiledTransition, ...]


@dataclass(frozen=True)
class CompiledStateMachineProgram:
    config: Mapping[str, Any]
    config_hash: str
    partition_by: tuple[str, ...]
    windows: Any
    machines: tuple[CompiledMachine, ...]
    exports: Mapping[str, CompiledExpression]
    required_lookback: int
    requires_unbounded_history: bool = False
    export_shorthand_names: frozenset[str] = frozenset()
    registered_program: Any = None


@dataclass
class StateMachineScanResult:
    feature_rows: list[dict[str, Any]]
    checkpoints: dict[str, dict[str, Any]]
    transition_trace: list[dict[str, Any]]
    required_warmup: int


def _conjunction_terms(expression: CompiledExpression) -> frozenset[str]:
    def collect(node: ast.AST) -> list[ast.AST]:
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
            return [term for value in node.values for term in collect(value)]
        return [node]

    return frozenset(ast.dump(node, include_attributes=False) for node in collect(expression.tree.body))


def _validate_first_match_transition_order(
    transitions: Sequence[CompiledTransition],
    *,
    path: str,
    machine_id: str,
) -> None:
    for earlier_index, earlier in enumerate(transitions):
        earlier_terms = _conjunction_terms(earlier.when)
        for later in transitions[earlier_index + 1 :]:
            states_overlap = (
                "*" in earlier.from_states
                or "*" in later.from_states
                or bool(set(earlier.from_states) & set(later.from_states))
            )
            if not states_overlap:
                continue
            later_terms = _conjunction_terms(later.when)
            if earlier_terms and earlier_terms < later_terms:
                raise StateMachineError(
                    f"Transition '{later.transition_id}' is unreachable because broader transition "
                    f"'{earlier.transition_id}' is evaluated first. Higher numeric priority runs first; "
                    "raise the specific transition priority or lower the fallback priority.",
                    code="state_machine_shadowed_transition",
                    path=f"{path}.transitions[{later.declaration_index}].priority",
                    machine_id=machine_id,
                    transition_id=later.transition_id,
                )


def compile_state_machine_config(
    config: Mapping[str, Any],
    *,
    available_features: Sequence[str] | frozenset[str] | set[str] | None = None,
) -> CompiledStateMachineProgram:
    if config.get("version") == "feature_state_machine.registered.v1":
        from .registered_state_programs import compile_registered_program
        return compile_registered_program(config, available_features=available_features)
    _reject_unknown_fields(config, _CONFIG_FIELDS, path="config")
    if config.get("version") != STATE_MACHINE_VERSION:
        raise StateMachineError("Unsupported state-machine version.", code="state_machine_version_unsupported", path="config.version")
    if config.get('executionPositionContext') not in (None, 'native_flat_pending.v1', 'native_entry_capacity.v1'):
        raise StateMachineError('Unsupported execution position context.', code='execution_position_context_invalid', path='config.executionPositionContext')
    market_clock = config.get('marketClockContext')
    if 'marketClockContext' in config:
        try:
            validate_market_clock_config(market_clock)
        except ValueError as exc:
            raise StateMachineError(str(exc), code='market_clock_context_invalid', path='config.marketClockContext') from exc
    # These are provider-owned names, never strategy variables/windows/exports.
    declared = set(config.get('windows') or {}) | set(config.get('exports') or {}) | set(config.get('parameters') or {}) | set(config.get('stores') or {})
    for raw in config.get('machines') or []:
        if isinstance(raw, Mapping):
            declared.update(raw.get('variables') or {})
            declared.update(raw.get('stores') or {})
    if declared & MARKET_CLOCK_FEATURES:
        raise StateMachineError('Market clock fields are reserved.', code='market_clock_reserved_field', path='config')
    evaluation = config.get("evaluation") or {}
    if not isinstance(evaluation, Mapping):
        raise StateMachineError("evaluation must be an object.", code="state_machine_policy_invalid", path="config.evaluation")
    _reject_unknown_fields(evaluation, _EVALUATION_FIELDS, path="config.evaluation")
    required = {"trigger": "bar_close", "transitionPolicy": "first_match", "assignments": "simultaneous", "nullConditionPolicy": "false"}
    for key, expected in required.items():
        if evaluation.get(key, expected) != expected:
            raise StateMachineError(f"Unsupported evaluation policy for {key}.", code="state_machine_policy_invalid", path=f"config.evaluation.{key}")
    parameter_names = frozenset(str(name) for name in dict(config.get("parameters") or {}))
    windows = compile_window_program(config.get("windows") or {})
    upstream_names = frozenset(str(name) for name in (available_features or ()))
    if market_clock is not None:
        upstream_names |= MARKET_CLOCK_FEATURES
    window_names = frozenset(windows.outputs)
    for name, expression in windows.outputs.items():
        _reject_bare_parameter_references(
            expression,
            parameter_names,
            path=f"config.windows.{name}",
        )
        if available_features is not None:
            _reject_unknown_expression_references(
                expression,
                upstream_names | window_names | {"parameters"},
                path=f"config.windows.{name}",
            )
    machines: list[CompiledMachine] = []
    seen_machine_ids: set[str] = set()
    for machine_index, raw_machine in enumerate(config.get("machines") or []):
        if not isinstance(raw_machine, Mapping):
            raise StateMachineError(
                "Machine must be an object.",
                code="state_machine_machine_invalid",
                path=f"config.machines[{machine_index}]",
            )
        machine_id = str(raw_machine.get("id") or "").strip()
        path = f"config.machines[{machine_index}]"
        _reject_unknown_fields(raw_machine, _MACHINE_FIELDS, path=path, machine_id=machine_id or None)
        if not machine_id or machine_id in seen_machine_ids:
            raise StateMachineError("Machine id must be unique.", code="state_machine_duplicate_machine", path=f"{path}.id", machine_id=machine_id or None)
        seen_machine_ids.add(machine_id)
        variables = dict(raw_machine.get("variables") or {})
        stores = {**dict(config.get("stores") or {}), **dict(raw_machine.get("stores") or {})}
        for store_name, store_spec in stores.items():
            if not isinstance(store_spec, Mapping) or int(store_spec.get("maxItems") or 0) < 1:
                raise StateMachineError("Bounded stores require maxItems >= 1.", code="state_machine_store_invalid", path=f"{path}.stores.{store_name}", machine_id=machine_id)
            _reject_unknown_fields(
                store_spec,
                _STORE_FIELDS,
                path=f"{path}.stores.{store_name}",
                machine_id=machine_id,
            )
        transitions: list[CompiledTransition] = []
        seen_transition_ids: set[str] = set()
        for transition_index, raw_transition in enumerate(raw_machine.get("transitions") or []):
            if not isinstance(raw_transition, Mapping):
                raise StateMachineError(
                    "Transition must be an object.",
                    code="state_machine_transition_invalid",
                    path=f"{path}.transitions[{transition_index}]",
                    machine_id=machine_id,
                )
            transition_id = str(raw_transition.get("id") or "").strip()
            transition_path = f"{path}.transitions[{transition_index}]"
            _reject_unknown_fields(
                raw_transition,
                _TRANSITION_FIELDS,
                path=transition_path,
                machine_id=machine_id,
                transition_id=transition_id or None,
            )
            if not transition_id or transition_id in seen_transition_ids:
                raise StateMachineError("Transition id must be unique.", code="state_machine_duplicate_transition", path=f"{transition_path}.id", machine_id=machine_id, transition_id=transition_id or None)
            seen_transition_ids.add(transition_id)
            raw_from = raw_transition.get("from", ["*"])
            from_states = (raw_from,) if isinstance(raw_from, str) else tuple(str(item) for item in raw_from)
            assignments = {
                str(name): compile_expression(str(expression), path=f"{transition_path}.set.{name}")
                for name, expression in dict(raw_transition.get("set") or {}).items()
            }
            condition = compile_expression(
                str(raw_transition.get("when") or "False"),
                path=f"{transition_path}.when",
            )
            _reject_bare_parameter_references(
                condition,
                parameter_names,
                path=f"{transition_path}.when",
                machine_id=machine_id,
                transition_id=transition_id,
            )
            if available_features is not None:
                expression_scope = upstream_names | window_names | frozenset(variables) | {
                    "barIndex", "parameters", "machine",
                }
                _reject_unknown_expression_references(
                    condition,
                    frozenset(expression_scope),
                    path=f"{transition_path}.when",
                    machine_id=machine_id,
                    transition_id=transition_id,
                )
            for name, expression in assignments.items():
                _reject_bare_parameter_references(
                    expression,
                    parameter_names,
                    path=f"{transition_path}.set.{name}",
                    machine_id=machine_id,
                    transition_id=transition_id,
                )
                if available_features is not None:
                    _reject_unknown_expression_references(
                        expression,
                        frozenset(expression_scope),
                        path=f"{transition_path}.set.{name}",
                        machine_id=machine_id,
                        transition_id=transition_id,
                    )
            unknown = set(assignments) - set(variables)
            if unknown:
                raise StateMachineError(f"Unknown variables: {', '.join(sorted(unknown))}", code="state_machine_unknown_variable", path=f"{transition_path}.set", machine_id=machine_id, transition_id=transition_id)
            transitions.append(CompiledTransition(
                transition_id=transition_id, from_states=from_states, to_state=str(raw_transition.get("to") or ""),
                priority=int(raw_transition.get("priority", 0)), declaration_index=transition_index,
                when=condition, assignments=assignments,
                store_ops=tuple(
                    _compile_store_ops(
                        raw_transition.get("storeOps") or [],
                        stores,
                        transition_path,
                        machine_id,
                        transition_id,
                        parameter_names,
                        frozenset(expression_scope) if available_features is not None else None,
                    )
                ),
            ))
        ordered_transitions = tuple(sorted(transitions, key=lambda item: (-item.priority, item.declaration_index)))
        _validate_first_match_transition_order(
            ordered_transitions,
            path=path,
            machine_id=machine_id,
        )
        machines.append(CompiledMachine(
            machine_id=machine_id, initial_state=str(raw_machine.get("initialState") or "IDLE"), variables=variables, stores=stores,
            transitions=ordered_transitions,
        ))
    exports = {str(name): compile_expression(str(expression), path=f"config.exports.{name}") for name, expression in dict(config.get("exports") or {}).items()}
    variable_owners: dict[str, list[str]] = {}
    shorthand_names: set[str] = set()
    for machine in machines:
        for variable in machine.variables:
            variable_owners.setdefault(str(variable), []).append(machine.machine_id)
    for name, expression in exports.items():
        path = f"config.exports.{name}"
        _reject_bare_parameter_references(expression, parameter_names, path=path)
        bindings = {}
        for variable in sorted(expression.names & variable_owners.keys()):
            owners = variable_owners[variable]
            if len(owners) != 1 or variable in upstream_names | window_names | {"machine", "barIndex", "parameters"} | WINDOW_FUNCTIONS:
                raise StateMachineError(
                    f"Ambiguous export variable '{variable}'; reference it through 'machine.<machineId>.variables'.",
                    code="state_machine_export_reference_invalid", path=path,
                )
            bindings[variable] = owners[0]
        if bindings:
            shorthand_names.update(bindings)
            # A language shorthand, resolved before validation/execution. Keep
            # the saved config and its hash intact; never rewrite a model graph.
            class QualifyVariables(ast.NodeTransformer):
                def visit_Name(self, node):
                    if node.id not in bindings:
                        return node
                    return ast.copy_location(ast.parse(
                        f"machine[{bindings[node.id]!r}].variables[{node.id!r}]", mode="eval").body, node)
            tree = ast.fix_missing_locations(QualifyVariables().visit(copy.deepcopy(expression.tree)))
            expression = compile_expression(ast.unparse(tree), path=path)
            exports[name] = expression
        if available_features is not None:
            _reject_unknown_expression_references(
                expression,
                upstream_names | window_names | {"machine", "barIndex", "parameters"},
                path=path,
            )
    clock_expressions = [*windows.outputs.values(), *exports.values()]
    for machine in machines:
        for transition in machine.transitions:
            clock_expressions.extend([transition.when, *transition.assignments.values()])
            for operation in transition.store_ops:
                clock_expressions.extend(value for value in operation.values() if isinstance(value, CompiledExpression))
    if market_clock is None and any(expr.names & MARKET_CLOCK_FEATURES for expr in clock_expressions):
        raise StateMachineError('Market clock references require explicit context.', code='market_clock_context_required', path='config')
    canonical = json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    lookbacks = [windows.required_lookback]
    unbounded = windows.requires_unbounded_history and not windows.prefix_outputs
    for expression in exports.values():
        unbounded |= expression_requires_unbounded_history(expression)
        lookbacks.append(expression_required_lookback(expression, windows, excluded_names=("machine", "barIndex")))
    for machine in machines:
        scope = (*machine.variables, "machine", "barIndex")
        for transition in machine.transitions:
            expressions = [transition.when, *transition.assignments.values()]
            unbounded |= any(expression_requires_unbounded_history(expr) for expr in expressions)
            lookbacks.extend(expression_required_lookback(expr, windows, excluded_names=scope) for expr in expressions)
            for operation in transition.store_ops:
                for key in ("value", "when"):
                    expression = operation.get(key)
                    if isinstance(expression, CompiledExpression):
                        unbounded |= expression_requires_unbounded_history(expression)
                        excluded = (*scope, "item") if key == "when" else scope
                        lookbacks.append(expression_required_lookback(expression, windows, excluded_names=excluded))
    lookback = max(lookbacks, default=0)
    return CompiledStateMachineProgram(
        config=dict(config), config_hash=hashlib.sha256((WINDOW_DSL_VERSION + (":" + MARKET_CLOCK_VERSION if market_clock is not None else "") + ":" + canonical).encode()).hexdigest(),
        partition_by=tuple(config.get("partitionBy") or ["symbol"]), windows=windows,
        machines=tuple(machines), exports=exports, required_lookback=lookback, requires_unbounded_history=unbounded,
        export_shorthand_names=frozenset(shorthand_names),
    )


def scan_state_machine(
    rows: Sequence[Mapping[str, Any]],
    program: CompiledStateMachineProgram | Mapping[str, Any],
    *,
    checkpoints: Mapping[str, Mapping[str, Any]] | None = None,
    execution_position_context: Any = None,
    execution_position_timezone: str | None = None,
    execution_position_runtime_mode: str | None = None,
    _prepared_scalar: Any = None,
) -> StateMachineScanResult:
    compiled = program if isinstance(program, CompiledStateMachineProgram) else compile_state_machine_config(program)
    if compiled.registered_program is not None:
        from .registered_state_programs import scan_registered_program
        return scan_registered_program(rows, compiled, checkpoints=checkpoints)
    if compiled.config.get('executionPositionContext') is not None:
        from ..execution_position_context import (ExecutionPositionContextSnapshot,
            require_execution_position_snapshot, execution_position_feature_row)
        if compiled.config.get('executionPositionContext') == 'native_entry_capacity.v1':
            from ..historical_runtime.entry_capacity import (EntryCapacitySnapshot,
                require_entry_capacity_snapshot, entry_capacity_feature_row)
            if not isinstance(execution_position_context, EntryCapacitySnapshot):
                raise ValueError('entry_capacity_native_provider_required')
            require_execution_position_snapshot = require_entry_capacity_snapshot
            execution_position_feature_row = entry_capacity_feature_row
        elif not isinstance(execution_position_context, ExecutionPositionContextSnapshot):
            raise ValueError('execution_position_provider_unavailable')
        if len(rows) != 1 or execution_position_timezone is None:
            raise ValueError('execution_position_current_row_required')
        row = dict(rows[0])
        if row.get('is_closed', row.get('isClosed', True)) is not True:
            raise ValueError('execution_position_closed_bar_required')
        snapshot = require_execution_position_snapshot(execution_position_context,
            workflow_hash=execution_position_context.workflow_hash, symbol=row.get('symbol'),
            timeframe=row.get('timeframe'), timestamp=row.get('timestamp'),
            runtime_mode=execution_position_runtime_mode)
        row.update(execution_position_feature_row(snapshot, timezone=execution_position_timezone))
        rows = [row]
    if compiled.config.get("marketClockContext") is not None:
        rows = project_market_clock_rows(rows, compiled.config["marketClockContext"])
    # Direct/incremental callers may compile before their feature schema exists.
    # Apply the same no-shadowing rule against the actual incoming row fields.
    collisions = sorted({name for row in rows for name in compiled.export_shorthand_names.intersection(row)})
    if collisions:
        raise StateMachineError(
            f"Ambiguous export variable '{collisions[0]}'; reference it through 'machine.<machineId>.variables'.",
            code="state_machine_export_reference_invalid", path="config.exports",
        )
    normalized = normalize_feature_frame(rows, partition_by=compiled.partition_by)
    partitions = partition_feature_frame(normalized, compiled.partition_by)
    all_rows: list[dict[str, Any]] = []
    output_checkpoints: dict[str, dict[str, Any]] = {}
    traces: list[dict[str, Any]] = []
    for partition, partition_rows in partitions.items():
        partition_key = "|".join(str(item) for item in partition)
        checkpoint = dict((checkpoints or {}).get(partition_key) or {})
        clock_scope = None
        if compiled.config.get('marketClockContext') is not None:
            clock_scope = market_clock_partition_scope(partition_rows, compiled.config['marketClockContext'])
            if checkpoint and checkpoint.get('marketClockScope') != clock_scope:
                raise StateMachineError('Market clock partition changed; replay is required.', code='state_machine_replay_required', path=f'checkpoints.{partition_key}.marketClockScope')
        if checkpoint and checkpoint.get("configHash") != compiled.config_hash:
            raise StateMachineError("Checkpoint config hash mismatch; replay is required.", code="state_machine_replay_required", path=f"checkpoints.{partition_key}")
        if checkpoint.get("lastInputTimestamp") and partition_rows and partition_rows[0].get("timestamp") <= checkpoint["lastInputTimestamp"]:
            raise StateMachineError("Duplicate or out-of-order incremental bar.", code="state_machine_replay_required", path=f"rows.{partition_key}.timestamp")
        if checkpoint and (checkpoint.get("schemaVersion") != "state_checkpoint.v2" or checkpoint.get("historyValueEncoding") != _HISTORY_VALUE_ENCODING):
            raise StateMachineError("Checkpoint value encoding mismatch; replay is required.", code="state_machine_replay_required", path=f"checkpoints.{partition_key}")
        try:
            retained = checkpoint.get("historyRows", [])
            prior_count = int(checkpoint.get("lastInputBarIndex", -1)) + 1
            expected_count = prior_count if compiled.requires_unbounded_history else min(prior_count, compiled.required_lookback)
            if not isinstance(retained, list) or len(retained) != expected_count:
                raise ValueError("Missing or incomplete checkpoint history")
            history_rows = [
                {key: _decode_history_value(value) for key, value in item.items()}
                for item in retained
            ]
            if history_rows:
                normalize_feature_frame(history_rows, partition_by=compiled.partition_by)
                if any(not set(compiled.windows.outputs).issubset(row) for row in history_rows):
                    raise ValueError("Missing cached window values")
                if any("|".join(str(row[key]) for key in compiled.partition_by) != partition_key for row in history_rows):
                    raise ValueError("Checkpoint history partition mismatch")
                if history_rows[-1]["timestamp"] != checkpoint.get("lastInputTimestamp"):
                    raise ValueError("Checkpoint history timestamp mismatch")
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            raise StateMachineError("Invalid checkpoint history values; replay is required.", code="state_machine_replay_required", path=f"checkpoints.{partition_key}.historyRows") from exc
        combined_rows = [*history_rows, *partition_rows]
        input_offset = len(history_rows)
        global_offset = int(checkpoint.get("lastInputBarIndex", -1)) + 1
        prefix_states = None
        use_prefix = bool(compiled.windows.prefix_outputs) and not compiled.requires_unbounded_history
        if use_prefix:
            try:
                prefix_states = _decode_history_value(checkpoint["windowPrefixStates"]) if checkpoint else {}
                if checkpoint:
                    if set(prefix_states) != set(compiled.windows.prefix_outputs):
                        raise ValueError("Missing prefix accumulators")
                    for name, call in compiled.windows.prefix_outputs.items():
                        state = prefix_states[name]
                        count, last, values = state["count"], state["lastMatch"], state["values"]
                        if (set(state) != {"count", "lastMatch", "values"}
                                or type(count) is not int or not 0 <= count <= global_offset
                                or (last is None) != (count == 0)
                                or (last is not None and (type(last) is not int or not count - 1 <= last < global_offset))
                                or not isinstance(values, list)):
                            raise ValueError("Invalid prefix accumulator")
                        occurrence = int(call.args[2].value) if len(call.args) > 2 else 0
                        expected = min(count, occurrence + 1) if call.func.id == "value_when" else 0
                        if len(values) != expected:
                            raise ValueError("Incomplete prefix match values")
                        for matched in values:
                            if (not isinstance(matched, dict) or not (
                                    set(matched) == {"value"}
                                    or (set(matched) == {"error", "args"}
                                        and matched["error"] in _PREFIX_VALUE_ERRORS
                                        and isinstance(matched["args"], tuple)))):
                                raise ValueError("Invalid prefix match value")
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                raise StateMachineError("Invalid window prefix checkpoint; replay is required.", code="state_machine_replay_required", path=f"checkpoints.{partition_key}.windowPrefixStates") from exc
        window_rows = evaluate_window_program(
            combined_rows, compiled.windows, parameters=compiled.config.get("parameters") or {},
            start_index=input_offset, prefix_states=prefix_states, prior_count=global_offset,
            enable_prefix_replay=use_prefix,
            **({"_prepared_evaluators": _prepared_scalar.window_evaluators}
               if _prepared_scalar is not None else {}),
        )
        try:
            restored_machines = _transform_machine_values(checkpoint["machines"], _decode_history_value) if checkpoint else None
            if checkpoint:
                if set(restored_machines) != {machine.machine_id for machine in compiled.machines}:
                    raise ValueError("Missing checkpoint machines")
                for machine in compiled.machines:
                    saved = restored_machines[machine.machine_id]
                    if not {"state", "stateAgeBars", "sequence", "lastTransitionId"}.issubset(saved):
                        raise ValueError("Incomplete checkpoint machine state")
                    if set(saved["variables"]) != set(machine.variables) or set(saved["stores"]) != set(machine.stores):
                        raise ValueError("Incomplete checkpoint variables or stores")
        except (TypeError, ValueError, KeyError, AttributeError) as exc:
            raise StateMachineError("Invalid checkpoint machine values; replay is required.", code="state_machine_replay_required", path=f"checkpoints.{partition_key}.machines") from exc
        machine_state = _initial_machine_state(compiled.machines, restored_machines)
        evaluators = _prepared_scalar.machine_evaluators if _prepared_scalar is not None else {}
        if _prepared_scalar is None and len(partition_rows) >= 32:
            expressions = [*compiled.exports.values()]
            for machine in compiled.machines:
                for transition in machine.transitions:
                    expressions.extend([transition.when, *transition.assignments.values()])
            evaluators = {id(expression): _prepare_scalar_expression(expression.tree.body)
                          for expression in expressions}

        def evaluate(expression, index, extra):
            evaluator = evaluators.get(id(expression))
            return (evaluator(window_rows, index, extra) if evaluator is not None
                    else evaluate_expression(expression, window_rows, index, extra=extra))

        for index in range(input_offset, len(window_rows)):
            row = window_rows[index]
            global_index = global_offset + index - input_offset
            machine_env_before = _machine_environment(machine_state)
            for machine in compiled.machines:
                current = machine_state[machine.machine_id]
                _expire_stores(current, machine, global_index)
                snapshot = dict(current["variables"])
                extra = {**snapshot, "barIndex": global_index, "parameters": dict(compiled.config.get("parameters") or {}), "machine": machine_env_before}
                selected = next((transition for transition in machine.transitions if ("*" in transition.from_states or current["state"] in transition.from_states) and bool(evaluate(transition.when, index, extra))), None)
                previous_state = current["state"]
                current["transitioned"] = selected is not None
                current["enteredState"] = None
                current["exitedState"] = None
                current["lastTransitionId"] = None
                if selected is not None:
                    assignments = {
                        name: _normalize_machine_variable(
                            machine.variables[name],
                            evaluate(expression, index, extra),
                        )
                        for name, expression in selected.assignments.items()
                    }
                    current["variables"].update(assignments)
                    _apply_store_ops(current, machine, selected.store_ops, window_rows, index, global_index, extra)
                    current["state"] = selected.to_state
                    current["stateAgeBars"] = 0
                    current["sequence"] += 1
                    current["lastTransitionId"] = selected.transition_id
                    current["enteredState"] = selected.to_state
                    current["exitedState"] = previous_state
                    traces.append({"partitionKey": partition_key, "barIndex": global_index, "timestamp": row.get("timestamp"), "machineId": machine.machine_id, "transitionId": selected.transition_id, "from": previous_state, "to": selected.to_state, "sequence": current["sequence"]})
                else:
                    current["stateAgeBars"] += 1
            env = {"machine": _machine_environment(machine_state), "barIndex": global_index, "parameters": dict(compiled.config.get("parameters") or {})}
            output = dict(row)
            for name, expression in compiled.exports.items():
                output[name] = evaluate(expression, index, env)
            all_rows.append(output)
        output_checkpoints[partition_key] = {
            "schemaVersion": "state_checkpoint.v2", "configHash": compiled.config_hash,
            "lastInputTimestamp": partition_rows[-1].get("timestamp") if partition_rows else checkpoint.get("lastInputTimestamp"),
            "lastInputBarIndex": int(checkpoint.get("lastInputBarIndex", -1)) + len(partition_rows),
            "machines": _transform_machine_values(machine_state, _encode_history_value),
            "windowDslVersion": WINDOW_DSL_VERSION,
            "windowRequiresFixedOrigin": compiled.windows.requires_full_history or compiled.requires_unbounded_history,
            "historyValueEncoding": _HISTORY_VALUE_ENCODING,
            "historyRows": [
                {key: _encode_history_value(value) for key, value in row.items()}
                for row in (window_rows if compiled.requires_unbounded_history else window_rows[-compiled.required_lookback:] if compiled.required_lookback else [])
            ],
        }
        if clock_scope is not None:
            output_checkpoints[partition_key]["marketClockScope"] = clock_scope
        if use_prefix:
            output_checkpoints[partition_key]["windowPrefixStates"] = _encode_history_value(prefix_states)
    return StateMachineScanResult(all_rows, output_checkpoints, traces, compiled.required_lookback)


def _transform_machine_values(machines: Mapping[str, Any], transform: Any) -> dict[str, Any]:
    return {
        name: {
            **state,
            "variables": {key: transform(value) for key, value in state["variables"].items()},
            "stores": {key: [transform(record) for record in records] for key, records in state["stores"].items()},
        }
        for name, state in machines.items()
    }


def _encode_history_value(value: Any) -> Any:
    """Lossless JSON representation; every container is tagged to avoid collisions.

    DSL tuples and typed mapping keys have distinct comparison/index semantics.
    Encoding only the checkpoint leaves batch/runtime values unchanged.
    """
    if isinstance(value, Decimal):
        return {"kind": "decimal", "items": [str(value)]}
    if isinstance(value, tuple):
        return {"kind": "tuple", "items": [_encode_history_value(item) for item in value]}
    if isinstance(value, list):
        return {"kind": "list", "items": [_encode_history_value(item) for item in value]}
    if isinstance(value, Mapping):
        return {"kind": "dict", "items": [
            [_encode_history_value(key), _encode_history_value(item)] for key, item in value.items()
        ]}
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise StateMachineError("Unsupported checkpoint history value type.", code="state_machine_checkpoint_value_invalid", path="historyRows")


def _decode_history_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if not isinstance(value, dict) or set(value) != {"kind", "items"} or not isinstance(value["items"], list):
        raise ValueError("Invalid typed history value")
    kind, items = value["kind"], value["items"]
    if kind == "decimal":
        if len(items) != 1 or not isinstance(items[0], str):
            raise ValueError("Invalid decimal history value")
        try:
            return Decimal(items[0])
        except InvalidOperation as exc:
            raise ValueError("Invalid decimal history value") from exc
    if kind == "tuple":
        return tuple(_decode_history_value(item) for item in items)
    if kind == "list":
        return [_decode_history_value(item) for item in items]
    if kind == "dict":
        result = {}
        for pair in items:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("Invalid typed mapping entry")
            key, item = map(_decode_history_value, pair)
            if key in result:
                raise ValueError("Duplicate typed mapping key")
            result[key] = item
        return result
    raise ValueError("Unknown history value kind")


def _initial_machine_state(machines: Sequence[CompiledMachine], existing: Any) -> dict[str, dict[str, Any]]:
    existing = existing if isinstance(existing, Mapping) else {}
    result: dict[str, dict[str, Any]] = {}
    for machine in machines:
        saved = existing.get(machine.machine_id) if isinstance(existing, Mapping) else None
        initial_variables = {
            name: _normalize_machine_variable(
                spec,
                spec.get("initial") if isinstance(spec, Mapping) else spec,
            )
            for name, spec in machine.variables.items()
        }
        restored_variables = {
            name: _normalize_machine_variable(machine.variables.get(name), value)
            for name, value in dict((saved or {}).get("variables") or {}).items()
        }
        result[machine.machine_id] = {
            "state": (saved or {}).get("state", machine.initial_state),
            "stateAgeBars": int((saved or {}).get("stateAgeBars", 0)),
            "sequence": int((saved or {}).get("sequence", 0)),
            "variables": {**initial_variables, **restored_variables},
            "stores": {name: [dict(item) for item in ((saved or {}).get("stores") or {}).get(name, [])] for name in machine.stores},
            "transitioned": False, "enteredState": None, "exitedState": None,
            "lastTransitionId": (saved or {}).get("lastTransitionId"),
        }
    return result


def _normalize_machine_variable(spec: Any, value: Any) -> Any:
    if value is None or not isinstance(spec, Mapping) or spec.get("type") != "number":
        return value
    return coerce_expression_number(value)


def _machine_environment(state: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    return {machine_id: {**dict(value), "variables": dict(value.get("variables") or {}), "stores": dict(value.get("stores") or {}), **dict(value.get("variables") or {})} for machine_id, value in state.items()}


def _compile_store_ops(
    raw_ops: Any,
    stores: Mapping[str, Any],
    path: str,
    machine_id: str,
    transition_id: str,
    parameter_names: frozenset[str],
    available_names: frozenset[str] | None = None,
) -> list[Mapping[str, Any]]:
    if not isinstance(raw_ops, Sequence) or isinstance(raw_ops, (str, bytes)):
        raise StateMachineError("storeOps must be an array.", code="state_machine_store_operation_invalid", path=f"{path}.storeOps", machine_id=machine_id, transition_id=transition_id)
    compiled: list[Mapping[str, Any]] = []
    for index, raw in enumerate(raw_ops):
        if not isinstance(raw, Mapping):
            raise StateMachineError("Store operation must be an object.", code="state_machine_store_operation_invalid", path=f"{path}.storeOps[{index}]", machine_id=machine_id, transition_id=transition_id)
        _reject_unknown_fields(
            raw,
            _STORE_OPERATION_FIELDS,
            path=f"{path}.storeOps[{index}]",
            machine_id=machine_id,
            transition_id=transition_id,
        )
        store_name = str(raw.get("store") or "")
        operation = str(raw.get("op") or "")
        if store_name not in stores or operation not in {"insert", "remove", "remove_where", "clear", "mark"}:
            raise StateMachineError("Unknown store or operation.", code="state_machine_store_operation_invalid", path=f"{path}.storeOps[{index}]", machine_id=machine_id, transition_id=transition_id)
        item = dict(raw)
        if "value" in item and isinstance(item["value"], str):
            item["value"] = compile_expression(item["value"], path=f"{path}.storeOps[{index}].value")
            _reject_bare_parameter_references(
                item["value"],
                parameter_names,
                path=f"{path}.storeOps[{index}].value",
                machine_id=machine_id,
                transition_id=transition_id,
            )
            if available_names is not None:
                _reject_unknown_expression_references(
                    item["value"],
                    available_names,
                    path=f"{path}.storeOps[{index}].value",
                    machine_id=machine_id,
                    transition_id=transition_id,
                )
        if "when" in item and isinstance(item["when"], str):
            item["when"] = compile_expression(item["when"], path=f"{path}.storeOps[{index}].when")
            _reject_bare_parameter_references(
                item["when"],
                parameter_names,
                path=f"{path}.storeOps[{index}].when",
                machine_id=machine_id,
                transition_id=transition_id,
            )
            if available_names is not None:
                _reject_unknown_expression_references(
                    item["when"],
                    available_names | {"item"},
                    path=f"{path}.storeOps[{index}].when",
                    machine_id=machine_id,
                    transition_id=transition_id,
                )
        compiled.append(item)
    return compiled


def _apply_store_ops(current: dict[str, Any], machine: CompiledMachine, operations: Sequence[Mapping[str, Any]], rows: Sequence[Mapping[str, Any]], index: int, global_index: int, extra: Mapping[str, Any]) -> None:
    _expire_stores(current, machine, global_index)
    for operation in operations:
        name, op = str(operation["store"]), str(operation["op"])
        items = current["stores"][name]
        value_expr = operation.get("value")
        value = evaluate_expression(value_expr, rows, index, extra=extra) if isinstance(value_expr, CompiledExpression) else value_expr
        when_expr = operation.get("when")
        if op == "clear":
            items.clear()
        elif op == "insert":
            record = dict(value) if isinstance(value, Mapping) else {"value": value}
            record.setdefault("createdBarIndex", global_index)
            dedupe_key = str(machine.stores[name].get("deduplicateBy") or "value")
            items[:] = [item for item in items if item.get(dedupe_key) != record.get(dedupe_key)]
            items.append(record)
            max_items = int(machine.stores[name]["maxItems"])
            if len(items) > max_items:
                if machine.stores[name].get("overflowPolicy", "drop_oldest") == "error":
                    raise StateMachineError("Bounded store overflow.", code="state_machine_store_overflow", path=f"stores.{name}", machine_id=machine.machine_id)
                del items[: len(items) - max_items]
        elif op == "remove":
            items[:] = [item for item in items if item.get("value") != value]
        elif op in {"remove_where", "mark"} and isinstance(when_expr, CompiledExpression):
            matched = [item for item in items if bool(evaluate_expression(when_expr, rows, index, extra={**dict(extra), "item": item}))]
            if op == "remove_where": items[:] = [item for item in items if item not in matched]
            else:
                mark = str(operation.get("mark") or "marked")
                for item in matched: item[mark] = True


def _expire_stores(current: dict[str, Any], machine: CompiledMachine, global_index: int) -> None:
    for name, spec in machine.stores.items():
        max_age = int(spec.get("maxAgeBars") or 0)
        if max_age > 0:
            current["stores"][name] = [item for item in current["stores"][name] if global_index - int(item.get("createdBarIndex", global_index)) <= max_age]


_CANONICAL_SCAN_STATE_MACHINE = scan_state_machine
