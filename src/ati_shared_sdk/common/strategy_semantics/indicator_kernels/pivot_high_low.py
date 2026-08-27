from __future__ import annotations

from .ae_smf_shared import ae_smf_rows
from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel


DEFINITION = IndicatorDefinition(
    name="pivot_high_low", version="1.0.0", title="AE-SMF Pivot High/Low Input", title_zh="AE-SMF 枢轴高低点",
    description="Causally confirmed pivot highs and lows.", description_zh="经过右侧窗口确认的因果枢轴高低点。",
    category="liquidity_bundle", aliases=("pivot_points",),
    input_ports=(InputPortDefinition("bars", data_type="barFrame", default_ref="bar.frame"),),
    parameters=(ParameterDefinition("pivLen", "integer", 4, minimum=1, unit="bars"),),
    output_ports=(OutputPortDefinition("pivotHigh", default_alias="pivotHigh"), OutputPortDefinition("pivotLow", default_alias="pivotLow")),
)


def _compute(context, inputs, parameters):
    rows = ae_smf_rows(context)
    return {"pivotHigh": [row.get("pivotHigh") for row in rows], "pivotLow": [row.get("pivotLow") for row in rows]}


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
