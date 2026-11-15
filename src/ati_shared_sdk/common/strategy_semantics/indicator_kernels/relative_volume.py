from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import relative_volume_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="relative_volume", version="1.0.0", title="Relative Volume", title_zh="相对成交量",
    description="Current volume divided by its complete rolling average.", description_zh="当前成交量除以完整滚动平均成交量。",
    category="volume", aliases=("rvol", "relative_volume_ratio"),
    input_ports=(InputPortDefinition("volume", default_ref="bar.volume"),),
    parameters=(ParameterDefinition("lookback", "integer", 20, minimum=1, unit="bars"),),
    output_ports=(OutputPortDefinition("ratio", default_alias="relativeVolume"), OutputPortDefinition("averageVolume", default_alias="averageVolume")),
)


def _batch_compute(context, inputs, parameters):
    values = relative_volume_series(numeric_series(inputs["volume"]), int(parameters["lookback"]))
    return {"ratio": values[0], "averageVolume": values[1]}


def _compute(context, inputs, parameters):
    from .finite_multi_input_replay import compute_finite_multi_input
    return compute_finite_multi_input(context, inputs, parameters, kernel="relative_volume",
        history=int(parameters["lookback"]), batch=_batch_compute)


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
