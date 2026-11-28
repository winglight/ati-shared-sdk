"""Compare Rust simulation stress with the frozen Python analysis and report schema."""

import argparse
import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path

from ati_shared_sdk.common.monte_carlo import MonteCarloAnalysisConfig, run_monte_carlo
from ati_shared_sdk.common.monte_carlo.schemas import MonteCarloInputSet
from ati_shared_sdk.common.rust_historical import run_simulation_stress
from compare import first_diff


CLOCK = datetime(2025, 3, 10, 17, 0, tzinfo=UTC)


def evidence():
    def row(identifier, clock, **payload):
        return {"id": identifier, "eventTime": clock, "payload": payload}

    orders = [row("order-1", "2025-03-09T22:05:00Z", status="simulated", quantity=1.0,
                  commission="1.22", assetSimulation={"summary": {"expected_slippage": 0.25,
                                                                     "fill_prob_30s": 0.90, "p_loss": 0.2}}),
              row("order-2", "2025-03-10T03:45:00Z", status="simulated", quantity=2.0,
                  assetSimulation={"summary": {"expected_slippage": 0.55, "fill_prob_30s": 0.96, "p_loss": 0.1},
                                   "diagnostics": {"estimated_commission": 2.44}})]
    signals = [row("signal-1", "2025-03-10T03:45:00Z"), row("signal-2", "2025-03-10T04:45:00Z"),
               row("signal-3", "2025-03-11T04:45:00Z")]
    risks = [row("risk-1", "2025-03-10T03:45:00Z", decision="allow"),
             row("risk-2", "2025-03-10T04:45:00Z", decision="degrade", symbol="MNQ", side="BUY", rule_id="risk:test"),
             row("risk-3", "2025-03-10T05:45:00Z", decision="allowed"),
             row("risk-4", "2025-03-11T12:45:00Z", decision="allowed"),
             row("risk-5", "2025-03-11T05:45:00Z", decision="ALLOWED"),
             row("risk-6", "2025-03-11T18:01:00Z", decision="block", symbol="MES", side="SELL", source="owner", ruleId="risk:account")]
    candidates = {"baseline": {"tradeMetrics": {"totalPnl": 100.0, "maxDrawdown": 10.0}},
                  "candidateComparisons": [{"experimentId": "A", "totalPnl": 108.0, "maxDrawdown": 8.0},
                                           {"experimentId": "B", "totalPnl": 101.0},
                                           {"experimentId": "C", "comparable": False, "totalPnl": -25.0}]}
    return orders, signals, risks, candidates


async def verify(binary):
    orders, signals, risks, candidates = evidence()
    inputs = dict(sourceType="studio_simulation", sourceRunId="local-frozen", workflowId="test", workflowVersion=3,
                  signalEvents=signals, riskEvents=risks)
    alternatives = [
        ("missing-orders", [], {}, {}),
        ("missing-preview", [{"status": "simulated"}], {}, {}),
        ("invalid-preview", [{"assetSimulation": {"summary": {"expected_slippage": True,
                                                                 "fill_prob_30s": 0.9, "p_loss": 0.1}}}], {}, {}),
        ("usable-no-candidates", orders, {}, {}),
        ("defaults-and-improvement", orders, candidates, {}),
        ("commission-and-fill-gates", orders, candidates, {"minFillProbability": 0.99, "maxCommissionIncreasePerOrder": 0.1}),
        ("performance-regression", orders, dict(candidates, candidateComparisons=[{"totalPnlRelativeDelta": -0.07}]), {}),
        ("runtime-rejects", orders + [{"status": "rejected_guard"}], candidates, {}),
    ]
    output = {}
    for name, rows, diagnostics, constraints in alternatives:
        data = MonteCarloInputSet(**inputs, orderEvents=rows, simulationReport={"signalDiagnostics": diagnostics})
        config = MonteCarloAnalysisConfig(seed=40, iterationCount=100, methods=["execution_stress"],
                                         constraints={"executionStress": constraints})
        python = run_monte_carlo(analysis_id=name, input_set=data, config=config, generated_at=CLOCK)
        rust = await run_simulation_stress(binary, name, data, config, generated_at=CLOCK)
        expected = python.model_dump(mode="json", by_alias=True)
        actual = rust.model_dump(mode="json", by_alias=True)
        if mismatch := first_diff(expected, actual):
            raise ValueError(f"{name}: {mismatch}")
        output[name] = {"verdict": rust.verdict, "scenarios": len(actual.get("executionStress", {}).get("scenarios", []))}
    print(json.dumps(output, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    asyncio.run(verify(parser.parse_args().binary.resolve()))


if __name__ == "__main__":
    main()
