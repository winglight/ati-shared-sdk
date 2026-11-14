"""Prime market-only feature machines, without executing an economic workflow.

The caller supplies the existing causal feature prefix. Only closed observations
available before the first scored bar enter the canonical state-machine kernel.
Position/control-dependent machines retain their score-start, actual-position
semantics; a synthetic flat-position history must never seed those machines.
"""
from __future__ import annotations

from ..strategy_semantics.state_machine import compile_state_machine_config

import copy
from .feature_observation import observe_prefix
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from ati_shared_sdk.common.strategy_semantics.feature_frame import parse_utc_timestamp
from ati_shared_sdk.common.workflow_timeframes import require_fixed_bar_timeframe_seconds


STATE_MACHINE_WARMUP_POLICY = "market_feature_prefix.v1"
MARKET_FEATURE_PREFIX_NODE_TYPES = frozenset({
    "input.market_bars", "source.market_bars", "feature.indicator_pack",
    "feature.row_merge", "feature.computation_transform", "feature.rolling_statistics",
    "feature.volume_profile", "feature.asof_join", "feature.market_regime_classifier",
})


@dataclass
class StateMachineFeatureWarmup:
    checkpoints: dict[str, Any] = field(default_factory=dict)
    previous_rows: dict[str, Any] = field(default_factory=dict)
    unprimed_nodes: list[str] = field(default_factory=list)
    no_history_nodes: list[str] = field(default_factory=list)
    computation_replay_states: dict[str, Any] = field(default_factory=dict)

    prefix_nodes: dict[str, Any] = field(default_factory=dict)

    def diagnostics(self) -> dict[str, Any]:
        return {
            "policy": STATE_MACHINE_WARMUP_POLICY,
            "primedNodes": sorted(self.checkpoints),
            "unprimedDependencyNodes": self.unprimed_nodes,
            "noHistoryNodes": self.no_history_nodes,
            "prefixNodes": copy.deepcopy(list(self.prefix_nodes.values())),
            "prefixNodesTruncated": len(self.checkpoints) > len(self.prefix_nodes),
        }


def _closed_prefix(output: Mapping[str, Any], *, before: Any) -> dict[str, Any]:
    """Crop feature envelopes by their close/availability clock, never by row count."""
    boundary = parse_utc_timestamp(before, path="firstScoredBar")
    data = output.get("data") if isinstance(output.get("data"), Mapping) else output
    rows = data.get("featureRows", data.get("bars", []))
    if not isinstance(rows, list):
        raise ValueError("State-machine warmup requires materialized causal feature rows")
    selected = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("State-machine warmup received a malformed feature row")
        if row.get("is_closed") is False or row.get("isClosed") is False:
            continue
        timestamp = parse_utc_timestamp(row.get("timestamp") or row.get("time") or row.get("start") or row.get("end"), path="warmup.timestamp")
        if row.get("end") is not None:
            closed = parse_utc_timestamp(row["end"], path="warmup.end")
            # An explicit start disambiguates end-clock frames. Without one,
            # timestamp==the scoring label is not provably an earlier bar.
            opened = parse_utc_timestamp(row["start"], path="warmup.start") if row.get("start") is not None else timestamp
            if row.get("start") is not None and closed <= opened:
                raise ValueError("State-machine warmup received an invalid bar interval")
        else:
            opened = timestamp
            if opened >= boundary:
                continue
            seconds = require_fixed_bar_timeframe_seconds(row.get("timeframe") or row.get("interval") or data.get("timeframe"))
            closed = opened + timedelta(seconds=seconds)
        if opened >= boundary:
            continue
        available = closed
        for key in ("availableAt", "revisionAvailableAt"):
            if key in row:
                if row[key] is None:
                    if key == "availableAt":
                        available = None
                        break
                    continue
                available = max(available, parse_utc_timestamp(row[key], path=f"warmup.{key}"))
        if available is not None and available <= boundary:
            selected.append(dict(row))
    result = dict(output)
    cropped = dict(data)
    for key in ("featureRows", "bars"):
        if key in cropped:
            cropped[key] = selected
    if "featureRows" in cropped:
        cropped.update(latest=selected[-1] if selected else None, rows=len(selected))
    if data is output:
        result = cropped
    else:
        result["data"] = cropped
    artifacts = dict(result.get("artifacts") or {})
    for key in ("bars", "featureRows"):
        if key in artifacts:
            artifacts[key] = selected
    result["artifacts"] = artifacts
    return result


