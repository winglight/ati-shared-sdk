from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import ema_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="ema", version="1.0.0", title="Exponential Moving Average", title_zh="指数移动平均线",
    description="Exponentially weighted moving average of a numeric series.", description_zh="对数值序列计算指数加权移动平均。",
    category="trend", aliases=("exponential_moving_average",),
    input_ports=(InputPortDefinition("source", default_ref="bar.close", title="Source", title_zh="输入序列"),),
    parameters=(ParameterDefinition("length", "integer", 20, minimum=1, title="Length", title_zh="周期", unit="bars"),),
    output_ports=(OutputPortDefinition("value", default_alias="ema20", title="EMA", title_zh="指数均线"),),
)


def _compute(context, inputs, parameters):
    return {"value": ema_series(numeric_series(inputs["source"]), int(parameters["length"]), state=context.replay_state)}


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
