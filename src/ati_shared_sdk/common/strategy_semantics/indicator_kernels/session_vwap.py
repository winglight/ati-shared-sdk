from __future__ import annotations

from datetime import time
from zoneinfo import ZoneInfo

from ati_shared_sdk.common.strategy_semantics.indicators import session_vwap_series

from .base import IndicatorDefinition, InputPortDefinition, OutputPortDefinition, ParameterDefinition
from .factory import CallableIndicatorKernel, numeric_series


DEFINITION = IndicatorDefinition(
    name="session_vwap", version="1.0.0", title="Session VWAP", title_zh="会话成交量加权均价",
    description="Cumulative VWAP reset at an exchange-local wall-clock time.", description_zh="在交易所本地指定时间重置的累计成交量加权均价。",
    category="volume", aliases=("vwap", "session_volume_weighted_average_price"),
    input_ports=(InputPortDefinition("source", default_ref="bar.hlc3"), InputPortDefinition("volume", default_ref="bar.volume")),
    parameters=(ParameterDefinition("sessionTimezone", "string", "America/New_York", control="timezone"), ParameterDefinition("resetTime", "string", "09:30:00", control="time")),
    output_ports=(OutputPortDefinition("value", default_alias="vwap"),),
)


def _compute(context, inputs, parameters):
    source, volumes = numeric_series(inputs["source"]), numeric_series(inputs["volume"])
    rows = [{**dict(row), "close": source[index], "volume": volumes[index]} for index, row in enumerate(context.rows)]
    return {"value": session_vwap_series(rows, price_source="close", session_timezone=str(parameters["sessionTimezone"]), reset_time=str(parameters["resetTime"]), state=context.replay_state)}


def _validate(inputs, parameters):
    timezone = str(parameters["sessionTimezone"]).strip()
    try:
        ZoneInfo(timezone)
    except (KeyError, ValueError) as exc:
        raise ValueError("sessionTimezone must be a valid IANA timezone.") from exc
    reset_time = str(parameters["resetTime"]).strip()
    try:
        parsed = time.fromisoformat(reset_time)
    except ValueError as exc:
        raise ValueError("resetTime must use HH:MM:SS format.") from exc
    if len(reset_time) != 8 or reset_time.count(":") != 2 or parsed.tzinfo is not None:
        raise ValueError("resetTime must use HH:MM:SS format.")


KERNEL = CallableIndicatorKernel(DEFINITION, _compute, validate=_validate)
