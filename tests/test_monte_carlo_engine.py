from __future__ import annotations

from ati_shared_sdk.common.monte_carlo import (
    MonteCarloAnalysisConfig,
    MonteCarloInputSet,
    run_monte_carlo,
)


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
