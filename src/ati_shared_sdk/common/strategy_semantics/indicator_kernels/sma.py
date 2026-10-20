from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import sma_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="sma", version="1.0.0", title="Simple Moving Average", title_zh="简单移动平均线",
    description="Arithmetic mean over a complete causal window.", description_zh="在完整因果窗口内计算算术平均。",
    category="trend", aliases=("simple_moving_average",),
    input_ports=(InputPortDefinition("source", default_ref="bar.close", title="Source", title_zh="输入序列"),),
    parameters=(ParameterDefinition("length", "integer", 20, minimum=1, title="Length", title_zh="周期", unit="bars"),),
    output_ports=(OutputPortDefinition("value", default_alias="sma", title="SMA", title_zh="简单均线"),),
)


def _compute(context, inputs, parameters):
    return {"value": sma_series(numeric_series(inputs["source"]), int(parameters["length"]), state=context.replay_state)}


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
