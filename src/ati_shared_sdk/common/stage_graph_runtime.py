"""Minimal StageGraph runtime model shared by strategy services."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Literal, Mapping

from ati_shared_sdk.common.node_semantics_registry import WORKFLOW_NODE_TYPES
from ati_shared_sdk.common.schemas import StageGraphSpec

__all__ = [
    "StageGraphExecutionContext",
    "StageGraphExecutionPlan",
    "StageGraphRuntime",
]

_LIVE_OUTPUT_TYPES = frozenset(
    {
        "TradeSignal",
        "OrderIntent",
        "ExitSignal",
        "trade_signal",
        "trade_signal_batch",
        "order_intent",
        "exit_decision",
    }
)


@dataclass(frozen=True, slots=True)
class StageGraphExecutionContext:
    mode: Literal["warmup", "realtime"] = "realtime"
    workflow_id: str | None = None
    strategy_id: str | None = None
    variables: Mapping[str, Any] | None = None

    @property
    def is_warmup(self) -> bool:
        return self.mode == "warmup"

    def allows_output_type(self, output_object_type: str | None) -> bool:
        if not self.is_warmup:
            return True
        return (output_object_type or "").strip() not in _LIVE_OUTPUT_TYPES


@dataclass(frozen=True, slots=True)
class StageGraphExecutionPlan:
    node_id: str
    type: str
    input_keys: tuple[str, ...]
    output_object_type: str
    enabled: bool

    @property
    def supports_multi_input(self) -> bool:
        return len(self.input_keys) > 1


class StageGraphRuntime:
    """Builds deterministic execution plans from a ``StageGraphSpec``."""

    def __init__(self, spec: StageGraphSpec) -> None:
        self._spec = spec

    @property
    def spec(self) -> StageGraphSpec:
        return self._spec

    def validate(self) -> list[str]:
        issues: list[str] = []
        node_ids = [node.node_id for node in self._spec.nodes]
        seen: set[str] = set()
        for node_id in node_ids:
            if node_id in seen:
                issues.append(f"duplicate nodeId: {node_id}")
                continue
            seen.add(node_id)
        for node in self._spec.nodes:
            node_type = str(node.type or "").strip()
            if node_type not in WORKFLOW_NODE_TYPES:
                issues.append(f"unsupported node type: {node.node_id} ({node_type})")
        known = set(seen)
        for edge in self._spec.edges:
            if edge.from_node_id not in known:
                issues.append(f"edge references unknown source node: {edge.from_node_id}")
            if edge.to_node_id not in known:
                issues.append(f"edge references unknown target node: {edge.to_node_id}")
        if self._spec.output_node_id and self._spec.output_node_id not in known:
            issues.append(f"outputNodeId references unknown node: {self._spec.output_node_id}")
        return issues

    def build_execution_plan(self) -> tuple[StageGraphExecutionPlan, ...]:
        input_keys_by_node: dict[str, list[str]] = {}
        for edge in self._spec.edges:
            keys = input_keys_by_node.setdefault(edge.to_node_id, [])
            if edge.to_input_key not in keys:
                keys.append(edge.to_input_key)
        return tuple(
            StageGraphExecutionPlan(
                node_id=node.node_id,
                type=node.type,
                input_keys=tuple(input_keys_by_node.get(node.node_id, node.input_keys)),
                output_object_type=node.output_object_type,
                enabled=bool(node.enabled),
            )
            for node in self._spec.nodes
        )

    def enabled_node_ids(self) -> tuple[str, ...]:
        return tuple(node.node_id for node in self._spec.nodes if node.enabled)

    def iter_dispatchable_nodes(
        self,
        context: StageGraphExecutionContext,
        *,
        node_ids: Iterable[str] | None = None,
    ) -> tuple[StageGraphExecutionPlan, ...]:
        issues = self.validate()
        if issues:
            raise ValueError("; ".join(issues))
        allowed = set(node_ids or self.enabled_node_ids())
        plans: list[StageGraphExecutionPlan] = []
        for plan in self.build_execution_plan():
            if plan.node_id not in allowed or not plan.enabled:
                continue
            if not context.allows_output_type(plan.output_object_type):
                continue
            plans.append(plan)
        return tuple(plans)
