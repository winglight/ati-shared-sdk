"""Registry-driven indicator kernels used by every Strategy Studio runtime."""

from .base import (
    IndicatorDefinition,
    IndicatorKernel,
    InputPortDefinition,
    KernelExecutionContext,
    OutputPortDefinition,
    ParameterDefinition,
)
from .registry import INDICATOR_REGISTRY, IndicatorRegistry, register_builtin_indicators

register_builtin_indicators()

__all__ = [
    "INDICATOR_REGISTRY",
    "IndicatorDefinition",
    "IndicatorKernel",
    "IndicatorRegistry",
    "InputPortDefinition",
    "KernelExecutionContext",
    "OutputPortDefinition",
    "ParameterDefinition",
    "register_builtin_indicators",
]
