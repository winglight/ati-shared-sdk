from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import wma_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="wma", version="1.0.0", title="Weighted Moving Average", title_zh="加权移动平均线",
    description="Linearly weighted moving average with newest values weighted most.", description_zh="越新的数值权重越高的线性加权移动平均。",
    category="trend", aliases=("weighted_moving_average", "rolling_wma"),
    input_ports=(InputPortDefinition("source", default_ref="bar.close", title="Source", title_zh="输入序列"),),
    parameters=(ParameterDefinition("length", "integer", 20, minimum=1, title="Length", title_zh="周期", unit="bars"),),
    output_ports=(OutputPortDefinition("value", default_alias="wma", title="WMA", title_zh="加权均线"),),
)


def _compute(context, inputs, parameters):
    return {"value": wma_series(numeric_series(inputs["source"]), int(parameters["length"]), state=context.replay_state)}


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