def _has_rows(output: Mapping[str, Any]) -> bool:
    data = output.get("data") if isinstance(output.get("data"), Mapping) else output
    return bool(data.get("featureRows", data.get("bars")))


_WARMUP_PAGE_ROWS = 1024


def _market_only_feedback_projection(workflow, projections=None):
    """Project unused feedback columns out of a warmup-only machine input.

    Scored replay always keeps the original graph. This narrowly proves direct
    names from an unrenamed market-primary merge; dynamic field access, stores,
    windows, position context and any consumed feedback remain unprimed.
    """
    import ast
    from ati_shared_sdk.common.execution_feedback import EXECUTION_FEEDBACK_FIELDS
    from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import compile_runtime_state_machine_program
    from ati_shared_sdk.common.workflow_runtime.row_merge import compile_row_merge_config
    nodes = {str(n.node_id): n for n in workflow.nodes if getattr(n, "enabled", True)}
    replacements = {}
    clocks = {"marketLocalDate", "marketLocalWeekday", "marketBarStartTime", "marketTimestampEpoch",
              "marketBarEndEpoch", "marketLocalTime", "marketBarEndTime"}
    for key, node in nodes.items():
        if node.type != "feature.state_machine" or node.config.get("executionPositionContext") is not None:
            continue
        incoming = [e for e in workflow.edges if str(e.to_node_id) == key]
        if len(incoming) != 1 or incoming[0].from_path != "$" or incoming[0].to_input_key != "features" or incoming[0].when is not None:
            continue
        merge = nodes.get(str(incoming[0].from_node_id))
        if merge is None or merge.type != "feature.row_merge":
            continue
        cfg = merge.config
        try:
            compile_row_merge_config(cfg)
        except (ValueError, TypeError, KeyError):
            continue
        if (cfg.get("collisionPolicy") != "error" or cfg.get("missingRowPolicy") != "error"
                or cfg.get("joinKeys") != ["symbol", "timestamp"]):
            continue
        inputs = cfg.get("inputs", [])
        edges = [e for e in workflow.edges if str(e.to_node_id) == str(merge.node_id)]
        if len(inputs) != 2 or len(edges) != 2:
            continue
        by_alias = {e.to_input_alias: e for e in edges}
        primary = cfg.get("primaryInputAlias")
        market_edge = by_alias.get(primary)
        if market_edge is None or any(e.when is not None or e.from_path != "$" for e in edges):
            continue
        market = nodes.get(str(market_edge.from_node_id))
        if market is None or market.type not in MARKET_FEATURE_PREFIX_NODE_TYPES:
            continue
        if str(market.node_id) not in _warmup_plan(workflow, {str(market.node_id)})[3]:
            continue  # A synthetic boundary must not conceal impure ancestry.
        fields, feedback = set(), set()
        valid = True
        for item in inputs:
            alias = item.get("inputAlias")
            edge = by_alias.get(alias)
            selections = item.get("select")
            if edge is None or not isinstance(selections, list) or not selections or any(set(s) != {"field"} or not isinstance(s["field"], str) for s in selections):
                valid = False; break
            selected = {s["field"] for s in selections}
            if alias == primary:
                fields.update(selected)
            elif nodes.get(str(edge.from_node_id)) is not None and nodes[str(edge.from_node_id)].type == "source.execution_feedback":
                feedback.update(selected)
            else:
                valid = False; break
        if not valid or not feedback or fields & feedback or not feedback <= EXECUTION_FEEDBACK_FIELDS:
            continue
        try:
            program = compile_runtime_state_machine_program(node.config)
            if program.registered_program is not None:
                # This optimization proves DSL expression reads only. Do not
                # interpret an empty expression set as proof for a pure reducer.
                continue
            expressions = list(program.exports.values())
            variables = set()
            for machine in program.machines:
                variables.update(machine.variables)
                for transition in machine.transitions:
                    if transition.store_ops:
                        raise ValueError("store dependency")
                    expressions.extend([transition.when, *transition.assignments.values()])
            allowed = fields | {"symbol", "timestamp", "machine", "parameters", "min", "max", "abs", "round"} | clocks | variables
            if node.config.get("windows") or not set(program.partition_by) <= fields | {"symbol", "timestamp"}:
                continue
            if any(not expr.names <= allowed or expr.names & feedback for expr in expressions):
                continue
            # Only preregistered parameter lookup / own machine state may use
            # namespace access. No row/features alias can conceal a fill read.
            for expr in expressions:
                for part in ast.walk(expr.tree):
                    if isinstance(part, (ast.Attribute, ast.Subscript)):
                        root = part.value
                        while isinstance(root, (ast.Attribute, ast.Subscript)):
                            root = root.value
                        if not isinstance(root, ast.Name) or root.id not in {"parameters", "machine"}:
                            raise ValueError("dynamic feature dependency")
            boundary_id = f"__market_warmup_{key}"
            if boundary_id in nodes:
                continue
            replacements[key] = (boundary_id, market, fields)
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    if not replacements:
        return workflow
    projected = workflow.model_copy(deep=True) if hasattr(workflow, "model_copy") else copy.deepcopy(workflow)
    for key, (boundary_id, market, fields) in replacements.items():
        clone = market.model_copy(deep=True)
        clone.node_id = boundary_id
        projected.nodes.append(clone)
        if projections is not None:
            projections[boundary_id] = (str(market.node_id), fields)
    for edge in projected.edges:
        if str(edge.to_node_id) in replacements:
            edge.from_node_id = replacements[str(edge.to_node_id)][0]
    return projected


