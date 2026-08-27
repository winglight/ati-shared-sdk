"""Small reusable implementation helpers for independent indicator modules."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ati_shared_sdk.common.history_requirements import HistoryRequirement

from .base import IndicatorDefinition, IndicatorKernel, KernelExecutionContext


ComputeFunction = Callable[
    [KernelExecutionContext, Mapping[str, Sequence[Any] | Sequence[Sequence[Any]]], Mapping[str, Any]],
    Mapping[str, Sequence[Any]],
]
ValidationFunction = Callable[[Mapping[str, Any], Mapping[str, Any]], None]
HistoryFunction = Callable[[Mapping[str, Any]], HistoryRequirement | int]


class CallableIndicatorKernel(IndicatorKernel):
    def __init__(
        self,
        definition: IndicatorDefinition,
        compute: ComputeFunction,
        *,
        validate: ValidationFunction | None = None,
        required_history: HistoryFunction | None = None,
    ) -> None:
        self.definition = definition
        self._compute = compute
        self._validate = validate
        self._required_history = required_history

    def validate_configuration(self, inputs: Mapping[str, Any], parameters: Mapping[str, Any]) -> None:
        if self._validate is not None:
            self._validate(inputs, parameters)

    def required_history(self, parameters: Mapping[str, Any]) -> HistoryRequirement:
        if self._required_history is not None:
            return HistoryRequirement.coerce(self._required_history(parameters))
        return super().required_history(parameters)

    def compute(
        self,
        context: KernelExecutionContext,
        inputs: Mapping[str, Sequence[Any] | Sequence[Sequence[Any]]],
        parameters: Mapping[str, Any],
    ) -> Mapping[str, Sequence[Any]]:
        return self._compute(context, inputs, parameters)


def numeric_series(values: Sequence[Any] | Sequence[Sequence[Any]]) -> list[float | None]:
    result: list[float | None] = []
    for value in values:
        if value is None or isinstance(value, bool) or isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            result.append(None)
            continue
        try:
            result.append(float(value))
        except (TypeError, ValueError):
            result.append(None)
    return result


__all__ = ["CallableIndicatorKernel", "numeric_series"]
