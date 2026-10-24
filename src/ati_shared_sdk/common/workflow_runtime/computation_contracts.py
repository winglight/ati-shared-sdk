"""Canonical contracts for registry-driven feature computation."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Any, Mapping

from ati_shared_sdk.common.history_requirements import HistoryRequirement
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.base import IndicatorKernel
from .formula_feature_engine import FORMULA_COMPUTATION_LANGUAGE_VERSION


INDICATOR_PACK_V2 = "indicator_pack.v2"
INDICATOR_PACK_V3 = "indicator_pack.v3"
COMPUTATION_TRANSFORM_V1 = "computation_transform.v1"
FORMULA_IMPLEMENTATION_NAME = "feature_formula"
FORMULA_IMPLEMENTATION_VERSION = "2.0.0"
FORMULA_LANGUAGE_VERSION = FORMULA_COMPUTATION_LANGUAGE_VERSION
# Catalog element-type annotations describe the same single row series. They
# do not select another resolver or coerce the underlying values.
ANNOTATED_SERIES_REFERENCE_TYPES = frozenset({
    "series<number>", "series<boolean>", "series<string>",
})


@dataclass(frozen=True)
class TypedReference:
    value_type: str
    refs: tuple[str, ...]


@dataclass(frozen=True)
class CompiledCondition:
    condition_type: str
    expression: str | None = None
    tree: ast.Expression | None = None
    on_null: str = "false"


@dataclass(frozen=True)
class CompiledComputation:
    computation_id: str
    kind: str
    implementation_name: str
    implementation_version: str
    inputs: Mapping[str, TypedReference]
    parameters: Mapping[str, Any]
    outputs: Mapping[str, str]
    condition: CompiledCondition
    dependencies: tuple[str, ...]
    required_history: HistoryRequirement
    kernel: IndicatorKernel | None = None
    formula_tree: ast.Expression | None = None


@dataclass(frozen=True)
class CompiledComputationPlan:
    source_version: str
    computations: tuple[CompiledComputation, ...]
    output_aliases: tuple[str, ...]
    required_history: HistoryRequirement
    canonical_config: Mapping[str, Any]
    fingerprint: str
    catalog_fingerprint: str


@dataclass(frozen=True)
class ComputationExecutionResult:
    feature_rows: tuple[dict[str, Any], ...]
    feature_names: tuple[str, ...]
    required_history: HistoryRequirement
    source_rows: tuple[Mapping[str, Any], ...] | None = None


class ComputationConfigError(ValueError):
    def __init__(self, code: str, message: str, *, path: str = "", computation_id: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.path = path
        self.computation_id = computation_id


__all__ = [
    "CompiledComputation",
    "CompiledComputationPlan",
    "CompiledCondition",
    "ComputationConfigError",
    "ComputationExecutionResult",
    "COMPUTATION_TRANSFORM_V1",
    "FORMULA_IMPLEMENTATION_NAME",
    "FORMULA_IMPLEMENTATION_VERSION",
    "FORMULA_LANGUAGE_VERSION",
    "INDICATOR_PACK_V2",
    "INDICATOR_PACK_V3",
    "TypedReference",
    "ANNOTATED_SERIES_REFERENCE_TYPES",
]
