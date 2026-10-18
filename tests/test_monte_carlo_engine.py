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


def _simulation_input_set(*, comparisons: list[dict[str, object]] | None = None) -> MonteCarloInputSet:
    baseline_metrics = {
        "totalPnl": 11370.02,
        "sharpeRatio": 5.98,
        "profitFactor": 2.35,
        "expectancy": 23.30,
        "maxDrawdown": 325.72,
        "closedTrades": 488,
    }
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
            "simulationReport": {
                "signalDiagnostics": {
                    "baseline": {"tradeMetrics": baseline_metrics},
                    "candidateComparisons": comparisons or [],
                }
            },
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


def test_single_candidate_with_seven_percent_pnl_regression_does_not_pass() -> None:
    report = run_monte_carlo(
        analysis_id="mc_sim_regressive_candidate",
        input_set=_simulation_input_set(
            comparisons=[
                {
                    "experimentId": "tighter_ee",
                    "comparable": True,
                    "totalPnl": 10574.00,
                    "sharpeRatio": 5.90,
                    "profitFactor": 2.30,
                    "expectancy": 21.32,
                    "maxDrawdown": 330.0,
                    "closedTrades": 496,
                }
            ]
        ),
        config=MonteCarloAnalysisConfig(),
    )
    parameter = report.model_dump(mode="json", by_alias=True)["parameterFragility"]

    assert parameter["status"] == "stable_but_worse"
    assert parameter["evidenceStatus"] == "limited"
    assert parameter["performanceGateResults"][0]["regressedMetrics"] == ["totalPnl"]
    assert report.verdict == "failed"


def test_two_comparable_improving_candidates_can_pass_parameter_stability() -> None:
    candidates = [
        {
            "experimentId": candidate_id,
            "comparable": True,
            "totalPnl": total_pnl,
            "sharpeRatio": 6.35,
            "profitFactor": 2.50,
            "expectancy": 24.8,
            "maxDrawdown": 285.0,
            "closedTrades": 490,
        }
        for candidate_id, total_pnl in (("candidate_a", 12100.0), ("candidate_b", 11980.0))
    ]
    report = run_monte_carlo(
        analysis_id="mc_sim_improved_candidates",
        input_set=_simulation_input_set(comparisons=candidates),
        config=MonteCarloAnalysisConfig(),
    )
    parameter = report.model_dump(mode="json", by_alias=True)["parameterFragility"]

    assert parameter["status"] == "improved"
    assert parameter["evidenceStatus"] == "sufficient"
    assert report.verdict == "passed"

@pytest.mark.parametrize('bad', [None, {}, {'expected_slippage': 1, 'fill_prob_30s': 95, 'p_loss': .1},
    {'expected_slippage': float('nan'), 'fill_prob_30s': .95, 'p_loss': .1}])
def test_missing_or_invalid_execution_model_is_blocked_without_zero_probability(bad):
    payload = _simulation_input_set().model_dump(mode='python', by_alias=True)
    payload['orderEvents'][0]['assetSimulation'] = {'summary': bad}
    result = run_monte_carlo(analysis_id='missing-model', input_set=MonteCarloInputSet.model_validate(payload),
                            config=MonteCarloAnalysisConfig())
    assert result.verdict == 'blocked'
    assert result.compare_metrics['worstStressFillProbability'] is None
    assert result.executionStress['status'] == 'not_evaluated'
    assert result.sample_quality['missingSummaryCount'] + result.sample_quality['invalidSummaryCount'] == 1


def test_real_zero_stress_probability_is_preserved_and_default_probability_is_consistent():
    result = run_monte_carlo(analysis_id='default-probability', input_set=_simulation_input_set(),
        config=MonteCarloAnalysisConfig(stress={'slippageTicks': [0, 1, 2], 'commissionMultipliers': [1, 1.5, 2],
            'fillFailureRates': [0, .02, .05], 'latencySeconds': [0, 5, 30]}))
    assert result.compare_metrics['worstStressFillProbability'] == .8725
    zero = run_monte_carlo(analysis_id='zero-probability', input_set=_simulation_input_set(),
        config=MonteCarloAnalysisConfig(stress={'fillFailureRates': [1], 'latencySeconds': [0]}))
    assert zero.executionStress['worstScenario']['fillProbability'] == 0
    assert zero.compare_metrics['worstStressFillProbability'] == 0
