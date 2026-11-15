"""Carry native feature checkpoints through one frozen historical replay.

Raw subscription windows retain their indicator warmup. Only already consumed
state-machine input rows are skipped. Computation and state semantics stay in
the shared SDK; this module owns replay ordering and node checkpoint handoff.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import time
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any

from ati_shared_sdk.common.strategy_semantics.feature_frame import (
    normalize_feature_frame, parse_utc_timestamp, partition_feature_frame,
)
from .runtime_container_copy import _copy_runtime_containers


_PREFIX_TYPES = frozenset({
    "source.market_bars", "input.market_bars", "feature.indicator_pack",
    "feature.computation_transform", "feature.row_merge", "feature.asof_join",
    "feature.rolling_statistics", "feature.volume_profile", "feature.multi_asset_align",
    "feature.synthetic_spread", "feature.state_machine",
})



def supports_bounded_checkpoint_sources(workflow: Any) -> bool:
    """Prove every stateless prefix is pointwise before trimming frozen history.

    Stateful features keep their native SDK checkpoints. Unknown nodes,
    indicator implementations and formula syntax retain full frozen history.
    In particular, finite warmup is not proof of exact EMA/IIR equivalence.
    """
    nodes = [node for node in workflow.nodes if node.enabled]
    if not any(node.type == "feature.state_machine" for node in nodes):
        return False
    sources = [node for node in nodes if node.type in {"source.market_bars", "input.market_bars"}]
    if (len(sources) != 1 or any(edge.when is not None for edge in workflow.edges)
            or sources[0].config.get("symbol") != workflow.execution_profile.symbol
            or sources[0].config.get("timeframe") != workflow.execution_profile.timeframe):
        return False
    allowed = {"source.market_bars", "input.market_bars", "feature.state_machine",
               "feature.indicator_pack", "decision.signal_rule_engine",
               "execution.trade_signal_batch"}
    syntax = (ast.Expression, ast.Constant, ast.Attribute, ast.Name, ast.Load,
              ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare,
              ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
              ast.USub, ast.UAdd, ast.Not, ast.And, ast.Or,
              ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)
    for node in nodes:
        if node.type not in allowed:
            return False
        if node.type != "feature.indicator_pack":
            continue
        config = node.config
        computations = config.get("computations")
        if (config.get("version") != "indicator_pack.v3"
                or not isinstance(computations, list) or not computations
                or config.get("features") or config.get("derivedFeatures")):
            return False
        for item in computations:
            if (item.get("kind") != "formula"
                    or item.get("implementation") != {"name": "feature_formula", "version": "2.0.0"}
                    or item.get("inputs")
                    or item.get("condition") != {"type": "always"}
                    or item.get("parameters", {}).get("language") != "feature_formula.v2"):
                return False
            try:
                expression = ast.parse(item["parameters"]["expression"], mode="eval")
            except (KeyError, SyntaxError, TypeError):
                return False
            for part in ast.walk(expression):
                if not isinstance(part, syntax):
                    return False
                if isinstance(part, ast.Name) and part.id != "bar":
                    return False
                if isinstance(part, ast.Attribute) and (
                        not isinstance(part.value, ast.Name) or part.value.id != "bar"
                        or part.attr not in {"open", "high", "low", "close", "volume", "time", "timestamp"}):
                    return False
    return True


class FeatureCheckpointReplay:
    """Ephemeral checkpoints owned by one frozen workflow/source replay."""

    def __init__(self, workflow: Any, source_identity: Any = None) -> None:
        self.workflow = workflow.model_dump(mode="json", by_alias=True)
        self.source_identity = copy.deepcopy(source_identity)
        self.checkpoints: dict[str, dict[str, Any]] = {}
        self.previous_rows: dict[str, dict[tuple[Any, ...], list[dict[str, Any]]]] = {}
        self.last_outputs: dict[str, dict[str, Any]] = {}
        self.owner: tuple[Any, ...] | None = None
        self.last_primary_time = None

    def export_state(self, computation_states: dict[str, Any]) -> dict[str, Any]:
        """Versioned, lossless JSON; no executable serialization or raw prefix."""
        return encode_replay_state({
            "workflow": self.workflow, "source_identity": self.source_identity,
            "checkpoints": self.checkpoints, "previous_rows": self.previous_rows,
            "last_outputs": self.last_outputs, "owner": self.owner,
            "last_primary_time": self.last_primary_time, "computations": computation_states,
        })

    def consumed_source_clocks(self) -> dict[str, Any]:
        """Actual committed source cursors, not estimates of required history."""
        return {node_id: parse_utc_timestamp(value['sourceRow']['timestamp'], path='source.timestamp')
                for node_id,value in self.last_outputs.items()
                if isinstance(value, Mapping) and isinstance(value.get('sourceRow'), Mapping)}

    def restore_state(self, document: Mapping[str, Any]) -> dict[str, Any]:
        state = decode_replay_state(document)
        if state["workflow"] != self.workflow or state["source_identity"] != self.source_identity:
            raise ValueError("feature_checkpoint_identity_changed")
        for name in ("checkpoints", "previous_rows", "last_outputs", "computations"):
            if not isinstance(state[name], dict):
                raise ValueError("feature_checkpoint_state_invalid")
        self.checkpoints = state["checkpoints"]
        self.previous_rows = state["previous_rows"]
        self.last_outputs = state["last_outputs"]
        self.owner = state["owner"]
        self.last_primary_time = state["last_primary_time"]
        return state["computations"]

    async def run(self, engine: Any, workflow: Any, *, inputs: dict[str, Any],
                  variables: dict[str, Any], primary_bars: Any = None,
                  source_identity: Any = None, **run_options: Any) -> Any:
        # A failed downstream node must not advance a successful upstream
        # kernel or machine. Stage only bounded continuation state, not bars.
        staged = copy.copy(self)
        for name in ("checkpoints", "previous_rows", "last_outputs"):
            setattr(staged, name, _copy_runtime_containers(getattr(self, name)))
        computations = run_options.get("computation_replay_states")
        if computations is not None:
            run_options["computation_replay_states"] = _copy_runtime_containers(computations)
        result = await staged._run_uncommitted(engine, workflow, inputs=inputs,
            variables=variables, primary_bars=primary_bars,
            source_identity=source_identity, **run_options)
        if result.status == "completed":
            for name in ("checkpoints", "previous_rows", "last_outputs", "owner", "last_primary_time"):
                setattr(self, name, getattr(staged, name))
            if computations is not None:
                computations.clear()
                computations.update(run_options["computation_replay_states"])
        return result

    async def run_signal_pages(self, engine: Any, workflow: Any, *, inputs: dict[str, Any],
                               variables: dict[str, Any], primary_bars: Any,
                               source_identity: Any = None, page_size: int = 4096,
                               **run_options: Any) -> Any:
        """Prime long ordinary warmup without materializing its feature graph.

        Only compact historical signal preparation uses this adapter. The native
        source and every feature still consume every admitted source row, while
        only requested execution signals survive a page. All pages commit as
        one transaction; no execution/account checkpoint is implied.
        """
        from .ordered_mtf_replay import supports_ordered_mtf_feature_replay, run_ordered_signal_pages
        if supports_ordered_mtf_feature_replay(workflow) and (run_options.get("compact_internal_replay") or run_options.get("feature_trace_page_sink") is not None):
            return await run_ordered_signal_pages(self,engine,workflow,inputs=inputs,
                variables=variables,primary_bars=primary_bars,source_identity=source_identity,
                page_size=page_size,run_options=run_options)
        if (not supports_bounded_feature_graph_replay(workflow)
                or not run_options.get("compact_internal_replay")):
            return await self.run(engine, workflow, inputs=inputs, variables=variables,
                primary_bars=primary_bars, source_identity=source_identity, **run_options)
        if type(page_size) is not int or page_size < 1 or page_size > 8192:
            raise ValueError("feature_signal_page_size_invalid")
        source = next(n for n in workflow.nodes if n.type in {"source.market_bars", "input.market_bars"})
        payload = inputs.get(source.node_id) or inputs.get("bars")
        source_rows = payload.get("bars") if isinstance(payload, Mapping) else payload
        if not isinstance(source_rows, list) or not source_rows:
            raise ValueError("feature_signal_page_source_missing")
        clocks = [parse_utc_timestamp(row["timestamp"], path="source") for row in source_rows]
        if clocks != sorted(set(clocks)):
            raise ValueError("feature_signal_page_source_order_invalid")
        requested = {parse_utc_timestamp(row["timestamp"], path="primary") for row in primary_bars}
        if not requested or not requested.issubset(set(clocks)):
            raise ValueError("feature_signal_page_primary_source_mismatch")
        if self.last_primary_time is not None and min(requested) <= self.last_primary_time:
            raise ValueError("simulation_feature_checkpoint_page_order_invalid")
        staged = copy.copy(self)
        for name in ("checkpoints", "previous_rows", "last_outputs"):
            setattr(staged, name, _copy_runtime_containers(getattr(self, name)))
        computations = run_options.get("computation_replay_states")
        if computations is None:
            raise ValueError("bounded_feature_graph_requires_computation_checkpoints")
        run_options = {**run_options, "computation_replay_states": _copy_runtime_containers(computations)}
        # Previously consumed raw history can remain in the ordinary acquisition
        # window. The owning kernel/machine checkpoints already contain it.
        last_requested = max(requested)
        fresh = [row for row, clock in zip(source_rows, clocks)
                 if clock <= last_requested and (self.last_primary_time is None or clock > self.last_primary_time)]
        if not fresh:
            raise ValueError("feature_signal_page_source_not_advanced")
        signals = []
        for start in range(0, len(fresh), page_size):
            page = fresh[start:start + page_size]
            page_inputs = {**inputs, "bars": page, "bar": page[-1], source.node_id:
                {**(payload if isinstance(payload, Mapping) else {}), "bars": page}}
            result = await staged.run(engine, workflow, inputs=page_inputs, variables=variables,
                primary_bars=page, source_identity=source_identity, **run_options)
            if result.status != "completed":
                return result
            from .workflow_engine import _extract_signal_rows
            signals.extend(row for row in _extract_signal_rows(result.output)
                if parse_utc_timestamp(row["timestamp"], path="signal") in requested)
        # Preserve the original native signal rows, without retaining warmup
        # events or presenting a last-warmup event as an execution signal.
        result.output = {**result.output, "signals": signals, "runtimeSignals": [], "latestSignal": None,
            "data": {**result.output.get("data", {}), "signals": signals, "runtimeSignals": [], "latestSignal": None},
            "meta": {**result.output.get("meta", {}), "count": len(signals)},
            "stats": {**result.output.get("stats", {}), "signals": len(signals)},
            "summary": {**result.output.get("summary", {}), "signals": len(signals)}}
        for name in ("checkpoints", "previous_rows", "last_outputs", "owner", "last_primary_time"):
            setattr(self, name, getattr(staged, name))
        computations.clear()
        computations.update(run_options["computation_replay_states"])
        return result

    async def _run_uncommitted(self, engine: Any, workflow: Any, *, inputs: dict[str, Any],
                  variables: dict[str, Any], primary_bars: Any = None,
                  source_identity: Any = None, **run_options: Any) -> Any:
        if workflow.model_dump(mode="json", by_alias=True) != self.workflow:
            raise ValueError("simulation_feature_checkpoint_workflow_changed")
        if source_identity != self.source_identity:
            raise ValueError("simulation_feature_checkpoint_source_changed")
        owner = (variables.get("symbol"), variables.get("timeframe"), variables.get("runtimeMode"))
        if self.owner is not None and owner != self.owner:
            raise ValueError("simulation_feature_checkpoint_source_changed")
        primary = primary_bars if primary_bars is not None else (inputs.get("bars") or [])
        if isinstance(primary, Mapping):
            primary = primary.get("bars") or []
        primary_times = [parse_utc_timestamp(row["timestamp"], path="primary") for row in primary]
        if (not primary_times or primary_times != sorted(set(primary_times))
                or (self.last_primary_time is not None and primary_times[0] <= self.last_primary_time)):
            raise ValueError("simulation_feature_checkpoint_page_order_invalid")
        self.owner = owner
        from .ordered_mtf_replay import supports_ordered_mtf_feature_replay, run_ordered_page
        if supports_ordered_mtf_feature_replay(workflow):
            result = await run_ordered_page(self, engine, workflow, inputs=inputs,
                variables=variables, run_options=run_options)
            if result.status == "completed": self.last_primary_time = primary_times[-1]
            return result
        fresh_graph = supports_bounded_feature_graph_replay(workflow)
        if fresh_graph:
            if run_options.get("computation_replay_states") is None:
                raise ValueError("bounded_feature_graph_requires_computation_checkpoints")
            # Each node owns its bounded history. Joins see only the exact
            # current page, never differently sized predecessor suffixes.
            variables = {**variables, "__nativeReplayFreshRows__": True}
        nodes = {node.node_id: node for node in workflow.nodes if node.enabled}
        edges = [edge for edge in workflow.edges
                 if edge.from_node_id in nodes and edge.to_node_id in nodes]
        # The SDK analyzer accepts the legacy top-level rule lists. Project the
        # v3 feature-set rule declarations into that analyzer's input shape;
        # evaluation still uses the unchanged native v3 graph.
        history_workflow = workflow.model_copy(deep=True)
        for item in history_workflow.nodes:
            if item.type == "decision.signal_rule_engine" and item.config.get("featureSets"):
                for section in ("entryRules", "exitRules"):
                    item.config[section] = [rule for group in item.config["featureSets"]
                        for rule in group.get(section, [])]
        pending = {key for key, node in nodes.items() if node.type == "feature.state_machine"}
        prepared: dict[str, dict[str, Any]] = {}

        def ancestors(target: str) -> set[str]:
            result: set[str] = set()
            stack = [target]
            while stack:
                current = stack.pop()
                for edge in edges:
                    if edge.to_node_id == current and edge.from_node_id not in result:
                        result.add(edge.from_node_id)
                        stack.append(edge.from_node_id)
            return result

        while pending:
            ready = sorted(key for key in pending
                           if not (ancestors(key) & pending))
            if not ready:
                raise ValueError("simulation_feature_checkpoint_dependency_cycle")
            for key in ready:
                node = nodes[key]
                incoming = [edge for edge in edges if edge.to_node_id == key]
                if len(incoming) != 1 or incoming[0].to_input_key != "features":
                    raise ValueError("simulation_feature_checkpoint_requires_one_feature_input")
                closure = ancestors(key)
                if any(nodes[item].type not in _PREFIX_TYPES for item in closure):
                    raise ValueError("simulation_feature_checkpoint_requires_independent_prefix")
                prefix = workflow.model_copy(deep=True)
                prefix.nodes = [item for item in prefix.nodes if item.node_id in closure]
                prefix.edges = [item for item in prefix.edges
                                if item.from_node_id in closure and item.to_node_id in closure]
                prefix.output_node_id = incoming[0].from_node_id
                prefix.output_contract.type = "feature_set"
                prefix.output_contract.publishable = False
                prefix.entry_workflow = False
                prefix_options = dict(run_options)
                if prefix_options.get("trusted_internal_replay"):
                    # The original graph has been validated by its owner. A
                    # private feature prefix is not a publishable strategy.
                    prefix_options.update(validate_workflow=False, compact_internal_replay=False)
                prefix_result = await engine.run(prefix, inputs=inputs, variables=variables,
                    precomputed_node_outputs=prepared, **prefix_options)
                if prefix_result.status != "completed":
                    issues = [issue.message for issue in engine.validate(prefix) if issue.severity == "error"]
                    raise RuntimeError(f"simulation_feature_checkpoint_prefix_failed:{prefix_result.error}:{issues}")
                if run_options.get("computation_replay_states") is not None:
                    # The prefix has advanced native recursive indicators. Reuse
                    # that exact output in the final graph, never consume the
                    # same source page twice or fall back to a full prefix.
                    for node_run in prefix_result.node_runs:
                        if node_run.status == "completed" and node_run.output is not None:
                            prepared[str(node_run.node_id)] = node_run.output
                # Honor the original edge selector rather than assuming $.data.
                payload = prefix_result.output
                path = incoming[0].from_path
                for part in path.removeprefix("$.").split(".") if path != "$" else ():
                    payload = payload.get(part) if isinstance(payload, Mapping) else None
                if not isinstance(payload, Mapping):
                    raise ValueError("simulation_feature_checkpoint_feature_payload_missing")
                data = payload.get("data", payload)
                rows = data.get("featureRows")
                if not isinstance(rows, list):
                    raise ValueError("simulation_feature_checkpoint_feature_rows_missing")
                from ..strategy_semantics.state_machine import compile_state_machine_config
                partition_by = compile_state_machine_config(node.config).partition_by
                normalized = normalize_feature_frame(rows, partition_by=partition_by)
                partitions = partition_feature_frame(normalized, partition_by)
                saved = self.checkpoints.get(key, {})
                new_rows = []
                for partition, values in partitions.items():
                    partition_key = "|".join(str(value) for value in partition)
                    last = (saved.get(partition_key) or {}).get("lastInputTimestamp")
                    last_time = parse_utc_timestamp(last, path="checkpoint") if last else None
                    new_rows.extend(row for row in values if last_time is None
                        or parse_utc_timestamp(row["timestamp"], path="row") > last_time)
                new_rows.sort(key=lambda row: (parse_utc_timestamp(row["timestamp"], path="row"), str(row.get("symbol"))))
                requirement = engine._required_history_for_node(history_workflow, key)
                if ((requirement.has_calendar_windows and not supports_noise_feature_graph_replay(workflow))
                        or requirement.bar_warmup > 5000):
                    raise ValueError("simulation_feature_checkpoint_downstream_history_not_bounded")
                # The proven merged graph has only pointwise downstream
                # formulas/rules. Match each native pack's one predecessor;
                # calendar history lives in the downstream noise kernel.
                keep = 1 if supports_noise_feature_graph_replay(workflow) else max(requirement.bar_warmup, 1)
                if new_rows:
                    state_inputs = {"type":"feature_set", "data":{"featureRows":new_rows,
                        "latest":new_rows[-1],"rows":len(new_rows)},"artifacts":{"bars":new_rows}}
                    started = time.perf_counter()
                    result = await engine.debug_node(node_type="feature.state_machine",config=node.config,
                        resolved_inputs={"features":state_inputs}, runtime_mode="backtest",
                        variables={**variables,"stateMachineCheckpoints":{"debug-node":saved}})
                    from ..historical_runtime.event_trace import record_node_performance
                    record_node_performance(key, "feature.state_machine", time.perf_counter() - started)
                    if result.status != "completed":
                        raise RuntimeError(f"simulation_feature_checkpoint_scan_failed:{result.error}")
                    output = _copy_runtime_containers(result.output)
                    self.checkpoints[key] = {**saved, **output["artifacts"]["stateMachineCheckpoints"]}
                    output["artifacts"]["stateMachineCheckpoints"] = self.checkpoints[key]
                    emitted = output["data"]["featureRows"]
                    # Only the last row is needed when a later primary page
                    # has no new row for this feature. Never persist a whole
                    # initial warmup page inside a supposedly bounded state.
                    # Select the bounded continuation before copying it. Wide
                    # market-only machines can emit thousands of rows and a
                    # transition on every bar; copying that entire page just to
                    # discard it repeats most of the preparation's memory work.
                    cached = {name: value for name, value in output.items()
                              if name not in {"trace", "stats"}}
                    cached["data"] = {**output["data"],
                        "featureRows": output["data"]["featureRows"][-1:],
                        "rows": len(output["data"]["featureRows"][-1:])}
                    cached["artifacts"] = {**output["artifacts"],
                        "bars": output["artifacts"]["bars"][-1:]}
                    # Per-call diagnostics are not continuation state. Retaining
                    # the initial transition trace would grow with the prefix.
                    self.last_outputs[key] = _copy_runtime_containers(cached)
                else:
                    if key not in self.last_outputs:
                        raise ValueError("simulation_feature_checkpoint_initial_feature_rows_missing")
                    output = copy.deepcopy(self.last_outputs[key])
                    emitted = []
                    output["data"]["featureRows"] = emitted
                previous = {} if fresh_graph else self.previous_rows.get(key, {})
                current = partition_feature_frame(emitted, partition_by)
                self.previous_rows[key] = {**previous, **{partition:
                    [dict(row) for row in [*previous.get(partition, []), *values][-keep:]]
                    for partition, values in current.items()}}
                if fresh_graph:
                    self.previous_rows[key] = {}
                context = [row for values in previous.values() for row in values]
                if context:
                    emitted[:0] = context
                    emitted.sort(key=lambda row: (parse_utc_timestamp(row["timestamp"], path="row"), str(row.get("symbol"))))
                    output["artifacts"]["bars"] = [dict(row) for row in emitted]
                    output["meta"]["incrementalReplayContextRows"] = len(context)
                    output["data"]["rows"] = len(emitted)
                output["data"]["latest"] = emitted[-1] if emitted else None
                prepared[key] = output
                pending.remove(key)
        result = await engine.run(workflow,inputs=inputs,variables=variables,
            precomputed_node_outputs=prepared,**run_options)
        if result.status == "completed":
            self.last_primary_time = primary_times[-1]
        return result


def supports_native_computation_replay(workflow: Any) -> bool:
    """Conservative proof for independent, row-aligned recursive feature graphs."""
    from .ordered_mtf_replay import supports_ordered_mtf_feature_replay
    if supports_ordered_mtf_feature_replay(workflow) or supports_noise_feature_graph_replay(workflow) or supports_bounded_feature_graph_replay(workflow):
        return True
    from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import compile_runtime_computation_plan
    from ati_shared_sdk.common.workflow_runtime.computation_replay import supports_computation_replay
    nodes = [node for node in workflow.nodes if node.enabled]
    sources = [node for node in nodes if node.type in {"source.market_bars", "input.market_bars"}]
    if (len(sources) != 1 or not any(node.type == "feature.indicator_pack" for node in nodes)
            or any(edge.when is not None for edge in workflow.edges)
            or workflow.workflow_config.evaluation_mode not in {None, "vectorized"}
            or sources[0].config.get("symbol") != workflow.execution_profile.symbol
            or sources[0].config.get("timeframe") != workflow.execution_profile.timeframe
            or workflow.execution_profile.timeframe not in {"1m", "5m", "15m", "30m", "1h", "4h"}):
        return False
    allowed = {"source.market_bars", "input.market_bars", "feature.indicator_pack",
               "decision.signal_rule_engine", "execution.trade_signal_batch", "feature.state_machine"}
    machines = [node for node in nodes if node.type == "feature.state_machine"]
    if machines:
        packs = [node for node in nodes if node.type == "feature.indicator_pack"]
        if len(machines) != 1 or len(packs) != 1:
            return False
        incoming = [edge for edge in workflow.edges if edge.to_node_id == machines[0].node_id]
        if (len(incoming) != 1 or incoming[0].from_node_id != packs[0].node_id
                or incoming[0].to_input_key != "features"):
            return False
    for node in nodes:
        if (node.type not in allowed or node.config.get("useCache")
                or node.config.get("cachePolicy", {}).get("enabled")):
            return False
        if node.type == "feature.indicator_pack":
            incoming = [edge for edge in workflow.edges if edge.to_node_id == node.node_id]
            if (len(incoming) != 1 or incoming[0].from_node_id != sources[0].node_id
                    or incoming[0].to_input_key != "bars"):
                return False
            try:
                if not supports_computation_replay(compile_runtime_computation_plan(node.config)):
                    return False
            except ValueError:
                return False
        if node.type == "decision.signal_rule_engine":
            if node.config.get("alignment", {}).get("mode", "exact") != "exact":
                return False
            groups = node.config.get("featureSets") or [node.config]
            for group in groups:
                for rule in [*group.get("entryRules", []), *group.get("exitRules", [])]:
                    if rule.get("operator") not in {"gt", "gte", "lt", "lte", "eq", "neq", "is_true", "is_false"}:
                        return False
                    for side in ("left", "right"):
                        operand = rule.get(side) or {}
                        if "[" in str(operand.get("ref", "")):
                            return False
    return True


def supports_noise_feature_graph_replay(workflow: Any) -> bool:
    """Exact single-clock fan-out/merge with native noise-area continuation.

    This proves a narrow row-preserving graph, not arbitrary joins or stateful
    position-dependent execution. Node implementations remain owned by engine.
    """
    from .computation_runtime_cache import compile_runtime_computation_plan
    from .computation_replay import supports_computation_replay
    if not getattr(workflow, "workflow_config", None) or not getattr(workflow, "execution_profile", None):
        return False
    if (workflow.workflow_config.evaluation_mode not in {None, "vectorized"}
            or workflow.execution_profile.timeframe not in {"1m", "5m", "15m", "30m", "1h", "4h"}):
        return False
    nodes = list(workflow.nodes)
    allowed = {"source.market_bars", "input.market_bars", "feature.indicator_pack",
               "feature.state_machine", "feature.row_merge", "feature.computation_transform",
               "decision.signal_rule_engine", "execution.trade_signal_batch"}
    if any(not node.enabled or node.type not in allowed or node.config.get("useCache")
           or node.config.get("cachePolicy", {}).get("enabled") for node in nodes):
        return False
    sources = [n for n in nodes if n.type in {"source.market_bars", "input.market_bars"}]
    if (len(sources) != 1 or any(edge.when is not None for edge in workflow.edges)
            or sources[0].config.get("symbol") != workflow.execution_profile.symbol
            or sources[0].config.get("timeframe") != workflow.execution_profile.timeframe):
        return False
    noise = False
    merged = False
    for node in nodes:
        incoming = [edge for edge in workflow.edges if edge.to_node_id == node.node_id]
        if node.type in {"feature.indicator_pack", "feature.computation_transform"}:
            if len(incoming) != 1:
                return False
            if node.type == "feature.indicator_pack" and (incoming[0].from_node_id != sources[0].node_id
                                                         or incoming[0].to_input_key != "bars"):
                return False
            if node.type == "feature.computation_transform" and incoming[0].to_input_key != "features":
                return False
            try:
                plan = compile_runtime_computation_plan(node.config)
                if not supports_computation_replay(plan):
                    return False
                noise |= any(item.implementation_name == "intraday_noise_area" for item in plan.computations)
            except ValueError:
                return False
        elif node.type == "feature.row_merge":
            merged = True
            if (set(node.config.get("joinKeys", [])) != {"symbol", "timestamp"}
                    or node.config.get("missingRowPolicy") != "error"
                    or node.config.get("collisionPolicy") != "error"):
                return False
        elif node.type == "feature.state_machine":
            if (len(incoming) != 1 or incoming[0].to_input_key != "features"
                    or node.config.get("partitionBy", ["symbol"]) != ["symbol"]
                    or set(node.config.get("exports", {})) & {"symbol", "timestamp", "time", "timeframe", "barIndex"}):
                return False
        elif node.type == "decision.signal_rule_engine":
            if node.config.get("alignment", {}).get("mode", "exact") != "exact":
                return False
            for group in node.config.get("featureSets") or [node.config]:
                for rule in [*group.get("entryRules", []), *group.get("exitRules", [])]:
                    if rule.get("operator") not in {"gt", "gte", "lt", "lte", "eq", "neq", "is_true", "is_false"}:
                        return False
                    if any("[" in str((rule.get(side) or {}).get("ref", "")) for side in ("left", "right")):
                        return False
    return noise and merged and any(n.type == "feature.state_machine" for n in nodes)


def supports_bounded_feature_graph_replay(workflow: Any) -> bool:
    """Bounded single-clock fan-out/merge with independently continued nodes.

    This proves a narrow row-preserving graph, not arbitrary joins or stateful
    position-dependent execution. Node implementations remain owned by engine.
    """
    from .computation_runtime_cache import compile_runtime_computation_plan
    from .computation_replay import supports_computation_replay
    if not getattr(workflow, "workflow_config", None) or not getattr(workflow, "execution_profile", None):
        return False
    if (workflow.workflow_config.evaluation_mode not in {None, "vectorized"}
            or workflow.execution_profile.timeframe not in {"1m", "5m", "15m", "30m", "1h", "4h"}):
        return False
    nodes = list(workflow.nodes)
    allowed = {"source.market_bars", "input.market_bars", "feature.indicator_pack",
               "feature.state_machine", "feature.row_merge", "feature.computation_transform",
               "decision.signal_rule_engine", "execution.trade_signal_batch"}
    if any(not node.enabled or node.type not in allowed or node.config.get("useCache")
           or node.config.get("cachePolicy", {}).get("enabled") for node in nodes):
        return False
    sources = [n for n in nodes if n.type in {"source.market_bars", "input.market_bars"}]
    if (len(sources) != 1 or any(edge.when is not None for edge in workflow.edges)
            or sources[0].config.get("symbol") != workflow.execution_profile.symbol
            or sources[0].config.get("timeframe") != workflow.execution_profile.timeframe):
        return False
    merged = False
    for node in nodes:
        incoming = [edge for edge in workflow.edges if edge.to_node_id == node.node_id]
        if node.type in {"feature.indicator_pack", "feature.computation_transform"}:
            if len(incoming) != 1:
                return False
            if node.type == "feature.indicator_pack" and (incoming[0].from_node_id != sources[0].node_id
                                                         or incoming[0].to_input_key != "bars"):
                return False
            if node.type == "feature.computation_transform" and incoming[0].to_input_key != "features":
                return False
            try:
                plan = compile_runtime_computation_plan(node.config)
                if not supports_computation_replay(plan):
                    return False
                if any(item.required_history.has_calendar_windows for item in plan.computations):
                    return False
            except ValueError:
                return False
        elif node.type == "feature.row_merge":
            merged = True
            if (set(node.config.get("joinKeys", [])) != {"symbol", "timestamp"}
                    or node.config.get("missingRowPolicy") != "error"
                    or node.config.get("collisionPolicy") != "error"):
                return False
        elif node.type == "feature.state_machine":
            if (len(incoming) != 1 or incoming[0].to_input_key != "features"
                    or node.config.get("partitionBy", ["symbol"]) != ["symbol"]
                    or set(node.config.get("exports", {})) & {"symbol", "timestamp", "time", "timeframe", "barIndex"}):
                return False
            from ..strategy_semantics.state_machine import compile_state_machine_config
            try:
                machine = compile_state_machine_config(node.config)
                if machine.requires_unbounded_history or machine.required_lookback > 5000 or node.config.get("executionPositionContext"):
                    return False
            except ValueError:
                return False
        elif node.type == "decision.signal_rule_engine":
            if node.config.get("alignment", {}).get("mode", "exact") != "exact":
                return False
            for group in node.config.get("featureSets") or [node.config]:
                for rule in [*group.get("entryRules", []), *group.get("exitRules", [])]:
                    if rule.get("operator") not in {"gt", "gte", "lt", "lte", "eq", "neq", "is_true", "is_false"}:
                        return False
                    if any("[" in str((rule.get(side) or {}).get("ref", "")) for side in ("left", "right")):
                        return False
    return merged and any(n.type == "feature.state_machine" for n in nodes)


def _encode_value(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("feature_checkpoint_naive_clock")
        return ["datetime", value.isoformat()]
    if isinstance(value, Decimal):
        return ["decimal", str(value)]
    if isinstance(value, Mapping):
        return ["dict", [[_encode_value(key), _encode_value(item)] for key, item in value.items()]]
    if isinstance(value, (tuple, list)):
        return ["tuple" if isinstance(value, tuple) else "list", [_encode_value(item) for item in value]]
    if value is None or type(value) in {str, int, float, bool}:
        return ["scalar", value]
    raise ValueError("feature_checkpoint_value_unsupported")


def _decode_value(value: Any) -> Any:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("feature_checkpoint_value_invalid")
    kind, items = value
    if kind == "scalar" and (items is None or type(items) in {str, int, float, bool}):
        return items
    if kind == "datetime":
        result = datetime.fromisoformat(items)
        if result.tzinfo is None:
            raise ValueError("feature_checkpoint_naive_clock")
        return result
    if kind == "decimal":
        return Decimal(items)
    if kind in {"tuple", "list"} and isinstance(items, list):
        result = [_decode_value(item) for item in items]
        return tuple(result) if kind == "tuple" else result
    if kind == "dict" and isinstance(items, list):
        result = {}
        for key, item in items:
            decoded_key = _decode_value(key)
            if decoded_key in result:
                raise ValueError("feature_checkpoint_duplicate_key")
            result[decoded_key] = _decode_value(item)
        return result
    raise ValueError("feature_checkpoint_value_invalid")


def encode_replay_state(state: Any) -> dict[str, Any]:
    payload = _encode_value(state)
    checksum = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return {"schemaVersion": "native-feature-checkpoint.v1", "payload": payload, "checksum": checksum}


def decode_replay_state(document: Mapping[str, Any]) -> Any:
    if document.get("schemaVersion") != "native-feature-checkpoint.v1":
        raise ValueError("feature_checkpoint_schema_invalid")
    checksum = hashlib.sha256(json.dumps(document["payload"], sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    if checksum != document.get("checksum"):
        raise ValueError("feature_checkpoint_checksum_invalid")
    return _decode_value(document["payload"])



def supports_stateful_prefix_computation_replay(workflow: Any) -> bool:
    """Prove a single-source stateful prefix can retain native SDK checkpoints.

    Only the position-independent source/indicator prefix becomes incremental.
    Decisions, state machines and trading continue on the existing per-bar path.
    Unknown prefix nodes keep full-history replay rather than truncate history.
    """
    from ati_shared_sdk.common.workflow_runtime.computation_runtime_cache import compile_runtime_computation_plan
    from ati_shared_sdk.common.workflow_runtime.computation_replay import supports_computation_replay

    if any(not node.enabled for node in workflow.nodes):
        return False
    nodes = list(workflow.nodes)
    if getattr(getattr(workflow, "workflow_config", None), "evaluation_mode", None) != "stateful_bar":
        return False
    sources = [node for node in nodes if node.type in {"source.market_bars", "input.market_bars"}]
    packs = [node for node in nodes if node.type == "feature.indicator_pack"]
    if (len(sources) != 1 or not packs or any(edge.when is not None for edge in workflow.edges)
            or sources[0].config.get("symbol") != workflow.execution_profile.symbol
            or sources[0].config.get("timeframe") != workflow.execution_profile.timeframe
            or workflow.execution_profile.timeframe not in {"1m", "5m", "15m", "30m", "1h", "4h"}):
        return False
    # These are the other vector-prefix node types recognized by the stateful
    # runner. They need their own exact continuation before history can shrink.
    unsupported_prefix = {"feature.row_merge",
        "feature.rolling_statistics", "feature.volume_profile", "feature.asof_join",
        "feature.market_regime_classifier"}
    if any(node.type in unsupported_prefix for node in nodes):
        return False
    # A transform after a machine is dynamic: the native per-bar owner already
    # carries its independent kernel checkpoint. It does not invalidate the
    # source/indicator prefix's continuation or require rereading that prefix.
    by_id = {node.node_id: node for node in nodes}
    for node in nodes:
        if node.type != 'feature.computation_transform':
            continue
        incoming = [edge for edge in workflow.edges if edge.to_node_id == node.node_id]
        if (len(incoming) != 1 or incoming[0].to_input_key != 'features'
                or incoming[0].from_path != '$'
                or by_id[incoming[0].from_node_id].type != 'feature.state_machine'):
            return False
        try:
            if not supports_computation_replay(compile_runtime_computation_plan(node.config)):
                return False
        except ValueError:
            return False
    pack_ids = {node.node_id for node in packs}
    if not any(edge.from_node_id in pack_ids and edge.to_node_id not in pack_ids
               for edge in workflow.edges):
        return False
    if any(edge.from_node_id == sources[0].node_id and edge.to_node_id not in pack_ids
           for edge in workflow.edges):
        # A non-prefix consumer may require the full raw source history.
        return False
    for node in [*sources, *packs]:
        if node.config.get("useCache") or node.config.get("cachePolicy", {}).get("enabled"):
            return False
        incoming = [edge for edge in workflow.edges if edge.to_node_id == node.node_id]
        if node in sources:
            if incoming:
                return False
        elif (len(incoming) != 1 or incoming[0].from_node_id != sources[0].node_id
                or incoming[0].to_input_key != "bars"):
            return False
    for node in packs:
        try:
            if not supports_computation_replay(compile_runtime_computation_plan(node.config)):
                return False
        except ValueError:
            return False
    return True