def market_feedback_warmup_requirements(workflow):
    """Read-only capability/proof for native owners; never require fill machines."""
    projections = {}
    projected = _market_only_feedback_projection(workflow, projections)
    return {str(edge.to_node_id) for edge in projected.edges if str(edge.from_node_id) in projections}


def _project_market_boundary(output, fields):
    # Exact row_merge market projection, including only its canonical causal
    # metadata. Unselected source columns must not shadow machine variables.
    keep = fields | {"symbol", "timestamp", "timeframe", "interval", "start", "end",
                     "eventTime", "availableAt", "revisionAvailableAt", "is_closed",
                     "isClosed", "decisionTime"}
    data = output.get("data") if isinstance(output.get("data"), Mapping) else output
    rows = data.get("featureRows", data.get("bars", []))
    if not isinstance(rows, list):
        raise ValueError("Projected warmup requires materialized feature rows")
    selected = []
    for row in rows:
        if not isinstance(row, Mapping) or not fields <= row.keys():
            raise ValueError("Projected warmup market field is missing")
        selected.append({key: value for key, value in row.items() if key in keep})
    return _row_page(output, selected)


def _reads_execution_feedback(node):
    """Feedback can pass through a market machine to a downstream consumer."""
    if node.type != "feature.state_machine":
        return False
    from ati_shared_sdk.common.execution_feedback import EXECUTION_FEEDBACK_FIELDS
    from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import compile_runtime_state_machine_program
    try:
        program = compile_runtime_state_machine_program(node.config)
        if program.registered_program is not None:
            parameters = program.registered_program.parameters
            return bool({parameters["eventsField"], parameters["atrField"]} & EXECUTION_FEEDBACK_FIELDS)
        expressions = list(program.exports.values())
        for machine in program.machines:
            for transition in machine.transitions:
                expressions.extend([transition.when, *transition.assignments.values()])
        import ast
        for expr in expressions:
            if expr.names & EXECUTION_FEEDBACK_FIELDS:
                return True
            for part in ast.walk(expr.tree):
                if isinstance(part, (ast.Attribute, ast.Subscript)):
                    root = part.value
                    while isinstance(root, (ast.Attribute, ast.Subscript)):
                        root = root.value
                    if not isinstance(root, ast.Name) or root.id not in {"parameters", "machine"}:
                        return True  # Dynamic row namespaces cannot prove market-only reads.
        return False
    except (ValueError, TypeError, KeyError, AttributeError):
        return True


