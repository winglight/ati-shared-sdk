from __future__ import annotations

from .ae_smf_shared import ae_smf_rows
from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel


DEFINITION = IndicatorDefinition(
    name="ucb_threshold_by_trend_strength_regime", version="1.0.0", title="UCB Threshold by Trend-Strength Regime", title_zh="按趋势强度分区的 UCB 阈值",
    description="Adaptive probability threshold selected by trend-strength arm.", description_zh="按趋势强度臂选择的自适应概率阈值。",
    category="adaptive", aliases=("ucb_regime_threshold",),
    input_ports=(InputPortDefinition("bars", data_type="barFrame", default_ref="bar.frame"),),
    parameters=(ParameterDefinition("thrBase", "number", 0.55), ParameterDefinition("thrStep", "number", 0.04), ParameterDefinition("thresholdArms", "integer", 5, minimum=1)),
    output_ports=(OutputPortDefinition("threshold", default_alias="ucbThreshold"),),
)


def _compute(context, inputs, parameters):
    return {"threshold": [row.get("adaptiveThreshold") for row in ae_smf_rows(context)]}


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
