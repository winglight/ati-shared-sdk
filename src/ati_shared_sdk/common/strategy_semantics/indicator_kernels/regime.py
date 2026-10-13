"""Registry adapters for the single versioned causal market-state runtime.

The compiler remains implementation-neutral. Related computations share one
return stream per data/policy identity via the execution context cache.
"""
from __future__ import annotations

import json
import hashlib
from typing import Any, Mapping

from ati_shared_sdk.common.history_requirements import HistoryRequirement
from ati_shared_sdk.common.strategy_semantics.regime_indicators import (
    ACF_NAME, DFA_NAME, VR_NAME, REGIME_NAMES, ALGORITHM_VERSION,
    CONTRACT_VERSION, RETURN_DEFINITION, NUMERIC_POLICY, MAX_HISTORY,
    MAX_SCALES, DEFAULT_SCALES, normalize_regime_params, semantic_parameter_hash,
    NUMERIC_POLICY_DEFINITION,
)
from ati_shared_sdk.common.strategy_semantics.regime_runtime import (
    RegimeRuntime, normalize_regime_data_config, EXAMPLE_DATA_CONFIG,
    REGIME_DATA_CONFIG_SCHEMA, REGIME_FRAME_SCHEMA,
)
from .base import IndicatorDefinition, IndicatorKernel, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from ati_shared_sdk.common.strategy_semantics.regime_market_data import adapt_regime_market_rows, REGIME_MARKET_DATA_BRIDGE_VERSION
from ati_shared_sdk.common.strategy_semantics.regime_source_binding import validate_regime_data_input, resolve_regime_data_input, REGIME_DATA_CONFIG_INPUT_SCHEMA


def _params(parameters):
    return {key: value for key, value in parameters.items() if key != "dataConfig"}


def _group_key(parameters):
    data = normalize_regime_data_config(parameters["dataConfig"])
    return json.dumps([data, parameters["sessionBoundary"], parameters["unexpectedGapPolicy"], parameters["numericPolicy"]], sort_keys=True, separators=(",", ":"))


