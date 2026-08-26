from __future__ import annotations

from ati_shared_sdk.common.risk_ee_spec import (
    build_strategy_exit_lifecycle_v3_json_schema,
)


def test_strategy_exit_lifecycle_prompt_schema_uses_runtime_semantics() -> None:
    schema = build_strategy_exit_lifecycle_v3_json_schema()
    rule = schema["properties"]["rules"]["items"]

    assert schema["properties"]["schemaVersion"]["const"] == ("strategy-exit-lifecycle.v3")
    assert "hard_stop.atr_multiple" in rule["properties"]["semantic"]["enum"]
    assert "reverse_signal.reduce_then_close" in rule["properties"]["semantic"]["enum"]
    assert "session_close.flatten" not in rule["properties"]["semantic"]["enum"]
    assert "strategyEESpec" not in schema["properties"]

    contracts = {
        branch["if"]["properties"]["semantic"]["const"]: branch["then"]["properties"]
        for branch in rule["allOf"]
    }
    assert contracts["hard_stop.atr_multiple"]["layer"] == {"const": "risk"}
    assert contracts["reverse_signal.reduce_then_close"]["layer"] == {"const": "state"}