def _warmup_plan(workflow, boundary_node_ids):
    """Find the market-only boundary and state-machine closure without execution."""
    nodes = {str(n.node_id): n for n in workflow.nodes if getattr(n, "enabled", True)}
    machines = {key for key, node in nodes.items() if node.type == "feature.state_machine"}
    from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import compile_runtime_computation_plan
    from ati_shared_sdk.common.workflow_runtime.computation_replay import supports_computation_replay
    transforms = set()
    for key, node in nodes.items():
        if node.type != "feature.computation_transform":
            continue
        try:
            if supports_computation_replay(compile_runtime_computation_plan(node.config)):
                transforms.add(key)
        except (ValueError, TypeError, KeyError):
            continue  # Unsupported dependencies remain explicitly unprimed.
    candidates = machines | transforms
    incoming = {key: [e for e in workflow.edges if str(e.to_node_id) == key] for key in candidates}
    # An injected output cannot hide a position/control-dependent ancestor.
    prefix_ids: set[str] = set()
    while True:
        added = {
            key for key, node in nodes.items()
            if key not in prefix_ids and node.type in MARKET_FEATURE_PREFIX_NODE_TYPES
            and all(str(e.from_node_id) in prefix_ids and getattr(e, "when", None) is None
                    for e in workflow.edges if str(e.to_node_id) == key)
        }
        if not added:
            break
        prefix_ids.update(added)
    boundary = set(boundary_node_ids) & prefix_ids
    eligible: set[str] = set()
    while True:
        added = {
            key for key in candidates - eligible - boundary
            # This implicit dependency has no graph edge. Native owner context
            # exists only during scored per-bar replay, never market-only warmup.
            if nodes[key].config.get("executionPositionContext") is None
            and not _reads_execution_feedback(nodes[key])
            and incoming[key] and all(
                str(e.from_node_id) in boundary | eligible and getattr(e, "when", None) is None
                for e in incoming[key]
            )
        }
        if not added:
            break
        eligible.update(added)
    # A market-only machine behind an unsupported transform must not silently
    # start cold while its upstream machine is reported as primed. Position or
    # control dependencies remain deliberately outside this structural proof.
    structural = set(eligible)
    structural_candidates = machines | {key for key, node in nodes.items()
                                        if node.type == "feature.computation_transform"}
    while True:
        added = {key for key in structural_candidates - structural - boundary
                 if nodes[key].config.get("executionPositionContext") is None
                 and not _reads_execution_feedback(nodes[key])
                 and any(str(e.to_node_id) == key for e in workflow.edges)
                 and all(str(e.from_node_id) in boundary | structural and getattr(e, "when", None) is None
                         for e in workflow.edges if str(e.to_node_id) == key)}
        if not added:
            break
        structural.update(added)
    if structural - eligible:
        raise ValueError("State-machine warmup requires native computation replay for mixed dependencies")
    # Keep every proven market-only transform, including tails feeding a
    # decision or a position-owned machine. Those consumers are not warmed,
    # but their market inputs still require the same canonical kernel prefix.
    required_boundaries = {
        str(e.from_node_id) for key in eligible for e in incoming[key]
        if str(e.from_node_id) in boundary
    }
    return nodes, machines, incoming, boundary, eligible, required_boundaries


