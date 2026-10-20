"""Native replay reuses the stateless decimal_scale kernel without rounding.

The exact decimal-string contract, including invalid input rejection, must be
identical to ordinary batch execution. No strategy-specific arithmetic lives here.
"""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json

import pytest

from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.computation_replay import supports_computation_replay
from ati_shared_sdk.common.workflow_runtime.feature_checkpoint_replay import (
    decode_replay_state,
    encode_replay_state,
)

VARIABLES = {"symbol": "TEST", "timeframe": "5m", "timezone": "America/New_York"}


def config(multiplier="100000000", source="close", version="indicator_pack.v3"):
    if version == "indicator_pack.v2":
        return {"version": version, "features": [{
            "id": "scale", "type": "decimal_scale", "inputs": {"source": source},
            "params": {"multiplierDecimal": multiplier}, "outputs": ["units"],
        }]}
    item = deepcopy(INDICATOR_REGISTRY.resolve("decimal_scale", "1.0.0").definition.default_instance())
    item.update(id="scale", outputs={"value": "units"})
    item["inputs"]["source"]["ref"] = f"bar.{source}"
    item["parameters"]["multiplierDecimal"] = multiplier
    return {"version": version, "computations": [item]}


def rows(values, source="close"):
    start = datetime(2023, 3, 17, 19, 55, tzinfo=UTC)
    return [{
        "timestamp": (start + timedelta(minutes=5 * i)).isoformat(),
        "open": 100, "high": 101, "low": 99, "close": 100, "volume": 10,
        source: value,
    } for i, value in enumerate(values)]


def execute(cfg, data, state=None):
    return ComputationExecutor().execute(
        ComputationCompiler().compile(cfg), data, variables=VARIABLES,
        node_config=cfg, replay_state=state,
    ).feature_rows


def restart(state):
    return decode_replay_state(json.loads(json.dumps(encode_replay_state(state), allow_nan=False)))


@pytest.mark.parametrize("version", ["indicator_pack.v2", "indicator_pack.v3"])
@pytest.mark.parametrize("source", ["open", "high", "low", "close", "volume"])
@pytest.mark.parametrize("multiplier", ["100000000", "0.43369", "-0.00001", "0"])
def test_every_split_and_json_restart_preserves_exact_decimal_strings(version, source, multiplier):
    cfg = config(multiplier, source, version)
    data = rows(["0.43369", "100.43369", "100.43368999", "100.43369001",
                 "0.00000001", "-0.00000001", "-0", "1.23456789", None, "invalid", True, 12], source)
    expected = execute(cfg, data)
    assert supports_computation_replay(ComputationCompiler().compile(cfg))
    for split in range(1, len(data)):
        state = {}
        actual = list(execute(cfg, data[:split], state))
        state = restart(state)
        # Page overlap is deliberately larger than the one-row retained suffix.
        continued = execute(cfg, data[max(0, split - 4):], state)
        actual.extend(continued[-(len(data) - split):])
        assert tuple(actual) == expected
        assert state["count"] == len(data)
        assert state["kernels"] == {"scale": {}}
        assert len(state["previous_rows"]) == len(state["previous_source_rows"]) == 1
        assert restart(state) == state


def test_scale_keeps_strict_equality_and_one_e_minus_eight_boundaries():
    cfg = config()
    data = rows(["100.43369", "0.43369", "100", "99.99999999", "100.00000001", "-0"])
    state = {}
    actual = []
    for row in data:
        actual.append(execute(cfg, [row], state)[-1]["units"])
        state = restart(state)
    assert actual == ["10043369000", "43369000", "10000000000", "9999999999", "10000000001", "0"]
    # Exact equality cannot spuriously activate a strict negative threshold.
    prior, dividend, equal, below, above = map(Decimal, actual[:5])
    assert equal - prior + dividend == 0
    assert not equal - prior + dividend < 0
    assert below - prior + dividend == -1
    assert above - prior + dividend == 1


def test_only_new_rows_reach_original_kernel_after_overlap_and_restart(monkeypatch):
    cfg = config()
    kernel = INDICATOR_REGISTRY.resolve("decimal_scale", "1.0.0")
    original = kernel.compute
    observed = []

    def compute(context, inputs, parameters):
        observed.append(list(inputs["source"]))
        return original(context, inputs, parameters)

    monkeypatch.setattr(kernel, "compute", compute)
    data = rows(["0.43369", "0.00000001", None, 100, 101])
    state = {}
    execute(cfg, data[:3], state)
    state = restart(state)
    execute(cfg, data[1:], state)
    assert observed == [[0.43369, 0.00000001, None], [100.0, 101.0]]
    before = deepcopy(state)
    for repeated in (data, data[-1:]):
        with pytest.raises(ValueError, match="computation_replay_page_not_advanced"):
            execute(cfg, repeated, state)
        assert state == before
    with pytest.raises(ValueError, match="computation_replay_source_order_invalid"):
        execute(cfg, [data[-1], data[-1]], state)
    assert state == before


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), "NaN", "Infinity"])
def test_nonfinite_source_rejection_matches_batch_after_valid_checkpoint(bad):
    cfg = config()
    data = rows([bad])
    with pytest.raises(RuntimeError, match="invalid decimal-string at row 0") as batch:
        execute(cfg, data)
    state = {}
    with pytest.raises(type(batch.value), match="invalid decimal-string at row 0") as replay:
        execute(cfg, data, state)
    assert str(replay.value) == str(batch.value)
    assert "count" not in state and "last_time" not in state
    # Rejection after a valid prefix does not commit a corrupt clock or kernel.
    prefixed = rows([1, bad])
    valid = {}
    execute(cfg, prefixed[:1], valid)
    before = restart(valid)
    with pytest.raises(type(batch.value), match="invalid decimal-string at row 0"):
        execute(cfg, prefixed[1:], valid)
    assert valid == before


@pytest.mark.parametrize("multiplier,error,match", [
    ("oops", ValueError, "multiplierDecimal must be a decimal string"),
    ("", ValueError, "multiplierDecimal must be a decimal string"),
    ("NaN", RuntimeError, "invalid decimal-string"),
    ("Infinity", RuntimeError, "invalid decimal-string"),
    ("-Infinity", RuntimeError, "invalid decimal-string"),
])
def test_invalid_multiplier_preserves_batch_failure(multiplier, error, match):
    cfg = config(multiplier)
    data = rows([1])
    with pytest.raises(error, match=match) as batch:
        execute(cfg, data)
    with pytest.raises(error, match=match) as replay:
        execute(cfg, data, {})
    assert str(replay.value) == str(batch.value)


@pytest.mark.parametrize("multiplier", [None, True, 10, [], {}])
def test_non_string_multiplier_remains_rejected_by_compiler(multiplier):
    with pytest.raises(ValueError, match="multiplierDecimal.*must be string"):
        ComputationCompiler().compile(config(multiplier))


def test_decimal_replay_retains_plan_and_source_identity_guards():
    cfg = config()
    data = rows([1, 2])
    state = {}
    execute(cfg, data[:1], state)
    before = restart(state)
    with pytest.raises(ValueError, match="computation_replay_plan_changed"):
        execute(config("10000000"), data[1:], state)
    with pytest.raises(ValueError, match="computation_replay_source_changed"):
        ComputationExecutor().execute(
            ComputationCompiler().compile(cfg), data[1:],
            variables={**VARIABLES, "symbol": "OTHER"}, node_config=cfg, replay_state=state,
        )
    assert state == before
