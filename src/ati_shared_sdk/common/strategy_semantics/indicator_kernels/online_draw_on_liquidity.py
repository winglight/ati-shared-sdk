from __future__ import annotations

from .ae_smf_shared import ae_smf_rows
from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel


DEFINITION = IndicatorDefinition(
    name="online_draw_on_liquidity_feature_set", version="1.0.0", title="Online Draw-on-Liquidity Feature Set", title_zh="在线流动性目标特征集",
    description="Typed AE-SMF liquidity-state record for each bar.", description_zh="每根 K 线对应的 AE-SMF 流动性状态记录。",
    category="structure", aliases=("draw_on_liquidity",),
    input_ports=(InputPortDefinition("bars", data_type="barFrame", default_ref="bar.frame"),),
    parameters=(ParameterDefinition("warmupBars", "integer", 10, minimum=0, unit="bars"),),
    output_ports=(OutputPortDefinition("featureSet", data_type="series<drawOnLiquidityFeatureSet.v1|null>", default_alias="drawOnLiquidity"),),
)


def _compute(context, inputs, parameters):
    return {"featureSet": [dict(row) if row else None for row in ae_smf_rows(context)]}


KERNEL = CallableIndicatorKernel(DEFINITION, _compute)