def _can_page_boundary(nodes, incoming, eligible, output):
    """Conservative single-clock/partition proof; other graphs keep batch semantics."""
    data = output.get("data") if isinstance(output.get("data"), Mapping) else output
    rows = data.get("featureRows", data.get("bars"))
    if not isinstance(rows, list):
        return False
    if any(len(incoming[key]) != 1 or incoming[key][0].to_input_key != "features"
           or nodes[key].config.get("useCache") or nodes[key].config.get("cachePolicy", {}).get("enabled")
           for key in eligible):
        return False
    from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import compile_runtime_state_machine_program
    for key in eligible:
        if nodes[key].type != "feature.state_machine":
            continue
        try:
            program = compile_runtime_state_machine_program(nodes[key].config)
        except (ValueError, TypeError, KeyError):
            return False  # Preserve the ordinary kernel's error reporting.
        if program.requires_unbounded_history or program.windows.requires_full_history:
            return False
    partitions, last = {}, None
    has_transforms = any(nodes[key].type == "feature.computation_transform" for key in eligible)
    transform_partition = None
    for row in rows:
        if not isinstance(row, Mapping):
            return False
        stamp = parse_utc_timestamp(row.get("timestamp") or row.get("time") or row.get("start") or row.get("end"), path="warmup.timestamp")
        if last is not None and stamp <= last:
            return False  # The original kernel owns sorting/duplicate rejection.
        last = stamp
        if has_transforms:
            current_partition = (row.get("symbol"), row.get("timeframe"))
            if not current_partition[0] or (transform_partition is not None and current_partition != transform_partition):
                return False
            transform_partition = current_partition
        for key in eligible:
            if nodes[key].type != "feature.state_machine":
                continue
            fields = compile_state_machine_config(nodes[key].config).partition_by
            if any(field not in row for field in fields):
                return False
            partition = tuple(row[field] for field in fields)
            if key in partitions and partitions[key] != partition:
                return False
            partitions[key] = partition
    return True


def supports_paged_state_machine_warmup(workflow: Any, *, boundary_node_id: str, rows: Any) -> bool:
    """Prove a finite, single-boundary warmup can be continued over ordered pages.

    This read-only admission check can inspect source rows before their wide
    feature frame exists. It proves graph and row-clock/partition properties,
    not that the upstream feature computation itself supports exact paging.
    Callers must prove that separately and remove carried computation rows.
    """
    try:
        projections = {}
        workflow = _market_only_feedback_projection(workflow, projections)
        boundaries = {boundary_node_id} | {key for key, (source, _) in projections.items() if source == boundary_node_id}
        nodes, _, incoming, _, eligible, required = _warmup_plan(workflow, boundaries)
        return bool(eligible) and len(required) == 1 and required <= boundaries and _can_page_boundary(
            nodes, incoming, eligible, {"featureRows": rows})
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def _row_page(output, rows):
    result = dict(output)
    original = output.get("data") if isinstance(output.get("data"), Mapping) else output
    data = dict(original)
    for row_field in ("featureRows", "bars"):
        if row_field in data:
            data[row_field] = rows
    if "featureRows" in data:
        data.update(latest=rows[-1] if rows else None, rows=len(rows))
    if original is output:
        result = data
    else:
        result["data"] = data
    artifacts = dict(output.get("artifacts") or {})
    for row_field in ("featureRows", "bars"):
        if row_field in artifacts:
            artifacts[row_field] = rows
    result["artifacts"] = artifacts
    return result


