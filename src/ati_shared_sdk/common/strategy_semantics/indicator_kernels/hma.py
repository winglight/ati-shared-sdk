from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import hma_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="hma", version="1.0.0", title="Hull Moving Average", title_zh="赫尔移动平均线",
    description="Legacy Hull moving average used by indicator_pack.v2.", description_zh="indicator_pack.v2 使用的兼容赫尔移动平均线。",
    category="trend", input_ports=(InputPortDefinition("source", default_ref="bar.close"),),
    parameters=(ParameterDefinition("length", "integer", 30, minimum=1, unit="bars"),),
    output_ports=(OutputPortDefinition("value", default_alias="hma"),), hidden=True,
)


def _compute(context, inputs, parameters):
    return {"value": hma_series(numeric_series(inputs["source"]), int(parameters["length"]), state=context.replay_state)}


KERNEL = CallableIndicatorKernel(DEFINITION, _compute, required_history=lambda parameters: int(parameters["length"]) * 3)
