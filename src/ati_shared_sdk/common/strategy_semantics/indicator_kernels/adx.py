from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import adx_series, adx_replay_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="adx", version="1.0.0", title="Average Directional Index", title_zh="平均趋向指数",
    description="Trend-strength component of the directional movement system.", description_zh="方向运动系统中的趋势强度指标。",
    category="trend", aliases=("average_directional_index",),
    input_ports=(InputPortDefinition("high", default_ref="bar.high"), InputPortDefinition("low", default_ref="bar.low"), InputPortDefinition("close", default_ref="bar.close")),
    parameters=(ParameterDefinition("length", "integer", 14, minimum=1, unit="bars"),),
    output_ports=(OutputPortDefinition("value", default_alias="adx"),),
)


def _compute(context, inputs, parameters):
    length = int(parameters["length"])
    compute = adx_series if context.replay_state is None else adx_replay_series
    options = {} if context.replay_state is None else {"state": context.replay_state}
    _, _, values = compute(numeric_series(inputs["high"]), numeric_series(inputs["low"]), numeric_series(inputs["close"]), length, length, **options)
    return {"value": values}


KERNEL = CallableIndicatorKernel(DEFINITION, _compute, required_history=lambda parameters: int(parameters["length"]) * 2)