class RegimeIndicatorKernel(IndicatorKernel):
    def __init__(self, name: str, alias: str, title: str, title_zh: str, description: str):
        specific = {
            VR_NAME: ParameterDefinition("q", "integer", 8, minimum=1, maximum=MAX_HISTORY - 2, description="Overlapping return horizon; q < n. Population variances use their own means."),
            ACF_NAME: ParameterDefinition("lag", "integer", 3, minimum=1, maximum=MAX_HISTORY - 3, description="Correlation lag; 1 <= lag <= n-2. Distinct from output lagBars."),
            DFA_NAME: ParameterDefinition("scales", "array", list(DEFAULT_SCALES), control="json", description="4 to 16 strictly increasing integer scales s>=4 with floor(n/s)>=4; DFA order is fixed to one."),
        }[name]
        self.definition = IndicatorDefinition(
            name=name, version=ALGORITHM_VERSION, title=title, title_zh=title_zh,
            description=description, description_zh=title_zh + "；只使用可证明已收盘、当时可得的连续价格，输出保留空值和质量证据。",
            category="statistics", input_ports=(InputPortDefinition("frame", "series<bar>", default_ref="bar.frame", allowed_refs=("bar.frame",), description="Original bars with calendar-resolved end, availability, closure, session and adjacency proof. Never normalized synthetic closure."),),
            parameters=(
                ParameterDefinition("n", "integer", 120, minimum=4, maximum=MAX_HISTORY-1, description="Number of consecutive returns. Requires n+1+lagBars price positions, <=10000."),
                specific,
                ParameterDefinition("lagBars", "integer", 0, minimum=0, maximum=MAX_HISTORY-5, description="Shift the completed indicator by this many observed bar positions. Resets clear lagged values."),
                ParameterDefinition("sessionBoundary", "string", "reset", enum=("reset", "carry")),
                ParameterDefinition("unexpectedGapPolicy", "string", "reset", enum=("reset",)),
                ParameterDefinition("numericPolicy", "string", NUMERIC_POLICY, enum=(NUMERIC_POLICY,)),
                ParameterDefinition("dataConfig", "object", dict(EXAMPLE_DATA_CONFIG), description="Required provenance and calendar contract. Default is an explicitly synthetic fixture example; replace for real data. Bars must match this identity."),
            ),
            output_ports=(
                OutputPortDefinition("value", default_alias=alias, description="Finite versioned statistic, or null during warmup/reset/invalid input; zero is a valid value."),
                OutputPortDefinition("evidence", "series<regime_diagnostics.v1>", default_alias=alias+"Evidence", nullable=False, description="Per-bar status/reasons, counts, algorithm/numeric versions, normalized parameters and hash, input and output availability, data configuration, and scale diagnostics."),
            ),
        )

    def validate_configuration(self, inputs, parameters):
        normalize_regime_params(self.definition.name, _params(parameters))
        validate_regime_data_input(parameters["dataConfig"])

    def required_history(self, parameters):
        p = normalize_regime_params(self.definition.name, _params(parameters))
        return HistoryRequirement.bars(p["n"] + 1 + p["lagBars"])

    def catalog_metadata(self):
        return {
            "contractVersion": CONTRACT_VERSION, "returnDefinition": RETURN_DEFINITION,
            "numericPolicy": NUMERIC_POLICY,
            "numericPolicyDefinition": NUMERIC_POLICY_DEFINITION,
            "resourceLimits": {"maxRetainedPricePositions": MAX_HISTORY, "maxScales": MAX_SCALES},
            "availability": {"rowCardinality": "anchor", "clock": "explicit_causal_available_at", "batch": True, "streaming": True, "checkpoint": True},
            "nullPolicy": "preserve_every_position_reset_on_gap_no_partial_window",
            "conditionPolicy": "always",
            "inputOrderPolicy": "preserve_event_stream",
            "requiredExplicitParameters": ["dataConfig"],
            "dataConfigSchema": REGIME_DATA_CONFIG_INPUT_SCHEMA,
            "sourceBindingExample": {"binding": "source_manifest.v1", "snapshotMode": "retrospective", "session": "RTH"},
            "frameSchema": REGIME_FRAME_SCHEMA,
            "marketDataBridgeVersion": REGIME_MARKET_DATA_BRIDGE_VERSION,
            "warmupPolicy": "Session reset needs n+1+lagBars scheduled prices within one session; n=120 is not reachable in a normal 78-bar RTH 5-minute session. No automatic n/session policy changes.",
            "supportedSourceVersions": ["indicator_pack.v3", "computation_transform.v1"],
            "streamingImplementation": "ati_shared_sdk.common.strategy_semantics.regime_runtime.RegimeRuntime",
        }

    def compute(self, context, inputs, parameters):
        requested_data = validate_regime_data_input(parameters["dataConfig"])
        def resolved_parameters(p):
            binding_key = ("regime_data_binding", json.dumps(p["dataConfig"], sort_keys=True))
            resolved = context.memoize(binding_key, lambda: resolve_regime_data_input(p["dataConfig"], inputs["frame"]))
            return {**p, "dataConfig": resolved}
        parameters = resolved_parameters(parameters)
        group = _group_key(parameters)
        specs = {}
        candidates = list(context.node_config.get("features", []))
        candidates.append({"type": self.definition.name, "params": parameters})
        for candidate in candidates:
            name = candidate.get("type")
            p = candidate.get("params", {})
            if name not in REGIME_NAMES:
                continue
            p = resolved_parameters(p)
            if _group_key(p) != group:
                continue
            normalized = normalize_regime_params(name, _params(p))
            identity = semantic_parameter_hash(name, normalized, normalize_regime_data_config(p["dataConfig"]))
            specs[identity] = {"id": identity, "name": name, "parameters": normalized}
        identity = semantic_parameter_hash(self.definition.name, _params(parameters), normalize_regime_data_config(parameters["dataConfig"]))
        key = (CONTRACT_VERSION, group, tuple(sorted(specs)))
        def execute():
            data_config = normalize_regime_data_config(parameters["dataConfig"])
            if context.replay_state is None:
                runtime = RegimeRuntime(list(specs.values()), data_config)
            else:
                if context.replay_state.setdefault("identity", key) != key:
                    raise ValueError("computation_replay_source_changed")
                runtime = context.replay_state.get(key)
                if runtime is None:
                    runtime = RegimeRuntime(list(specs.values()), data_config)
                    context.replay_state[key] = runtime
                elif runtime.data_config != data_config:
                    raise ValueError("computation_replay_source_changed")
            frame = adapt_regime_market_rows(inputs["frame"], data_config, session_boundary=parameters["sessionBoundary"])
            if data_config["snapshotMode"] == "retrospective":
                frame = [{**row, "actualPIT": False, "availabilityBasis": "logical_bar_close_retrospective_snapshot"} for row in frame]
            clock_domain = context.memoize(("causal_clock_domain",), lambda: data_config["snapshotMode"])
            if clock_domain != data_config["snapshotMode"]:
                raise ValueError("mixed_clock_domains: use separate computation nodes for retrospective and point-in-time frames")
            context.memoize(("causal_effective_rows",), lambda: frame)
            decisions = [(row["decisionTime"] if row["decisionTime"] is not None else "") if "decisionTime" in row else row.get("barEnd", row.get("end", row.get("timestamp") if data_config["timestampLabel"] == "end" else "")) for row in frame]
            return runtime.run(frame, decision_times=decisions)
        results = context.memoize(key, execute)
        evidence = [row[identity] for row in results]
        if "binding" in requested_data:
            recipe_hash = hashlib.sha256(json.dumps(requested_data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            evidence = [{**row, "sourceBinding": dict(requested_data), "sourceBindingHash": recipe_hash} for row in evidence]
        clocks = context.memoize(("causal_output_clocks",), lambda: {})
        ends = context.memoize(("causal_output_ends",), lambda: {})
        for index, row in enumerate(evidence):
            if row.get("barEnd") is not None:
                ends[index] = row["barEnd"]
            if row.get("availableAt") is not None:
                clocks.setdefault(index, []).append(row["availableAt"])
        return {"value": [row["value"] for row in evidence], "evidence": evidence}


KERNELS = (
    RegimeIndicatorKernel(VR_NAME, "varianceRatio", "Population variance ratio", "总体方差比", "Overlapping q-period population variance divided by q times one-period variance; no finite-sample correction or significance claim."),
    RegimeIndicatorKernel(ACF_NAME, "autocorrelation", "Common-mean autocorrelation", "共同均值自相关", "Lagged product sum centered on the full-window mean, divided by the full-window deviation sum; no pairwise Pearson normalization."),
    RegimeIndicatorKernel(DFA_NAME, "hurstDfa1", "Returns DFA1 slope", "收益率一阶去趋势斜率", "Demeaned-return cumulative profile; two-sided segmentation, per-segment linear OLS and /s MSE; equal-scale log fluctuation slope. Values are not clipped to [0,1]."),
)
