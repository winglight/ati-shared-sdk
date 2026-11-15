from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import cci_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="cci", version="1.0.0", title="Commodity Channel Index", title_zh="商品通道指数",
    description="Typical-price deviation oscillator.", description_zh="基于典型价格偏差的振荡指标。",
    category="momentum", aliases=("commodity_channel_index",),
    input_ports=(InputPortDefinition("high", default_ref="bar.high"), InputPortDefinition("low", default_ref="bar.low"), InputPortDefinition("close", default_ref="bar.close")),
    parameters=(ParameterDefinition("length", "integer", 20, minimum=1, unit="bars"),),
    output_ports=(OutputPortDefinition("value", default_alias="cci"),),
)


def _batch_compute(context, inputs, parameters):
    return {"value": cci_series(numeric_series(inputs["high"]), numeric_series(inputs["low"]), numeric_series(inputs["close"]), int(parameters["length"]))}


def _compute(context, inputs, parameters):
    from .finite_multi_input_replay import compute_finite_multi_input
    return compute_finite_multi_input(context, inputs, parameters, kernel="cci",
        history=int(parameters["length"]), batch=_batch_compute)


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
