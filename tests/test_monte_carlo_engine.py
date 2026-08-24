from __future__ import annotations

import pytest

from ati_shared_sdk.common.monte_carlo import (
    MonteCarloAnalysisConfig,
    MonteCarloInputSet,
    run_monte_carlo,
)
from ati_shared_sdk.common.monte_carlo.engine import _quantity_candidates


def test_default_quantity_candidates_have_bounded_cost_for_share_quantities() -> None:
    candidates = _quantity_candidates(MonteCarloAnalysisConfig(), 100.0)

    assert candidates == [25.0, 50.0, 75.0, 100.0, 125.0, 150.0, 175.0, 200.0]
    assert _quantity_candidates(MonteCarloAnalysisConfig(), 1.0) == [1.0, 2.0]


def test_explicit_quantity_candidates_reject_unbounded_search_space() -> None:
    config = MonteCarloAnalysisConfig(positionSizing={"candidateQuantities": list(range(1, 66))})

    with pytest.raises(ValueError, match="at most 64"):
        _quantity_candidates(config, 1.0)


def _input_set() -> MonteCarloInputSet:
    pnls = [180, -90, 120, -70, 210, -130, 90, -40, 160, -80] * 3
    return MonteCarloInputSet.model_validate(
        {
            "sourceType": "backtest",
            "sourceRunId": "bt_1",
            "initialCash": 100_000,
            "currentQuantity": 1,
            "trades": [
                {"tradeId": f"trade_{index}", "pnl": pnl}
                for index, pnl in enumerate(pnls)
            ],
            "dailyPnl": [
                {"date": f"2026-01-{index + 1:02d}", "pnl": pnl}
                for index, pnl in enumerate([320, 180, -140, -90, 260, 210, -170, 150, 120, -60])
            ],
        }
    )


def test_pnl_percentile_uses_bootstrap_not_trade_reshuffle() -> None:
    report = run_monte_carlo(
        analysis_id="mc_1",
        input_set=_input_set(),
        config=MonteCarloAnalysisConfig(iterationCount=500, methods=["trade_bootstrap"]),
    )

    percentile = report.compare_metrics["originalPnlPercentile"]
    assert 0.2 < percentile < 0.8


def test_daily_block_bootstrap_preserves_daily_clusters() -> None:
    report = run_monte_carlo(
        analysis_id="mc_2",
        input_set=_input_set(),
        config=MonteCarloAnalysisConfig(
            iterationCount=500,
            methods=["trade_bootstrap", "daily_block_bootstrap"],
            constraints={"dailyBlockLength": 3},
        ),
    )
    payload = report.model_dump(mode="json", by_alias=True)
    regime = payload["marketRegimeStress"]

    assert regime["method"] == "circular_moving_block_bootstrap"
    assert regime["dayCount"] == 10
    assert regime["blockLength"] == 3
    assert len(regime["totalPnlCi"]) == 2
    assert 0 <= regime["lossProbability"] <= 1


def test_daily_block_bootstrap_obeys_methods_selection() -> None:
    report = run_monte_carlo(
        analysis_id="mc_3",
        input_set=_input_set(),
        config=MonteCarloAnalysisConfig(iterationCount=100, methods=["trade_bootstrap"]),
    )

    assert report.model_dump(mode="json", by_alias=True)["marketRegimeStress"]["status"] == "not_evaluated"


def test_report_uses_actual_gate_verdict_without_composite_reliability_score() -> None:
    report = run_monte_carlo(
        analysis_id="mc_gate",
        input_set=_input_set(),
        config=MonteCarloAnalysisConfig(
            iterationCount=500,
            methods=["trade_bootstrap", "daily_block_bootstrap"],
            stress={
                "slippageTicks": [0],
                "commissionMultipliers": [1],
                "fillFailureRates": [0],
                "latencySeconds": [0],
            },
        ),
    )
    payload = report.model_dump(mode="json", by_alias=True)

    assert "reliabilityScore" not in payload
    assert "reliabilityScore" not in payload["compareMetrics"]
    assert report.verdict in {"passed", "failed", "insufficient_evidence"}


def test_negative_expectancy_lower_bound_fails_even_when_drawdown_and_ruin_are_low() -> None:
    input_set = _input_set()
    for trade in input_set.trades:
        trade.pnl = -abs(trade.pnl)

    report = run_monte_carlo(
        analysis_id="mc_negative",
        input_set=input_set,
        config=MonteCarloAnalysisConfig(
            iterationCount=500,
            methods=["trade_bootstrap", "daily_block_bootstrap"],
        ),
    )

    assert report.verdict == "failed"
    assert report.compare_metrics["expectancyCiLow"] < 0


def _simulation_input_set() -> MonteCarloInputSet:
    return MonteCarloInputSet.model_validate(
        {
            "sourceType": "studio_simulation",
            "sourceRunId": "ssim_execution_gates",
            "orderEvents": [
                {
                    "status": "simulated",
                    "quantity": 1,
                    "commission": 1.24,
                    "assetSimulation": {
                        "summary": {
                            "expected_slippage": 1.0,
                            "fill_prob_30s": 0.95,
                            "p_loss": 0.11,
                        }
                    },
                }
                for _ in range(100)
            ],
        }
    )


def test_default_simulation_stress_does_not_fail_on_dimensionally_mixed_legacy_score() -> None:
    report = run_monte_carlo(
        analysis_id="mc_sim_default_gates",
        input_set=_simulation_input_set(),
        config=MonteCarloAnalysisConfig(),
    )
    execution = report.model_dump(mode="json", by_alias=True)["executionStress"]

    assert execution["worstScenario"]["stressCostScore"] > 4
    assert execution["legacyStressCostScore"]["status"] == "diagnostic_only"
    assert execution["status"] == "resilient"
    assert [item["status"] for item in execution["gateResults"]] == [
        "pass",
        "not_configured",
        "not_configured",
    ]


def test_simulation_stress_fails_only_an_explicit_cost_gate() -> None:
    report = run_monte_carlo(
        analysis_id="mc_sim_explicit_cost_gate",
        input_set=_simulation_input_set(),
        config=MonteCarloAnalysisConfig(
            constraints={"executionStress": {"maxExpectedSlippageTicks": 4.0}}
        ),
    )
    execution = report.model_dump(mode="json", by_alias=True)["executionStress"]

    assert execution["status"] == "fragile"
    assert next(
        item for item in execution["gateResults"] if item["gate"] == "maximum_expected_slippage"
    )["status"] == "fail"
    recommendation = next(
        item for item in report.recommendations if item["type"] == "execution_readiness"
    )
    assert recommendation["details"]["gateResults"] == execution["gateResults"]
