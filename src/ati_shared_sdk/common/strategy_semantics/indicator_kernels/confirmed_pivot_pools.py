from __future__ import annotations

from .ae_smf_shared import ae_smf_rows
from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel


DEFINITION = IndicatorDefinition(
    name="confirmed_pivot_pools", version="1.0.0", title="Confirmed Pivot Pools", title_zh="已确认枢轴流动性池",
    description="Versioned buyside and sellside pivot-pool records.", description_zh="版本化的买侧和卖侧枢轴流动性池记录。",
    category="structure", aliases=("pivot_pools",),
    input_ports=(InputPortDefinition("bars", data_type="barFrame", default_ref="bar.frame"),),
    parameters=(ParameterDefinition("maxPools", "integer", 8, minimum=1), ParameterDefinition("removeTakenPools", "boolean", False)),
    output_ports=(OutputPortDefinition("pools", data_type="series<confirmedPivotPoolSet.v1|null>", default_alias="confirmedPivotPools"),),
)


def _compute(context, inputs, parameters):
    return {"pools": [row.get("confirmedPivotPools") for row in ae_smf_rows(context)]}


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
