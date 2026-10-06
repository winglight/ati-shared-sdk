from copy import deepcopy

import pytest

from ati_shared_sdk.common.runtime_baseline import build_simulation_runtime_baseline_artifact


def test_simulation_baseline_uses_closed_trades_and_net_economics_not_signal_population():
    report = {
        "workflow": {"workflowId": "noise", "workflowVersion": 3},
        "window": {"startTime": "2025-04-01T13:30:00Z", "endTime": "2025-04-30T20:00:00Z"},
        "signalDiagnostics": {"metrics": {"signalCount": 5598, "avgSignalsPerDay": 254.4}},
        "orderDiagnostics": {"orderEvents": 18},
        "tradeDiagnostics": {"baseline": {"closedTrades": 6, "totalPnl": -7.44, "commission": 12}},
    }
    original = deepcopy(report)
    artifact = build_simulation_runtime_baseline_artifact(report, run_id="sim-test")
    assert artifact["baseline"] == {
        "tradeCount": 6, "totalPnl": -7.44, "netPnl": -7.44, "commission": 12,
        "signalCount": 5598, "signalFrequency": 254.4, "orderEvents": 18,
    }
    assert artifact["sourceType"] == "simulation"
    assert artifact["sourceId"] == "sim-test"
    assert artifact["workflowId"] == "noise"
    assert artifact["summary"]["tradeMetrics"] == report["tradeDiagnostics"]["baseline"]
    assert report == original


@pytest.mark.parametrize("diagnostics", [None, {}, {"baseline": {}}, {"baseline": {"closedTrades": None}},
                                          {"baseline": {"closedTrades": "unavailable"}}])
def test_absent_native_trade_count_is_not_invented_from_signals_or_samples(diagnostics):
    report = {"signalDiagnostics": {"metrics": {"signalCount": 123}},
              "tradeDiagnostics": diagnostics}
    artifact = build_simulation_runtime_baseline_artifact(report, run_id="sim-missing")
    assert artifact["baseline"]["signalCount"] == 123
    assert "tradeCount" not in artifact["baseline"]
    assert "netPnl" not in artifact["baseline"]
    assert "commission" not in artifact["baseline"]


def test_true_zero_closed_trades_and_zero_economics_are_retained():
    artifact = build_simulation_runtime_baseline_artifact({
        "signalDiagnostics": {"metrics": {"signalCount": 9000}},
        "tradeDiagnostics": {"baseline": {"closedTrades": 0, "totalPnl": 0, "commission": 0}},
    }, run_id="sim-zero")
    assert artifact["baseline"] == {
        "tradeCount": 0, "signalCount": 9000, "totalPnl": 0, "netPnl": 0, "commission": 0,
    }
