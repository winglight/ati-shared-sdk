import copy
import asyncio
import json
import math
from datetime import datetime, timedelta, timezone

import pytest

from ati_shared_sdk.common.strategy_semantics.indicator_kernels import INDICATOR_REGISTRY
from ati_shared_sdk.common.strategy_semantics.regime_indicators import REGIME_NAMES
from ati_shared_sdk.common.strategy_semantics.regime_research import compare_regime_filters, GROUPS
from ati_shared_sdk.common.strategy_semantics.regime_runtime import EXAMPLE_DATA_CONFIG, RegimeRuntime
from ati_shared_sdk.common.workflow_runtime.computation_compiler import ComputationCompiler
from ati_shared_sdk.common.workflow_runtime.computation_contracts import ComputationConfigError
from ati_shared_sdk.common.workflow_runtime.computation_executor import ComputationExecutor


def bars(count=150):
    start = datetime(2026, 1, 2, tzinfo=timezone.utc)
    result, price = [], 100.0
    for i in range(count):
        end = (start + timedelta(minutes=i + 1)).isoformat()
        price *= math.exp(0.001 * math.sin(i * 0.7) + 0.0002 * ((i % 5) - 2))
        result.append({"symbol": "TEST", "contract": "FIXTURE", "timeframe": "1m", "timestamp": end, "end": end, "availableAt": end,
                       "is_closed": True, "sessionId": "2026-01-02", "sequence": i, "close": price, "open": price, "high": price, "low": price, "volume": 1})
    return result


def config(delay=0):
    items = []
    for name in REGIME_NAMES:
        item = copy.deepcopy(INDICATOR_REGISTRY.resolve(name, "1.0.0").definition.default_instance())
        item["parameters"]["lagBars"] = delay
        items.append(item)
    return {"version": "indicator_pack.v3", "computations": items}


def execute(rows, cfg=None):
    cfg = cfg or config()
    plan = ComputationCompiler().compile(cfg)
    return ComputationExecutor().execute(plan, rows, variables={}, node_config=cfg)


def test_catalog_to_compiler_executor_evidence_export_and_shared_stream(monkeypatch):
    calls = []
    original = RegimeRuntime.run
    def counted(self, *args, **kwargs):
        calls.append(len(self.indicators))
        return original(self, *args, **kwargs)
    monkeypatch.setattr(RegimeRuntime, "run", counted)
    cfg = config()
    result = execute(bars(), cfg)
    assert calls == [3]
    assert result.required_history.bar_warmup == 121
    for item in cfg["computations"]:
        alias, evidence = item["outputs"]["value"], item["outputs"]["evidence"]
        assert all(row[alias] is None for row in result.feature_rows[:120])
        first = result.feature_rows[120]
        assert first[alias] is not None
        assert first[evidence]["status"] == "valid"
        assert first[evidence]["requiredN"] == 120
        assert first[evidence]["validN"] == 120
        assert first[evidence]["definitionVersion"] == item["implementation"]["name"]
        assert len(first[evidence]["parameterHash"]) == 64
        assert first[evidence]["sdkVersion"]
    assert json.loads(json.dumps(result.feature_rows, allow_nan=False))[120]["hurstDfa1Evidence"]["scaleCount"] == 4


def test_runtime_rejects_open_frame_despite_legacy_executor_normalization():
    rows = bars()
    rows[120]["is_closed"] = False
    result = execute(rows)
    assert result.feature_rows[120]["varianceRatio"] is None
    assert "bar_not_closed" in result.feature_rows[120]["varianceRatioEvidence"]["reasons"]
    assert result.feature_rows[120]["is_closed"] is False
    assert result.feature_rows[121]["varianceRatio"] is None


def test_delayed_actual_availability_survives_executor_and_export():
    rows = bars()
    for row in rows:
        row["decisionTime"] = "2026-01-02T04:00:00Z"
    rows[120]["availableAt"] = "2026-01-02T04:00:00+00:00"
    result = execute(rows)
    assert result.feature_rows[120]["availableAt"] == "2026-01-02T04:00:00+00:00"
    assert result.feature_rows[121]["availableAt"] == "2026-01-02T04:00:00+00:00"


def test_output_lag_and_prefix_invariance():
    cfg = config(2)
    short, full = execute(bars(135), cfg), execute(bars(150), cfg)
    assert short.feature_rows == full.feature_rows[:135]
    assert full.feature_rows[121]["varianceRatio"] is None
    assert full.feature_rows[122]["varianceRatio"] is not None
    assert full.required_history.bar_warmup == 123


