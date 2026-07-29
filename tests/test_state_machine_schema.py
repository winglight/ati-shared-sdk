from __future__ import annotations

import pytest

from ati_shared_sdk.common.strategy_semantics.state_machine import (
    StateMachineError,
    compile_state_machine_config,
)


def _valid_config() -> dict[str, object]:
    return {
        "version": "feature_state_machine.v1",
        "partitionBy": ["symbol"],
        "orderBy": "timestamp",
        "evaluation": {
            "trigger": "bar_close",
            "transitionPolicy": "first_match",
            "assignments": "simultaneous",
            "nullConditionPolicy": "false",
        },
        "machines": [
            {
                "id": "position",
                "initialState": "FLAT",
                "variables": {"entry_price": {"type": "number", "initial": None}},
                "stores": {"levels": {"type": "level_set", "maxItems": 5}},
                "transitions": [
                    {
                        "id": "enter",
                        "from": "FLAT",
                        "to": "LONG",
                        "when": "close > open",
                        "set": {"entry_price": "close"},
                    }
                ],
            }
        ],
        "exports": {"is_long": "machine.position.state == 'LONG'"},
    }


@pytest.mark.parametrize(
    ("mutate", "expected_path"),
    [
        (lambda config: config["machines"][0].update({"states": ["FLAT", "LONG"]}), "config.machines[0].states"),
        (
            lambda config: config["machines"][0]["transitions"][0].update(
                {"actions": [{"op": "emit_long_entry"}]}
            ),
            "config.machines[0].transitions[0].actions",
        ),
    ],
)
def test_state_machine_rejects_unknown_pseudo_dsl_fields(mutate, expected_path: str) -> None:
    config = _valid_config()
    mutate(config)

    with pytest.raises(StateMachineError) as exc_info:
        compile_state_machine_config(config)

    assert exc_info.value.code == "state_machine_unknown_field"
    assert exc_info.value.path == expected_path


def test_state_machine_rejects_bare_parameter_reference() -> None:
    config = _valid_config()
    config["parameters"] = {"threshold": 10}
    config["machines"][0]["transitions"][0]["when"] = "close > threshold"

    with pytest.raises(StateMachineError) as exc_info:
        compile_state_machine_config(config)

    assert exc_info.value.code == "state_machine_parameter_reference_invalid"
    assert exc_info.value.path == "config.machines[0].transitions[0].when"
    assert "parameters.threshold" in str(exc_info.value)


def test_state_machine_rejects_bare_machine_variable_export() -> None:
    config = _valid_config()
    config["exports"] = {"entry_price": "entry_price"}

    with pytest.raises(StateMachineError) as exc_info:
        compile_state_machine_config(config)

    assert exc_info.value.code == "state_machine_export_reference_invalid"
    assert exc_info.value.path == "config.exports.entry_price"
    assert "machine.<machineId>.variables" in str(exc_info.value)
