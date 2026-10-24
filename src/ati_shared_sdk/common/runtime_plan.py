"""Single deterministic compiler entry point for Strategy Spec runtimes."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from .schemas.strategy_spec import StrategySpecDocument, compute_strategy_spec_hash
from .strategy_semantics.signal_rule_engine_dsl import (
    DEFAULT_SIGNAL_RULE_FEATURES,
    compile_signal_rule_engine_config,
)
from .strategy_semantics.state_machine import compile_state_machine_config
from .strategy_semantics.market_regime import compile_market_regime_config
from .strategy_semantics.volume_profile import compile_volume_profile_config
from .workflow_runtime.computation_runtime_cache import compile_runtime_computation_plan
from .workflow_runtime.row_merge import compile_row_merge_config
from .workflow_runtime.signal_feature_contract import (
    FIXED_SIGNAL_FEATURES_BY_NODE_TYPE, declared_feature_output_fields,
)


CAPABILITY_BY_NODE_VERSION = {
    ("source.execution_feedback", "execution_feedback.v1"): "source.execution_feedback@execution_feedback.v1",
    ("feature.indicator_pack", "indicator_pack.v3"): "feature.indicator_pack@indicator_pack.v3",
    ("feature.row_merge", "row_merge.v1"): "feature.row_merge@row_merge.v1",
    ("feature.computation_transform", "computation_transform.v1"): "feature.computation_transform@computation_transform.v1",
    ("feature.volume_profile", "volume_profile.v1"): "feature.volume_profile@volume_profile.v1",
    ("feature.state_machine", "feature_state_machine.v1"): "feature.state_machine@feature_state_machine.v1",
    ("feature.asof_join", "feature_asof_join.v1"): "feature.asof_join@feature_asof_join.v1",
    ("feature.market_regime_classifier", "market_regime.two_axis.v1"): "feature.market_regime_classifier@market_regime.two_axis.v1",
    ("decision.signal_rule_engine", "signal_rule_engine.dsl.v2"): "decision.signal_rule_engine@signal_rule_engine.dsl.v2",
    ("decision.signal_rule_engine", "signal_rule_engine.dsl.v3"): "decision.signal_rule_engine@signal_rule_engine.dsl.v3",
}


class RuntimePlanCompilationError(ValueError):
    def __init__(self, message: str, *, code: str, path: str) -> None:
        super().__init__(message)
        self.code, self.path = code, path


@dataclass(frozen=True)
class CompiledStrategyRuntimePlan:
    normalized_spec: StrategySpecDocument
    compiled_window_programs: Mapping[str, Any]
    compiled_state_machines: Mapping[str, Any]
    compiled_signal_rules: Mapping[str, Any]
    subscription_plan: tuple[Mapping[str, Any], ...]
    feature_catalog: frozenset[str]
    capability_requirements: frozenset[str]
    spec_hash: str


def compile_strategy_runtime_plan(
    spec: StrategySpecDocument | Mapping[str, Any],
    capabilities: Collection[str] | Mapping[str, Any] | None = None,
) -> CompiledStrategyRuntimePlan:
    normalized = spec if isinstance(spec, StrategySpecDocument) else StrategySpecDocument.model_validate(spec)
    semantics = normalized.runtime_semantics_spec
    enabled_nodes = [node for node in normalized.stage_graph_spec.nodes if node.enabled]
    has_state_machine = any(node.type == "feature.state_machine" for node in enabled_nodes)
    if has_state_machine and (semantics is None or semantics.stateful_feature_runtime is None):
        raise RuntimePlanCompilationError(
            "State-machine workflows require runtimeSemanticsSpec.statefulFeatureRuntime.",
            code="workflow_runtime_semantics_missing",
            path="runtimeSemanticsSpec.statefulFeatureRuntime",
        )
    if semantics is not None:
        # Strategy v3 carries its authoritative risk/exit ownership in
        # strategyV3Projection.  riskManagementSpec/exitEngineSpec are legacy
        # compiled shadows and are intentionally absent from Studio exports.
        # Requiring those shadows here rejects an otherwise valid v3 workflow
        # before the runner can resolve its effective runtime policy set.
        if normalized.spec_layering_mode != "strategy_v3":
            if not normalized.risk_management_spec.enabled:
                raise RuntimePlanCompilationError("Risk owner requires enabled riskManagementSpec.", code="workflow_semantic_owner_conflict", path="riskManagementSpec.enabled")
            if normalized.exit_engine_spec is None or not normalized.exit_engine_spec.enabled:
                raise RuntimePlanCompilationError("Exit owner requires enabled exitEngineSpec.", code="workflow_semantic_owner_conflict", path="exitEngineSpec.enabled")
        for index, node in enumerate(enabled_nodes):
            if node.type.startswith("risk.") or node.type.startswith("exit."):
                raise RuntimePlanCompilationError("Risk/exit nodes conflict with runtime Spec ownership.", code="workflow_semantic_owner_conflict", path=f"stageGraphSpec.nodes[{index}].type")
    state_machines: dict[str, Any] = {}
    signal_rules: dict[str, Any] = {}
    feature_catalog = set(DEFAULT_SIGNAL_RULE_FEATURES)
    for node in enabled_nodes:
        if node.type == "feature.volume_profile":
            # Metrics are opt-in; diagnostics are always emitted and registered
            # by the shared fixed-field contract below.
            feature_catalog.update(compile_volume_profile_config(node.config).outputs)
        fixed_features = FIXED_SIGNAL_FEATURES_BY_NODE_TYPE.get(node.type)
        if fixed_features is not None:
            feature_catalog.update(fixed_features)
        elif node.type in {"feature.indicator_pack", "feature.computation_transform"}:
            feature_catalog.update(_declared_indicator_features(node.config))
        elif node.type == "feature.row_merge":
            for item in node.config.get("inputs", []) if isinstance(node.config.get("inputs"), list) else []:
                if not isinstance(item, Mapping):
                    continue
                for projection in item.get("select", []) if isinstance(item.get("select"), list) else []:
                    if isinstance(projection, Mapping):
                        name = str(projection.get("as") or projection.get("field") or "").strip()
                        if name:
                            feature_catalog.add(name)
        elif node.type == "feature.state_machine":
            # Compile the same declared row contract as Workflow validation.
            # Native owner fields exist only for the explicit typed-context
            # opt-in; declaring them does not supply the execution provider.
            feature_catalog.update(declared_feature_output_fields(normalized.stage_graph_spec, node.node_id))
        elif node.type == "feature.asof_join":
            feature_catalog.update(str(item) for item in (node.config.get("outputFeatures") or []))
        elif node.type == "feature.market_regime_classifier":
            feature_catalog.update(
                {
                    "marketRegime",
                    "trendDirection",
                    "directionalityState",
                    "directionalityScore",
                    "volatilityState",
                    "volatilityScore",
                    "marketRegimeConfidence",
                    "previousMarketRegime",
                    "regimeChanged",
                    "regimeBarsHeld",
                    "regimeReasonCodes",
                }
            )
    requirements: set[str] = {"order.lifecycle@order_lifecycle.v1"} if semantics is not None else set()
    for index, node in enumerate(enabled_nodes):
        version = str(node.config.get("version") or "")
        capability = CAPABILITY_BY_NODE_VERSION.get((node.type, version))
        if capability:
            requirements.add(capability)
        if node.type == "source.execution_feedback":
            if version != "execution_feedback.v1" or set(node.config) != {"version"}:
                raise RuntimePlanCompilationError("Execution feedback requires execution_feedback.v1 with no inline payload.", code="execution_feedback_config_invalid", path=f"stageGraphSpec.nodes[{index}].config")
            requirements.add("source.execution_feedback@execution_feedback.v1")
        elif node.type == "feature.state_machine":
            compiled = compile_state_machine_config(node.config)
            state_machines[node.node_id] = compiled
        elif node.type == "feature.asof_join":
            if version != "feature_asof_join.v1" or node.config.get("direction") != "backward" or node.config.get("requireClosed") is not True:
                raise RuntimePlanCompilationError("ASOF join is not causal.", code="workflow_future_reference_detected", path=f"stageGraphSpec.nodes[{index}].config")
        elif node.type == "feature.market_regime_classifier":
            compile_market_regime_config(node.config)
        elif node.type in {"feature.indicator_pack", "feature.computation_transform"}:
            compile_runtime_computation_plan(node.config)
        elif node.type == "feature.row_merge":
            compile_row_merge_config(node.config)
        elif node.type == "decision.signal_rule_engine":
            signal_rules[node.node_id] = compile_signal_rule_engine_config(node.config, available_features=feature_catalog, node_id=node.node_id)
    supported = _supported_capabilities(capabilities)
    missing = sorted(requirements - supported) if capabilities is not None else []
    if missing:
        raise RuntimePlanCompilationError(
            f"Runtime capabilities are missing: {', '.join(missing)}",
            code="workflow_runtime_capability_missing",
            path="runtimeCapabilities",
        )
    spec_hash = compute_strategy_spec_hash(normalized)
    normalized.spec_hash = spec_hash
    return CompiledStrategyRuntimePlan(
        normalized_spec=normalized,
        compiled_window_programs={node_id: item.windows for node_id, item in state_machines.items()},
        compiled_state_machines=state_machines,
        compiled_signal_rules=signal_rules,
        subscription_plan=tuple(item.model_dump(by_alias=True, mode="json") for item in normalized.data_subscription_spec.subscriptions),
        feature_catalog=frozenset(feature_catalog),
        capability_requirements=frozenset(requirements),
        spec_hash=spec_hash,
    )


def _declared_indicator_features(config: Mapping[str, Any]) -> set[str]:
    features: set[str] = set()

    def add_outputs(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            features.add(value.strip())
        elif isinstance(value, Collection) and not isinstance(value, (str, bytes, Mapping)):
            for item in value:
                if isinstance(item, str):
                    add_outputs(item)
                elif isinstance(item, Mapping):
                    for key in ("outputs", "featureOutputs", "outputFeatures"):
                        add_outputs(item.get(key))

    for key in ("featureOutputs", "outputFeatures", "features", "customFeatures", "featureSpecs"):
        add_outputs(config.get(key))
    computations = config.get("computations")
    if isinstance(computations, Collection) and not isinstance(computations, (str, bytes, Mapping)):
        for computation in computations:
            if isinstance(computation, Mapping):
                outputs = computation.get("outputs")
                if isinstance(outputs, Mapping):
                    features.update(
                        str(alias).strip()
                        for alias in outputs.values()
                        if str(alias).strip()
                    )
    derived = config.get("derivedFeatures")
    if isinstance(derived, Mapping):
        features.update(str(name).strip() for name in derived if str(name).strip())
    return features


def _supported_capabilities(value: Collection[str] | Mapping[str, Any] | None) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, Mapping):
        return {str(key) for key, status in value.items() if status is True or status == "supported"}
    return {str(item) for item in value}