def test_invalid_then_valid_then_gap_rewarmup_and_common_eligibility():
    rows = bars(270)
    rows[0]["close"] = 0
    rows[145]["close"] = 0
    result = execute(rows)
    fields = [item["outputs"]["evidence"] for item in config()["computations"]]
    comparison = compare_regime_filters(result.feature_rows, fields, {key: [True] * len(rows) for key in GROUPS})
    assert comparison["eligibleMask"][120] is False
    assert comparison["eligibleMask"][121] is True
    assert comparison["eligibleMask"][145] is False
    assert comparison["eligibleMask"][265] is False
    assert comparison["eligibleMask"][266] is True
    assert len(set(comparison["actualSignalCounts"].values())) == 1
    assert comparison["rawUnfilteredBaselineSignalCount"] == len(rows)
    assert comparison["exclusionsByReason"]["non_positive_price"] == 2


def test_same_indicator_multiple_parameters_keeps_unique_evidence():
    cfg = config()
    second = copy.deepcopy(cfg["computations"][0])
    second["id"] = "vr_four"
    second["parameters"].update(n=4, q=2)
    second["outputs"] = {"value": "vrFour", "evidence": "vrFourEvidence"}
    cfg["computations"].append(second)
    result = execute(bars(), cfg)
    assert result.feature_rows[4]["vrFour"] is not None
    assert result.feature_rows[4]["varianceRatio"] is None
    assert result.feature_rows[-1]["vrFourEvidence"]["parameterHash"] != result.feature_rows[-1]["varianceRatioEvidence"]["parameterHash"]


@pytest.mark.parametrize("field,value", [("n", True), ("n", 120.0), ("n", 10000), ("q", 120), ("unexpectedGapPolicy", "fill"), ("numericPolicy", "latest"), ("invented", 1)])
def test_bad_requests_fail_compile_with_path_and_code(field, value):
    cfg = config()
    cfg["computations"][0]["parameters"][field] = value
    with pytest.raises(ComputationConfigError) as exc:
        ComputationCompiler().compile(cfg)
    assert exc.value.path.startswith("computations[0]")
    assert exc.value.code


def test_unknown_algorithm_version_never_falls_back():
    cfg = config()
    cfg["computations"][0]["implementation"]["version"] = "999.0.0"
    with pytest.raises(ComputationConfigError, match="Unknown indicator"):
        ComputationCompiler().compile(cfg)


def test_safe_log_evidence_traverses_compiled_formula_path():
    cfg = {"version": "indicator_pack.v3", "computations": [{"id": "safe_log", "kind": "formula", "implementation": {"name": "feature_formula", "version": "2.0.0"}, "inputs": {}, "parameters": {"expression": "ln(bar.close)", "language": "feature_formula.v2"}, "condition": {"type": "always"}, "outputs": {"value": "logPrice"}}]}
    rows = bars(3)
    rows[1]["close"] = 0
    result = execute(rows, cfg)
    assert result.feature_rows[1]["logPrice"] is None
    assert result.feature_rows[1]["formulaEvidence"]["safe_log"]["reason"] == "domain_error"
    assert result.feature_rows[2]["logPrice"] == math.log(rows[2]["close"])


def test_late_available_features_never_enter_common_mask_early():
    rows = bars()
    rows[120]["availableAt"] = "2026-01-02T04:00:00Z"
    result = execute(rows)
    fields = [item["outputs"]["evidence"] for item in config()["computations"]]
    comparison = compare_regime_filters(result.feature_rows, fields, {key: [True] * len(rows) for key in GROUPS})
    assert not any(comparison["eligibleMask"])
    assert comparison["exclusionsByReason"]["not_yet_available"] == 1


def test_regime_warmup_cannot_pass_negated_filter_and_evidence_cannot_be_conditioned_away():
    cfg = config()
    cfg["computations"].append({"id": "negated", "kind": "formula", "implementation": {"name": "feature_formula", "version": "2.0.0"}, "inputs": {"vr": {"type": "series", "ref": "feature.varianceRatio"}}, "parameters": {"expression": "not(input.vr > 0)", "language": "feature_formula.v2"}, "condition": {"type": "always"}, "outputs": {"value": "negatedFilter"}})
    result = execute(bars(), cfg)
    assert all(row["negatedFilter"] is False for row in result.feature_rows[:120])
    cfg["computations"][0]["condition"] = {"type": "expression", "expression": "False", "onNull": "false"}
    with pytest.raises(ComputationConfigError) as exc:
        ComputationCompiler().compile(cfg)
    assert exc.value.code == "computation_condition_invalid"


@pytest.mark.parametrize("bad", [True, "100"])
def test_safe_log_compiled_path_does_not_coerce_input_types(bad):
    cfg = {"version": "indicator_pack.v2", "features": [], "derivedFeatures": {"lp": "ln(close)"}}
    rows = bars(1)
    rows[0]["close"] = bad
    with pytest.raises(ValueError, match="numeric"):
        execute(rows, cfg)