async def _prime_pages(engine, workflow, nodes, incoming, eligible, boundary_key, output, before, variables,
                       initial_state=None):
    machines = {key for key in eligible if nodes[key].type == "feature.state_machine"}
    transforms = eligible - machines
    if initial_state is not None:
        checkpoint_nodes = set(initial_state.checkpoints)
        computation_nodes = set(initial_state.computation_replay_states)
        initialized = bool(checkpoint_nodes or computation_nodes)
        if ((initialized and (checkpoint_nodes != machines or computation_nodes != transforms))
                or set(initial_state.previous_rows) != checkpoint_nodes):
            raise ValueError("State-machine warmup initial state must contain the complete eligible closure")
    result = copy.deepcopy(initial_state) if initial_state is not None else StateMachineFeatureWarmup()
    closure = eligible | {boundary_key}
    feature_workflow = workflow.model_copy(deep=True) if hasattr(workflow, "model_copy") else copy.deepcopy(workflow)
    feature_workflow.nodes = [n for n in feature_workflow.nodes if str(n.node_id) in closure]
    feature_workflow.edges = [e for e in feature_workflow.edges if str(e.to_node_id) in eligible and str(e.from_node_id) in closure]
    feature_workflow.output_node_id = sorted(eligible)[-1]
    runtime_variables = dict(variables or {})
    for key in ("__statefulIncrementalReplay__", "stateMachineCheckpoints", "stateMachinePreviousRows"):
        runtime_variables.pop(key, None)
    data = output.get("data") if isinstance(output.get("data"), Mapping) else output
    rows = data.get("featureRows", data.get("bars", []))
    if initial_state is not None and rows:
        for key in transforms:
            prior = initial_state.computation_replay_states.get(key, {}).get("previous_source_rows", [])
            if prior and any(prior[-1].get(field) != rows[0].get(field) for field in ("symbol", "timeframe")):
                raise ValueError("State-machine warmup initial state requires a single matching partition")
    if initial_state is not None and initial_state.checkpoints:
        for key in machines:
            saved = initial_state.checkpoints[key]
            if not isinstance(saved, Mapping) or len(saved) != 1:
                raise ValueError("State-machine warmup initial state requires a single matching partition")
            if rows:
                fields = compile_state_machine_config(nodes[key].config).partition_by
                partition = "|".join(str(rows[0][field]) for field in fields)
                if set(saved) != {partition}:
                    raise ValueError("State-machine warmup initial state requires a single matching partition")
    for offset in range(0, len(rows), _WARMUP_PAGE_ROWS):
        page = _closed_prefix(_row_page(output, rows[offset:offset + _WARMUP_PAGE_ROWS]), before=before)
        if not _has_rows(page):
            continue
        run = await engine.run(feature_workflow, inputs={}, variables={**runtime_variables,
            "__statefulIncrementalReplay__": True, "stateMachineCheckpoints": result.checkpoints,
            "stateMachinePreviousRows": result.previous_rows},
            precomputed_node_outputs={boundary_key: page}, validate_workflow=False,
            emit_events=False, trusted_internal_replay=True,
            computation_replay_states=result.computation_replay_states if transforms else None)
        if run.status != "completed":
            raise ValueError(f"State-machine feature warmup failed: {run.error or run.status}")
        advanced = set()
        for node_run in run.node_runs:
            key = str(node_run.node_id)
            if key in machines and str(node_run.status) == "completed":
                output_page = node_run.output
                observe_prefix(result.prefix_nodes, key, output_page)
                result.checkpoints[key] = copy.deepcopy(output_page["artifacts"]["stateMachineCheckpoints"])
                result.previous_rows[key] = dict(output_page["data"]["latest"])
                advanced.add(key)
        if advanced != machines or set(result.computation_replay_states) != transforms:
            raise ValueError("State-machine feature warmup omitted a required checkpoint")
        # The next page needs only native checkpoints and the final emitted row.
        # Release every full intermediate node output before opening that page.
        del run, node_run, page
        if advanced:
            del output_page
    result.no_history_nodes = sorted(machines - set(result.checkpoints))
    return result


