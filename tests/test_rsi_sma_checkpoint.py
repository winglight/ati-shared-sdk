"""Exact continuation against the pre-checkpoint canonical batch algorithms.

The two reference bodies below are frozen from SDK main ca4c3c0a99537d213a9cd213ed384cc9ec2b0176.
Do not replace them with calls to the implementation under test: both the batch
path and checkpoint path must retain the original floating-point semantics.
"""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from importlib import import_module
import json
import math
import random

import pytest

from ati_shared_sdk.common.strategy_semantics.indicators import rsi_series, sma_series
from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.strategy_semantics.indicator_kernels.base import KernelExecutionContext
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor
from ati_shared_sdk.common.workflow_runtime.computation_replay import supports_computation_replay


def _batch_sma_reference(values, period):
    period = max(int(period), 1)
    result = []
    for index in range(len(values)):
        window = values[max(0, index - period + 1) : index + 1]
        if len(window) < period or any(value is None for value in window):
            result.append(None)
        else:
            result.append(sum(float(value) for value in window) / period)
    return result


def _batch_rsi_reference(values, period):
    result = [None] * len(values)
    if period <= 0 or len(values) <= period:
        return result
    gains = []
    losses = []
    for previous, current in zip(values[:-1], values[1:], strict=False):
        if previous is None or current is None:
            gains.append(0.0)
            losses.append(0.0)
            continue
        delta = float(current) - float(previous)
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = sum(gains[:period]) / float(period)
    avg_loss = sum(losses[:period]) / float(period)
    result[period] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + (avg_gain / avg_loss)))
    for offset, (gain, loss) in enumerate(zip(gains[period:], losses[period:], strict=False), start=period + 1):
        avg_gain = ((avg_gain * (period - 1)) + gain) / float(period)
        avg_loss = ((avg_loss * (period - 1)) + loss) / float(period)
        result[offset] = 100.0 if avg_loss == 0 else 100.0 - (100.0 / (1.0 + (avg_gain / avg_loss)))
    return result


CASES = {
    "empty": [],
    "one": [12.0],
    "initial_null": [None, 5.0, 4.0, 6.0] * 12,
    "all_null": [None] * 48,
    "flat": [3.5] * 48,
    "increasing": [float(i) for i in range(48)],
    "decreasing": [float(-i) for i in range(48)],
    "null_boundaries": [None if i in {0, 1, 12, 13, 14, 15, 18, 19, 20, 21, 46, 47}
                        else 100.0 + math.sin(i) for i in range(48)],
    "cancellation": [1e16, 1.0, -1e16, 0.0, -0.0, math.nextafter(1.0, 0.0),
                     math.nextafter(1.0, 2.0), -1.0] * 6,
    "mixed_magnitudes": [1e140, -1e140, 1e-140, -1e-140, 0.0, 3.25, -6.5, None] * 6,
}
IMPLEMENTATIONS = [(rsi_series, _batch_rsi_reference), (sma_series, _batch_sma_reference)]


def _exact(actual, expected):
    """Compare exact float bits, including signed zero; no numerical tolerance."""
    assert [None if v is None else v.hex() for v in actual] == [
        None if v is None else v.hex() for v in expected
    ]


def _continued(function, values, period, endpoints):
    state = {}
    result = []
    start = 0
    for end in endpoints:
        result.extend(function(values[start:end], period, state=state))
        # Strict JSON round trips are also required during incomplete seeds.
        state = json.loads(json.dumps(state, allow_nan=False))
        before_empty = deepcopy(state)
        assert function([], period, state=state) == []
        assert state == before_empty
        if function is sma_series:
            assert len(state.get("tail", [])) <= max(int(period) - 1, 0)
        else:
            assert len(state.get("seed_gains", [])) < max(period, 1)
            assert len(state.get("seed_losses", [])) < max(period, 1)
        start = end
    assert start == len(values)
    return result


@pytest.mark.parametrize("function,reference", IMPLEMENTATIONS, ids=["rsi", "sma"])
@pytest.mark.parametrize("period", [1, 2, 3, 14, 20, 64])
@pytest.mark.parametrize("case", CASES)
def test_batch_and_every_two_page_split_exactly_match_frozen_reference(function, reference, period, case):
    values = CASES[case]
    expected = reference(values, period)
    _exact(function(values, period), expected)
    _exact(_continued(function, values, period, [len(values)]), expected)
    _exact(_continued(function, values, period, [0, *range(1, len(values) + 1)]), expected)
    for split in range(len(values) + 1):
        _exact(_continued(function, values, period, [split, len(values)]), expected)