def test_lagged_formula_keeps_late_source_clock_transitively():
    rows = bars(12)
    for row in rows:
        row["decisionTime"] = "2026-01-02T04:00:00Z"
    rows[0]["availableAt"] = "2026-01-02T01:40:00Z"
    cfg = config()
    cfg["computations"] = cfg["computations"][:1]
    cfg["computations"][0]["parameters"].update(n=4, q=2)
    cfg["computations"].append({"id": "lagged", "kind": "formula", "implementation": {"name": "feature_formula", "version": "2.0.0"}, "inputs": {"vr": {"type": "series", "ref": "feature.varianceRatio"}}, "parameters": {"expression": "input.vr[-6]", "language": "feature_formula.v2"}, "condition": {"type": "always"}, "outputs": {"value": "oldVr"}})
    result = execute(rows, cfg)
    assert result.feature_rows[10]["oldVr"] is not None
    assert result.feature_rows[10]["availableAt"] == "2026-01-02T01:40:00+00:00"
    assert result.feature_rows[10]["formulaEvidence"]["lagged"]["availableAt"] == "2026-01-02T01:40:00Z"


def test_new_kernel_v2_is_rejected_before_evidence_can_be_omitted():
    cfg = {"version": "indicator_pack.v2", "features": [{"type": REGIME_NAMES[0], "params": {"n": 4, "q": 2, "dataConfig": EXAMPLE_DATA_CONFIG}, "outputs": ["vr"]}]}
    with pytest.raises(ComputationConfigError) as exc:
        ComputationCompiler().compile(cfg)
    assert exc.value.code == "computation_source_version_unsupported"


def test_null_decision_clock_cannot_disable_point_in_time_gate():
    rows = bars()
    for row in rows:
        row["availableAt"] = "2026-02-01T00:00:00Z"
        row["decisionTime"] = None
    result = execute(rows)
    assert all(row["varianceRatio"] is None for row in result.feature_rows)
    assert "invalid_timestamp" in result.feature_rows[-1]["varianceRatioEvidence"]["reasons"]


def test_causal_evidence_survives_separate_transform_node_boundary():
    rows = bars(12)
    for row in rows:
        row["decisionTime"] = "2026-01-02T04:00:00Z"
    rows[0]["availableAt"] = "2026-01-02T01:40:00Z"
    cfg = config()
    cfg["computations"] = cfg["computations"][:1]
    cfg["computations"][0]["parameters"].update(n=4, q=2)
    first = execute(rows, cfg)
    transform = {"version": "computation_transform.v1", "computations": [{"id": "cross_node", "kind": "formula", "implementation": {"name": "feature_formula", "version": "2.0.0"}, "inputs": {"vr": {"type": "series", "ref": "source.varianceRatio"}}, "parameters": {"expression": "input.vr[-6] * 1", "language": "feature_formula.v2"}, "condition": {"type": "always"}, "outputs": {"value": "crossNodeVr"}}]}
    second = execute(first.feature_rows, transform)
    assert second.feature_rows[10]["crossNodeVr"] is not None
    assert second.feature_rows[10]["availableAt"] == "2026-01-02T01:40:00+00:00"
    transform["computations"][0]["parameters"]["expression"] = "not(input.vr > 0)"
    third = execute(first.feature_rows, transform)
    assert all(row["crossNodeVr"] is False for row in third.feature_rows[:4])


def test_real_indicator_node_keeps_event_order_and_diagnoses_disorder():
    from ati_shared_sdk.common.workflow_runtime.builtin_nodes import FeatureIndicatorPackNode
    from ati_shared_sdk.common.workflow_runtime.node_framework import NodeContext
    from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
    rows = bars(145)
    rows[0], rows[120] = rows[120], rows[0]
    cfg = config()
    engine = StrategyStudioWorkflowEngine()
    node = FeatureIndicatorPackNode(lambda context, inputs: engine._run_framework_node("feature.indicator_pack", context, inputs))
    context = NodeContext(workflow_id="regime-order", workflow_version="1",run_id="test",node_id="regime",node_type="feature.indicator_pack",mode="research",config=cfg,runtime_inputs={},variables={"symbol":"TEST","timeframe":"1m"})
    output = asyncio.run(node.run(context, {"bars":rows}))
    actual = output["data"]["featureRows"]
    assert [row["timestamp"] for row in actual] == [row["timestamp"] for row in execute(rows,cfg).feature_rows]
    assert "out_of_order" in actual[1]["varianceRatioEvidence"]["reasons"]
    assert actual[120]["varianceRatio"] is None
