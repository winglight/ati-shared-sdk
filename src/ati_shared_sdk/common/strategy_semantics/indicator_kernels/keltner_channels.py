from __future__ import annotations

from copy import deepcopy

from ati_shared_sdk.common.strategy_semantics.indicators import atr_series, ema_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="keltner_channels", version="1.0.0", title="Keltner Channels", title_zh="肯特纳通道",
    description="EMA channel offset by a multiple of ATR.", description_zh="以 ATR 倍数围绕 EMA 构造的波动通道。",
    category="volatility", aliases=("keltner", "kc"),
    input_ports=(InputPortDefinition("source", default_ref="bar.close"), InputPortDefinition("high", default_ref="bar.high"), InputPortDefinition("low", default_ref="bar.low"), InputPortDefinition("close", default_ref="bar.close"), InputPortDefinition("timestamp", data_type="series<string>", default_ref="bar.timestamp")),
    parameters=(ParameterDefinition("length", "integer", 20, minimum=1), ParameterDefinition("atrLength", "integer", 10, minimum=1), ParameterDefinition("atrMultiplier", "number", 2.0, exclusive_minimum=0)),
    output_ports=(OutputPortDefinition("middle", default_alias="keltnerMiddle"), OutputPortDefinition("upper", default_alias="keltnerUpper"), OutputPortDefinition("lower", default_alias="keltnerLower")),
)


def _compute(context, inputs, parameters):
    staged = deepcopy(context.replay_state) if context.replay_state is not None else None
    if staged and (set(staged) != {"schema", "parameters", "ema", "atr"}
            or staged.get("schema") != "keltner.v1" or staged.get("parameters") != dict(parameters)
            or not isinstance(staged.get("ema"), dict) or not isinstance(staged.get("atr"), dict)):
        raise ValueError("keltner_replay_state_invalid")
    if staged is not None and not staged:
        staged.update(schema="keltner.v1", parameters=deepcopy(dict(parameters)), ema={}, atr={})
    middle = ema_series(numeric_series(inputs["source"]), int(parameters["length"]),
                       state=staged["ema"] if staged is not None else None)
    atr = atr_series(numeric_series(inputs["high"]), numeric_series(inputs["low"]), numeric_series(inputs["close"]),
                     int(parameters["atrLength"]), timestamps=inputs["timestamp"],
                     interval_seconds=context.variables.get("__replayIntervalSeconds__") if staged is not None else None,
                     state=staged["atr"] if staged is not None else None)
    multiplier = float(parameters["atrMultiplier"])
    upper = [None if base is None or spread is None else base + multiplier * spread for base, spread in zip(middle, atr, strict=False)]
    lower = [None if base is None or spread is None else base - multiplier * spread for base, spread in zip(middle, atr, strict=False)]
    if context.replay_state is not None and len(inputs["source"]) > 0:
        context.replay_state.clear()
        context.replay_state.update(staged)
    return {"middle": middle, "upper": upper, "lower": lower}


KERNEL = CallableIndicatorKernel(
    DEFINITION,
    _compute,
    required_history=lambda parameters: max(int(parameters["length"]), int(parameters["atrLength"])),
)
