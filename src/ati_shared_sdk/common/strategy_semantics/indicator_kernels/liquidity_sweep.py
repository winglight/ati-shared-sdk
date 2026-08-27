from __future__ import annotations

from .ae_smf_shared import ae_smf_rows
from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition
from .factory import CallableIndicatorKernel


DEFINITION = IndicatorDefinition(
    name="liquidity_sweep", version="1.0.0", title="Liquidity Sweep", title_zh="流动性扫单",
    description="Bullish or bearish sweep of the nearest confirmed pool.", description_zh="对最近已确认流动性池的多头或空头扫单。",
    category="structure", aliases=("sweep",),
    input_ports=(InputPortDefinition("bars", data_type="barFrame", default_ref="bar.frame"),), parameters=(),
    output_ports=(OutputPortDefinition("sweep", data_type="series<string|null>", default_alias="liquiditySweep"),),
)


def _compute(context, inputs, parameters):
    return {"sweep": [row.get("liquiditySweep") for row in ae_smf_rows(context)]}


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
