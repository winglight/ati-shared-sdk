"""Prime market-only feature machines, without executing an economic workflow.

The caller supplies the existing causal feature prefix. Only closed observations
available before the first scored bar enter the canonical state-machine kernel.
Position/control-dependent machines retain their score-start, actual-position
semantics; a synthetic flat-position history must never seed those machines.
"""
from __future__ import annotations

import copy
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

    def diagnostics(self) -> dict[str, Any]:
        return {
            "policy": STATE_MACHINE_WARMUP_POLICY,
            "primedNodes": sorted(self.checkpoints),
            "unprimedDependencyNodes": self.unprimed_nodes,
            "noHistoryNodes": self.no_history_nodes,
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
    from ati_shared_sdk.common.strategy_semantics.state_machine import compile_state_machine_config
    for key in eligible:
        try:
            program = compile_state_machine_config(nodes[key].config)
        except (ValueError, TypeError, KeyError):
            return False  # Preserve the ordinary kernel's error reporting.
        if program.requires_unbounded_history or program.windows.requires_full_history:
            return False
    partitions, last = {}, None
    for row in rows:
        if not isinstance(row, Mapping):
            return False
        stamp = parse_utc_timestamp(row.get("timestamp") or row.get("time") or row.get("start") or row.get("end"), path="warmup.timestamp")
        if last is not None and stamp <= last:
            return False  # The original kernel owns sorting/duplicate rejection.
        last = stamp
        for key in eligible:
            fields = nodes[key].config.get("partitionBy") or ["symbol"]
            if any(field not in row for field in fields):
                return False
            partition = tuple(row[field] for field in fields)
            if key in partitions and partitions[key] != partition:
                return False
            partitions[key] = partition
    return True


def _row_page(output, rows):
    result = dict(output)
    original = output.get("data") if isinstance(output.get("data"), Mapping) else output
    data = dict(original)
    for field in ("featureRows", "bars"):
        if field in data:
            data[field] = rows
    if "featureRows" in data:
        data.update(latest=rows[-1] if rows else None, rows=len(rows))
    if original is output:
        result = data
    else:
        result["data"] = data
    artifacts = dict(output.get("artifacts") or {})
    for field in ("featureRows", "bars"):
        if field in artifacts:
            artifacts[field] = rows
    result["artifacts"] = artifacts
    return result


async def _prime_pages(engine, workflow, nodes, incoming, eligible, boundary_key, output, before, variables):
    result = StateMachineFeatureWarmup()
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
    for offset in range(0, len(rows), _WARMUP_PAGE_ROWS):
        page = _closed_prefix(_row_page(output, rows[offset:offset + _WARMUP_PAGE_ROWS]), before=before)
        if not _has_rows(page):
            continue
        run = await engine.run(feature_workflow, inputs={}, variables={**runtime_variables,
            "__statefulIncrementalReplay__": True, "stateMachineCheckpoints": result.checkpoints,
            "stateMachinePreviousRows": result.previous_rows},
            precomputed_node_outputs={boundary_key: page}, validate_workflow=False,
            emit_events=False, trusted_internal_replay=True)
        if run.status != "completed":
            raise ValueError(f"State-machine feature warmup failed: {run.error or run.status}")
        advanced = set()
        for node_run in run.node_runs:
            key = str(node_run.node_id)
            if key in eligible and str(node_run.status) == "completed":
                output_page = node_run.output
                result.checkpoints[key] = copy.deepcopy(output_page["artifacts"]["stateMachineCheckpoints"])
                result.previous_rows[key] = dict(output_page["data"]["latest"])
                advanced.add(key)
        if advanced != eligible:
            raise ValueError("State-machine feature warmup omitted a required checkpoint")
        # The next page needs only native checkpoints and the final emitted row.
        # Release every full intermediate node output before opening that page.
        del run, node_run, output_page, page
    if not result.checkpoints:
        result.no_history_nodes = sorted(eligible)
    return result


async def prime_state_machine_features(
    engine: Any,
    workflow: Any,
    *,
    precomputed_node_outputs: Mapping[str, Any],
    before: Any,
    variables: Mapping[str, Any] | None = None,
) -> StateMachineFeatureWarmup:
    """Return canonical checkpoints for the safe market-feature-only closure.

    No source, router, decision, risk, exit or execution node is executed. The
    existing precompute boundary is injected, and only feature.state_machine
    nodes run. Unsupported dependencies are reported, rather than evaluated
    against an invented historical position. This is called once per replay;
    subsequent chunks restore these exact checkpoints and previous rows.
    """
    result = StateMachineFeatureWarmup()
    nodes = {str(n.node_id): n for n in workflow.nodes if getattr(n, "enabled", True)}
    machines = {key for key, n in nodes.items() if n.type == "feature.state_machine"}
    if not machines:
        return result
    incoming = {key: [e for e in workflow.edges if str(e.to_node_id) == key] for key in machines}
    # Independently prove the injected boundary is market-only. A caller must
    # not make a position-dependent feature eligible merely by precomputing it.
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
    boundary = {
        key for key, value in precomputed_node_outputs.items()
        if key in prefix_ids and isinstance(value, Mapping)
    }
    eligible: set[str] = set()
    while True:
        added = {
            key for key in machines - eligible
            if incoming[key] and all(
                str(e.from_node_id) in boundary | eligible and getattr(e, "when", None) is None
                for e in incoming[key]
            )
        }
        if not added:
            break
        eligible.update(added)
    result.unprimed_nodes = sorted(machines - eligible)
    required_boundaries = {
        str(e.from_node_id) for key in eligible for e in incoming[key]
        if str(e.from_node_id) in boundary
    }
    if len(required_boundaries) == 1:
        key = next(iter(required_boundaries))
        if _can_page_boundary(nodes, incoming, eligible, precomputed_node_outputs[key]):
            primed = await _prime_pages(engine, workflow, nodes, incoming, eligible, key,
                precomputed_node_outputs[key], before, variables)
            primed.unprimed_nodes = result.unprimed_nodes
            return primed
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
        result.checkpoints[str(node_run.node_id)] = copy.deepcopy(output["artifacts"]["stateMachineCheckpoints"])
        result.previous_rows[str(node_run.node_id)] = dict(output["data"]["latest"])
    if set(result.checkpoints) != active:
        raise ValueError("State-machine feature warmup omitted a required checkpoint")
    return result
