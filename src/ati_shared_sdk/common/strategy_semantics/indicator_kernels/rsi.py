from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import rsi_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="rsi", version="1.0.0", title="Relative Strength Index", title_zh="相对强弱指数",
    description="Wilder relative strength oscillator.", description_zh="使用 Wilder 平滑的相对强弱振荡指标。",
    category="momentum", aliases=("relative_strength_index",),
    input_ports=(InputPortDefinition("source", default_ref="bar.close"),),
    parameters=(ParameterDefinition("length", "integer", 14, minimum=1, unit="bars"),),
    output_ports=(OutputPortDefinition("value", default_alias="rsi"),),
)


def _compute(context, inputs, parameters):
    return {"value": rsi_series(numeric_series(inputs["source"]), int(parameters["length"]), state=context.replay_state)}


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
