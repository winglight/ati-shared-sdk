from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import adx_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="dmi", version="1.0.0", title="Directional Movement Index", title_zh="方向运动指数",
    description="Plus/minus directional indicators and ADX from one shared calculation.", description_zh="一次共享计算输出正负方向指标和 ADX。",
    category="trend", aliases=("directional_movement_index", "directional_indicator"),
    input_ports=(InputPortDefinition("high", default_ref="bar.high"), InputPortDefinition("low", default_ref="bar.low"), InputPortDefinition("close", default_ref="bar.close")),
    parameters=(ParameterDefinition("length", "integer", 14, minimum=1, unit="bars"), ParameterDefinition("smoothing", "integer", 14, minimum=1, unit="bars")),
    output_ports=(OutputPortDefinition("plusDi", default_alias="plusDi"), OutputPortDefinition("minusDi", default_alias="minusDi"), OutputPortDefinition("adx", default_alias="adx")),
)


def _compute(context, inputs, parameters):
    values = adx_series(numeric_series(inputs["high"]), numeric_series(inputs["low"]), numeric_series(inputs["close"]), int(parameters["length"]), int(parameters["smoothing"]))
    return dict(zip(("plusDi", "minusDi", "adx"), values, strict=True))


KERNEL = CallableIndicatorKernel(
    DEFINITION,
    _compute,
    required_history=lambda parameters: int(parameters["length"]) + int(parameters["smoothing"]),
)