async def prime_state_machine_features(
    engine: Any,
    workflow: Any,
    *,
    precomputed_node_outputs: Mapping[str, Any],
    before: Any,
    variables: Mapping[str, Any] | None = None,
    initial_state: StateMachineFeatureWarmup | None = None,
) -> StateMachineFeatureWarmup:
    """Return canonical checkpoints for the safe market-feature-only closure.

    No source, router, decision, risk, exit or execution node is executed. The
    existing precompute boundary is injected. Market-only state machines and
    their proven native-checkpoint computation transforms run. Unsupported
    dependencies are reported, rather than evaluated
    against an invented historical position. An explicit initial_state may
    continue a proven finite single-boundary warmup over separately computed
    prefix pages. It is never mutated, and unsupported continuation fails closed
    rather than restarting from canonical initial state.
    """
    result = StateMachineFeatureWarmup()
    if initial_state is not None and not isinstance(initial_state, StateMachineFeatureWarmup):
        raise ValueError("State-machine warmup initial_state must be StateMachineFeatureWarmup")
    projections = {}
    workflow = _market_only_feedback_projection(workflow, projections)
    precomputed_node_outputs = dict(precomputed_node_outputs)
    for key, (source, fields) in projections.items():
        output = precomputed_node_outputs.get(source)
        if isinstance(output, Mapping):
            precomputed_node_outputs[key] = _project_market_boundary(output, fields)
    nodes, machines, incoming, boundary, eligible, required_boundaries = _warmup_plan(
        workflow, {key for key, value in precomputed_node_outputs.items() if isinstance(value, Mapping)})
    if not machines:
        if initial_state is not None:
            raise ValueError("State-machine warmup initial state requires a pageable single-boundary closure")
        return result
    result.unprimed_nodes = sorted(machines - eligible)
    if len(required_boundaries) == 1:
        key = next(iter(required_boundaries))
        try:
            pageable = _can_page_boundary(nodes, incoming, eligible, precomputed_node_outputs[key])
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            if initial_state is None:
                raise
            raise ValueError("State-machine warmup initial state requires a pageable single-boundary closure") from exc
        if pageable:
            primed = await _prime_pages(engine, workflow, nodes, incoming, eligible, key,
                precomputed_node_outputs[key], before, variables, initial_state)
            primed.unprimed_nodes = result.unprimed_nodes
            return primed
    if eligible - machines:
        # Do not batch-prime transforms without a proven continuation state:
        # that would cold-start recursive kernels on the first scored suffix.
        raise ValueError("Mixed computation warmup requires a pageable single-boundary closure")
    if initial_state is not None:
        raise ValueError("State-machine warmup initial state requires a pageable single-boundary closure")
    cropped = {
        key: _closed_prefix(precomputed_node_outputs[key], before=before)
        for key in required_boundaries
    }
    unavailable = {key for key, value in cropped.items() if not _has_rows(value)}
    active = set(eligible)
    while True:
        removed = {key for key in active if any(str(e.from_node_id) in unavailable for e in incoming[key])}
        if not removed:
            break
        active.difference_update(removed)
        unavailable.update(removed)
    result.no_history_nodes = sorted(eligible - active)
    if not active:
        return result
    required_boundaries = {
        str(e.from_node_id) for key in active for e in incoming[key]
        if str(e.from_node_id) in boundary
    }
    closure = active | required_boundaries
    feature_workflow = workflow.model_copy(deep=True) if hasattr(workflow, "model_copy") else copy.deepcopy(workflow)
    feature_workflow.nodes = [n for n in feature_workflow.nodes if str(n.node_id) in closure]
    feature_workflow.edges = [e for e in feature_workflow.edges if str(e.to_node_id) in active and str(e.from_node_id) in closure]
    feature_workflow.output_node_id = sorted(active)[-1]
    runtime_variables = dict(variables or {})
    for key in ("__statefulIncrementalReplay__", "stateMachineCheckpoints", "stateMachinePreviousRows"):
        runtime_variables.pop(key, None)
    run = await engine.run(
        feature_workflow, inputs={}, variables=runtime_variables,
        precomputed_node_outputs={key: cropped[key] for key in required_boundaries},
        validate_workflow=False, emit_events=False, trusted_internal_replay=True,
    )
    if run.status != "completed":
        raise ValueError(f"State-machine feature warmup failed: {run.error or run.status}")
    for node_run in run.node_runs:
        if str(node_run.node_id) not in active or str(node_run.status) != "completed":
            continue
        output = node_run.output
        observe_prefix(result.prefix_nodes, str(node_run.node_id), output)
        result.checkpoints[str(node_run.node_id)] = copy.deepcopy(output["artifacts"]["stateMachineCheckpoints"])
        result.previous_rows[str(node_run.node_id)] = dict(output["data"]["latest"])
    if set(result.checkpoints) != active:
        raise ValueError("State-machine feature warmup omitted a required checkpoint")
    return result


