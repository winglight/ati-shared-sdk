"""Formal node framework for Strategy Studio runtime."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Literal, Mapping

from .schemas import StrategyStudioNodeDefinition

CORE_OUTPUT_TYPES = {
    "market_bars",
    "market_snapshot",
    "content_bundle",
    "feature_set",
    "selection_result",
    "analysis_result",
    "decision_result",
    "trade_signal_batch",
}

OUTPUT_CONTRACT_SCHEMAS: dict[str, dict[str, Any]] = {
    "market_bars": {"data_keys": {"symbol", "timeframe", "bars"}},
    "market_snapshot": {"data_keys": set()},
    "content_bundle": {"data_keys": {"items"}},
    "feature_set": {"data_keys": {"latest"}},
    "selection_result": {"data_keys": {"candidates"}},
    "analysis_result": {"data_keys": set()},
    "decision_result": {"data_keys": {"action"}},
    "trade_signal_batch": {"data_keys": {"signals", "runtimeSignals", "latestSignal"}},
}


@dataclass(slots=True)
class NodeContext:
    workflow_id: str
    workflow_version: str
    run_id: str
    node_id: str
    node_type: str
    mode: Literal["research", "backtest", "paper", "live", "replay"]
    config: dict[str, Any]
    runtime_inputs: dict[str, Any]
    variables: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class NodeRunRecord:
    node_run_id: str
    run_id: str
    workflow_id: str
    node_id: str
    node_type: str
    status: Literal["queued", "running", "completed", "failed", "skipped", "cancelled"]
    started_at: datetime | None
    finished_at: datetime | None
    attempt: int
    input_preview: dict[str, Any]
    output_preview: dict[str, Any] | None
    input_artifact_id: str | None
    output_artifact_id: str | None
    metrics: dict[str, Any]
    error: dict[str, Any] | None


class BaseNode(ABC):
    type: str
    category: str
    version: str = "1"
    output_type: str = "generic_object"

    @classmethod
    @abstractmethod
    def get_definition(cls) -> StrategyStudioNodeDefinition:
        raise NotImplementedError

    @abstractmethod
    async def run(self, ctx: NodeContext, inputs: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    async def validate_inputs(self, ctx: NodeContext, inputs: dict[str, Any]) -> None:
        del ctx, inputs

    async def validate_config(self, ctx: NodeContext) -> None:
        del ctx

    async def before_run(self, ctx: NodeContext, inputs: dict[str, Any]) -> None:
        del ctx, inputs

    async def after_run(self, ctx: NodeContext, output: dict[str, Any]) -> None:
        self.validate_output_contract(output)

    async def on_error(self, ctx: NodeContext, error: Exception) -> None:
        del ctx, error

    async def build_preview(self, ctx: NodeContext, output: dict[str, Any]) -> dict[str, Any]:
        del ctx
        return {
            "type": output.get("type"),
            "keys": sorted(output.keys()),
        }

    def validate_output_contract(self, output: Mapping[str, Any]) -> None:
        output_type = str(output.get("type") or "").strip()
        if output_type and output_type not in CORE_OUTPUT_TYPES and output_type != self.output_type:
            raise RuntimeError(f"Unsupported output contract `{output_type}` for node `{self.type}`.")
        if self.output_type in CORE_OUTPUT_TYPES and output_type != self.output_type:
            raise RuntimeError(f"Node `{self.type}` must emit `{self.output_type}`, got `{output_type}`.")
        if "data" not in output:
            raise RuntimeError(f"Node `{self.type}` output must include `data`.")
        data = output.get("data")
        if not isinstance(data, Mapping):
            raise RuntimeError(f"Node `{self.type}` output data must be an object.")
        schema = OUTPUT_CONTRACT_SCHEMAS.get(output_type or self.output_type, {})
        required_keys = set(schema.get("data_keys") or set())
        missing_keys = sorted(key for key in required_keys if key not in data)
        if missing_keys:
            raise RuntimeError(f"Node `{self.type}` output data is missing keys: {', '.join(missing_keys)}.")


class FunctionNode(BaseNode):
    def __init__(
        self,
        *,
        definition: StrategyStudioNodeDefinition,
        output_type: str,
        runner: Callable[[NodeContext, dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> None:
        self.type = definition.node_type
        self.category = definition.category
        self.output_type = output_type
        self._definition = definition
        self._runner = runner

    @classmethod
    def get_definition(cls) -> StrategyStudioNodeDefinition:
        raise NotImplementedError("FunctionNode instances expose definitions dynamically.")

    async def run(self, ctx: NodeContext, inputs: dict[str, Any]) -> dict[str, Any]:
        await self.validate_config(ctx)
        await self.validate_inputs(ctx, inputs)
        await self.before_run(ctx, inputs)
        output = await self._runner(ctx, inputs)
        await self.after_run(ctx, output)
        return output

    def definition(self) -> StrategyStudioNodeDefinition:
        return self._definition