@pytest.mark.parametrize("function,reference", IMPLEMENTATIONS, ids=["rsi", "sma"])
@pytest.mark.parametrize("length", [1, 14, 20, 101, 400])
def test_seed_and_recursion_keep_exact_arithmetic_across_random_pages(function, reference, length):
    rng = random.Random(90210 + length)
    values = [None if rng.randrange(9) == 0 else math.ldexp(rng.uniform(-1.0, 1.0), rng.randrange(-450, 450))
              for _ in range(length)]
    for period in [1, 3, 14, 20, 67]:
        ends = sorted({0, min(period - 1, length), min(period, length), min(period + 1, length),
                       length, *[rng.randrange(length + 1) for _ in range(25)]})
        expected = reference(values, period)
        _exact(function(values, period), expected)
        _exact(_continued(function, values, period, ends), expected)


@pytest.mark.parametrize("function,reference", IMPLEMENTATIONS, ids=["rsi", "sma"])
@pytest.mark.parametrize("period", [0, -1, -20])
def test_nonpositive_period_retains_existing_batch_behavior(function, reference, period):
    values = [None, 3.0, 2.0, 7.0]
    expected = reference(values, period)
    _exact(function(values, period), expected)
    _exact(_continued(function, values, period, [0, 1, 2, 4]), expected)


def test_initial_null_is_a_source_row_for_rsi_seed():
    state = {}
    assert rsi_series([], 2, state=state) == []
    assert state == {}
    assert rsi_series([None], 2, state=state) == [None]
    assert state["source_observed"] is True
    assert state["previous"] is None
    assert state["seed_gains"] == []
    assert rsi_series([10.0], 2, state=state) == [None]
    assert state["seed_gains"] == [0.0]
    assert rsi_series([9.0], 2, state=state) == [0.0]
    assert state["seed_gains"] == state["seed_losses"] == []
    assert rsi_series([None], 2, state=state) == [0.0]


def test_sma_null_remains_in_tail_until_original_window_ages_it_out():
    state = {}
    assert sma_series([1.0, None], 3, state=state) == [None, None]
    assert state["tail"] == [1.0, None]
    assert sma_series([3.0], 3, state=state) == [None]
    assert state["tail"] == [None, 3.0]
    assert sma_series([4.0], 3, state=state) == [None]
    assert sma_series([5.0], 3, state=state) == [4.0]


@pytest.mark.parametrize("function,reference", IMPLEMENTATIONS, ids=["rsi", "sma"])
def test_failed_canonical_call_does_not_advance_supplied_checkpoint(function, reference):
    state = {}
    function([1.0, 2.0], 3, state=state)
    previous = deepcopy(state)
    with pytest.raises((TypeError, ValueError)):
        function([3.0, object()], 3, state=state)
    assert state == previous
    _exact(function([3.0, 4.0, 5.0], 3, state=state), reference([1.0, 2.0, 3.0, 4.0, 5.0], 3)[2:])


@pytest.mark.parametrize("name,function,reference", [("rsi", rsi_series, _batch_rsi_reference),
                                                    ("sma", sma_series, _batch_sma_reference)])
def test_registered_kernel_continues_and_restores_json_with_bounded_state(name, function, reference):
    kernel = INDICATOR_REGISTRY.resolve(name, "1.0.0")
    period = 20
    values = [None if i % 37 == 0 else float((i * 7) % 31) for i in range(10000)]
    state = {}
    actual = []
    serialized_sizes = []
    for start in range(0, len(values), 13):
        chunk = values[start:start + 13]
        context = KernelExecutionContext(rows=[], variables={}, node_config={}, replay_state=state)
        actual.extend(kernel.compute(context, {"source": chunk}, {"length": period})["value"])
        encoded = json.dumps(state, allow_nan=False)
        serialized_sizes.append(len(encoded))
        state = json.loads(encoded)
        if name == "rsi":
            assert len(state["seed_gains"]) < period
            assert len(state["seed_losses"]) < period
            assert set(state) == {"source_observed", "previous", "seed_gains", "seed_losses", "avg_gain", "avg_loss"}
        else:
            assert len(state["tail"]) <= period - 1
            assert set(state) == {"tail"}
    _exact(actual, reference(values, period))
    assert max(serialized_sizes) < 1200
    if name == "rsi":
        assert state["seed_gains"] == state["seed_losses"] == []


