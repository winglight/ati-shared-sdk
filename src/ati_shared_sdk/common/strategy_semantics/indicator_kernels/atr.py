from __future__ import annotations

from ati_shared_sdk.common.strategy_semantics.indicators import atr_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="atr", version="1.0.0", title="Average True Range", title_zh="平均真实波幅",
    description="Wilder-smoothed true range with causal gap handling.", description_zh="使用 Wilder 平滑并按因果时钟处理跳空的真实波幅。",
    category="volatility", aliases=("average_true_range",),
    input_ports=(
        InputPortDefinition("high", default_ref="bar.high"), InputPortDefinition("low", default_ref="bar.low"),
        InputPortDefinition("close", default_ref="bar.close"), InputPortDefinition("timestamp", data_type="series<string>", default_ref="bar.timestamp"),
    ),
    parameters=(ParameterDefinition("length", "integer", 14, minimum=1, unit="bars"),),
    output_ports=(OutputPortDefinition("value", default_alias="atr14"),),
)


def _compute(context, inputs, parameters):
    return {"value": atr_series(numeric_series(inputs["high"]), numeric_series(inputs["low"]), numeric_series(inputs["close"]), int(parameters["length"]), timestamps=inputs["timestamp"],
        interval_seconds=context.variables.get("__replayIntervalSeconds__") if context.replay_state is not None else None,
        state=context.replay_state)}


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
