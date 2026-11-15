from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import wavetrend_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="wavetrend", version="1.0.0", title="WaveTrend Oscillator", title_zh="WaveTrend 振荡指标",
    description="EMA-normalized price deviation oscillator.", description_zh="使用 EMA 标准化价格偏差的振荡指标。",
    category="momentum", aliases=("wave_trend",),
    input_ports=(InputPortDefinition("source", default_ref="bar.hlc3"),),
    parameters=(ParameterDefinition("channelLength", "integer", 10, minimum=1), ParameterDefinition("averageLength", "integer", 11, minimum=1)),
    output_ports=(OutputPortDefinition("value", default_alias="wavetrend"),),
)


def _compute(context, inputs, parameters):
    return {"value": wavetrend_series(numeric_series(inputs["source"]), int(parameters["channelLength"]), int(parameters["averageLength"]), state=context.replay_state)}


KERNEL = CallableIndicatorKernel(
    DEFINITION,
    _compute,
    required_history=lambda parameters: int(parameters["channelLength"]) + int(parameters["averageLength"]),
)
