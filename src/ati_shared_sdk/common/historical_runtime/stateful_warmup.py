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