def _config():
    return {"version": "indicator_pack.v2", "features": [
        {"type": "rsi", "params": {"length": 14}, "outputs": ["rsi14"]},
        {"type": "sma", "inputs": {"source": "volume"}, "params": {"length": 20}, "outputs": ["vol20"]}],
        "derivedFeatures": {"previousRsi": "rsi14[-1]", "previousVolume": "vol20[-2]"}}


@pytest.mark.parametrize("version", ["indicator_pack.v2", "indicator_pack.v3"])
def test_executor_native_replay_deduplicates_overlaps_and_preserves_every_row(monkeypatch, version):
    cfg = _config()
    if version.endswith("v3"):
        from ati_shared_sdk.common.workflow_runtime.computation_migrations import migrate_indicator_pack_v2_to_v3
        cfg = migrate_indicator_pack_v2_to_v3(cfg)
    plan = ComputationCompiler().compile(cfg)
    assert supports_computation_replay(plan)
    start_time = datetime(2026, 1, 2, tzinfo=UTC)
    data = []
    for i in range(83):
        stamp = start_time + timedelta(minutes=i + (2880 if i >= 39 else 0))
        data.append({"timestamp": stamp.isoformat(), "symbol": "TEST", "timeframe": "1m",
                     "open": 100.0, "high": 101.0, "low": 99.0,
                     "close": None if i in {0, 13, 14, 19, 20, 38, 39} else 100.0 + math.sin(i),
                     "volume": None if i in {0, 18, 19, 20, 38, 39} else float(i % 9)})
    variables = {"symbol": "TEST", "timeframe": "1m"}
    executor = ComputationExecutor()
    expected = executor.execute(plan, data, variables=variables, node_config=cfg).feature_rows
    _exact([row["rsi14"] for row in expected], _batch_rsi_reference([r["close"] for r in data], 14))
    _exact([row["vol20"] for row in expected], _batch_sma_reference([r["volume"] for r in data], 20))

    consumed = {"rsi": [], "sma": []}
    for name, function in [("rsi", rsi_series), ("sma", sma_series)]:
        module = import_module(f"ati_shared_sdk.common.strategy_semantics.indicator_kernels.{name}")

        def counted(values, period, *, state=None, _name=name, _function=function):
            consumed[_name].extend(values)
            return _function(values, period, state=state)

        monkeypatch.setattr(module, f"{name}_series", counted)

    state = {}
    actual = []
    boundaries = [0, 1, 13, 14, 15, 19, 20, 21, 38, 39, 40, 82, 83]
    for start, end in zip(boundaries, boundaries[1:]):
        result = executor.execute(plan, data[max(0, start - 7):end], variables=variables,
                                  node_config=cfg, replay_state=state)
        actual.extend(result.feature_rows[-(end - start):])
        # Kernel payloads are JSON-native; the enclosing executor also contains
        # timestamps/owner tuples encoded by the prepared-checkpoint protocol.
        state["kernels"] = json.loads(json.dumps(state["kernels"], allow_nan=False))
        assert len(state["previous_rows"]) <= 2
    assert tuple(actual) == expected
    assert consumed["rsi"] == [row["close"] for row in data]
    assert consumed["sma"] == [row["volume"] for row in data]
    assert state["count"] == len(data)


def test_new_native_kernels_do_not_weaken_other_support_proofs():
    cfg = _config()
    cfg["features"].append({"type": "wma", "params": {"length": 3}, "outputs": ["wma3"]})
    assert not supports_computation_replay(ComputationCompiler().compile(cfg))
    cfg = _config()
    cfg["features"][1]["inputs"] = {"source": "rsi14"}
    assert not supports_computation_replay(ComputationCompiler().compile(cfg))
    cfg = _config()
    cfg["derivedFeatures"]["futureValue"] = "close[1]"
    with pytest.raises(ValueError, match="causal literal offset"):
        ComputationCompiler().compile(cfg)
    cfg = _config()
    cfg["derivedFeatures"]["nonlocalMean"] = "rolling_mean(close, 100)"
    assert not supports_computation_replay(ComputationCompiler().compile(cfg))
