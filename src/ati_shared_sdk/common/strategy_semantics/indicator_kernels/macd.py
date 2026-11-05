from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import macd_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="macd", version="1.0.0", title="Moving Average Convergence Divergence", title_zh="指数平滑异同移动平均线",
    description="Difference of fast and slow EMAs with signal and histogram.", description_zh="快慢 EMA 差值及其信号线和柱状图。",
    category="momentum", aliases=("moving_average_convergence_divergence",),
    input_ports=(InputPortDefinition("source", default_ref="bar.close"),),
    parameters=(ParameterDefinition("fastLength", "integer", 12, minimum=1), ParameterDefinition("slowLength", "integer", 26, minimum=1), ParameterDefinition("signalLength", "integer", 9, minimum=1)),
    output_ports=(OutputPortDefinition("line", default_alias="macd"), OutputPortDefinition("signal", default_alias="macdSignal"), OutputPortDefinition("histogram", default_alias="macdHistogram")),
)


def _compute(context, inputs, parameters):
    values = macd_series(
        numeric_series(inputs["source"]), int(parameters["fastLength"]), int(parameters["slowLength"]),
        int(parameters["signalLength"]), state=context.replay_state,
    )
    return dict(zip(("line", "signal", "histogram"), values, strict=True))


KERNEL = CallableIndicatorKernel(
    DEFINITION,
    _compute,
    required_history=lambda parameters: int(parameters["slowLength"]) + int(parameters["signalLength"]),
)
