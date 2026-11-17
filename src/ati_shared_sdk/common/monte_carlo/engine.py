"""Shared pure Monte Carlo analysis engine."""

from __future__ import annotations

import random
import json
import math
from contextlib import contextmanager, nullcontext
from collections.abc import Sequence
from datetime import UTC, datetime
from statistics import mean
from typing import Any
from zoneinfo import ZoneInfo

from .inputs import stable_input_hash
from .metrics import max_drawdown_pct_from_pnls, percentile_rank, profit_factor, quantile, sharpe_from_returns
from .recommendations import position_sizing_recommendation
from .schemas import MonteCarloAnalysisConfig, MonteCarloInputSet, MonteCarloReport
from .intraday_rows import intraday_trade_rows, intraday_partitions, fixed_clock, storage_clock
from ..prop_path_rows import normalized_path

ALGORITHM_VERSION = "mc.v6"
_MAX_EXPLICIT_QUANTITY_CANDIDATES = 64
_DEFAULT_QUANTITY_MULTIPLIERS = (0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0)


def run_monte_carlo(
    *,
    analysis_id: str,
    input_set: MonteCarloInputSet,
    config: MonteCarloAnalysisConfig,
    generated_at: datetime | None = None,
) -> MonteCarloReport:
    generated = generated_at or datetime.now(UTC)
    if input_set.source_type == "backtest_batch":
        return _run_backtest_batch_overfit(
            analysis_id=analysis_id,
            input_set=input_set,
            config=config,
            generated_at=generated,
        )
    if input_set.source_type in {"studio_simulation", "local_simulation"}:
        return _run_simulation_stress(
            analysis_id=analysis_id,
            input_set=input_set,
            config=config,
            generated_at=generated,
        )
    pnls = [float(trade.pnl) for trade in input_set.trades]
    trade_count = len(pnls)
    input_hash = stable_input_hash(input_set)
    if trade_count < 10:
        return MonteCarloReport(
            analysisId=analysis_id,
            source=_source(input_set, input_hash),
            config=_config(config),
            verdict="blocked",
            sampleQuality={
                "status": "insufficient_sample",
                "tradeCount": trade_count,
                "dailyReturnCount": len(input_set.daily_pnl),
                "warnings": ["Monte Carlo requires at least 10 completed trades."],
            },
            recommendations=[],
            compareMetrics={
                "status": "blocked",
                "analysisId": analysis_id,
                "sampleStatus": "insufficient_sample",
                "tradeCount": trade_count,
            },
            generatedAt=generated,
        )

    rng = random.Random(int(config.seed))
    iterations = int(config.iteration_count)
    initial_cash = max(float(input_set.initial_cash or 0.0), 1.0)
    observed_pnl = sum(pnls)
    observed_dd = max_drawdown_pct_from_pnls(pnls, initial_cash)

    shuffled_drawdowns: list[float] = []
    bootstrap_expectancy: list[float] = []
    bootstrap_sharpe: list[float] = []
    bootstrap_profit_factor: list[float] = []
    bootstrap_total_pnls: list[float] = []
    ruin_by_quantity: dict[float, float] = {}

    for _ in range(iterations):
        shuffled = list(pnls)
        rng.shuffle(shuffled)
        shuffled_drawdowns.append(max_drawdown_pct_from_pnls(shuffled, initial_cash))

        sample = [pnls[rng.randrange(trade_count)] for _ in range(trade_count)]
        bootstrap_total_pnls.append(sum(sample))
        bootstrap_expectancy.append(mean(sample))
        bootstrap_sharpe.append(sharpe_from_returns([item / initial_cash for item in sample]))
        bootstrap_profit_factor.append(profit_factor(sample))

    current_quantity = max(float(input_set.current_quantity or 1.0), 1e-9)
    quantity_candidates = _quantity_candidates(config, current_quantity)
    max_dd_limit = float(config.position_sizing.get("maxDrawdownPct") or config.constraints.get("maxP95DrawdownPct") or 0.2)
    ruin_equity_pct = float(config.position_sizing.get("ruinEquityPct") or 0.5)
    max_ruin_probability = float(config.constraints.get("maxRuinProbability") or 0.01)
    market_regime_stress = _daily_block_bootstrap(
        input_set=input_set,
        config=config,
        initial_cash=initial_cash,
    )

    for quantity in quantity_candidates:
        scale = quantity / current_quantity
        ruin_count = 0
        for _ in range(iterations):
            sample = [pnls[rng.randrange(trade_count)] * scale for _ in range(trade_count)]
            ending_equity = initial_cash + sum(sample)
            max_dd = max_drawdown_pct_from_pnls(sample, initial_cash)
            if ending_equity <= initial_cash * ruin_equity_pct or max_dd > max_dd_limit:
                ruin_count += 1
        ruin_by_quantity[quantity] = ruin_count / iterations

    current_ruin = ruin_by_quantity.get(current_quantity)
    if current_ruin is None:
        current_ruin = _nearest_quantity_value(ruin_by_quantity, current_quantity)
    acceptable = [
        quantity
        for quantity, probability in sorted(ruin_by_quantity.items())
        if probability <= max_ruin_probability
    ]
    recommended_quantity = max(acceptable) if acceptable else min(ruin_by_quantity, key=ruin_by_quantity.get)
    recommended_ruin = ruin_by_quantity.get(recommended_quantity, 1.0)

    p95_dd = quantile(shuffled_drawdowns, 0.95)
    expectancy_low = quantile(bootstrap_expectancy, 0.05)
    recommendations: list[dict[str, Any]] = []
    sizing = position_sizing_recommendation(
        current_quantity=current_quantity,
        recommended_quantity=recommended_quantity,
        current_ruin_probability=current_ruin,
        recommended_ruin_probability=recommended_ruin,
    )
    if sizing:
        recommendations.append(sizing)

    cost_stress = _cost_stress(input_set, config, pnls, initial_cash)
    verdict = _backtest_verdict(
        trade_count=trade_count,
        expectancy_low=expectancy_low,
        p95_drawdown=p95_dd,
        ruin_probability=current_ruin,
        cost_stress=cost_stress,
        market_regime_stress=market_regime_stress,
        config=config,
    )
    intraday_stop_rules = _intraday_stop_rules(input_set)
    if intraday_stop_rules.get("candidates"):
        recommendations.append(
            {
                "type": "risk_config",
                "severity": "medium",
                "title": "Review intraday stop rules from Monte Carlo replay",
                "recommendationType": "manual_review_patch",
                "details": {
                    "timezone": intraday_stop_rules.get("timezone"),
                    "candidates": intraday_stop_rules.get("candidates"),
                },
            }
        )
    compare_metrics = {
        "status": "completed",
        "analysisId": analysis_id,
        "verdict": verdict,
        "sampleStatus": "usable" if trade_count >= 30 else "small_sample",
        "tradeCount": trade_count,
        "originalPnlPercentile": percentile_rank(bootstrap_total_pnls, observed_pnl),
        "originalMaxDrawdownPercentile": percentile_rank(shuffled_drawdowns, observed_dd),
        "expectancyCiLow": expectancy_low,
        "expectancyCiHigh": quantile(bootstrap_expectancy, 0.95),
        "sharpeCiLow": quantile(bootstrap_sharpe, 0.05),
        "sharpeCiHigh": quantile(bootstrap_sharpe, 0.95),
        "profitFactorCiLow": quantile(bootstrap_profit_factor, 0.05),
        "profitFactorCiHigh": quantile(bootstrap_profit_factor, 0.95),
        "p50MaxDrawdownPct": quantile(shuffled_drawdowns, 0.5),
        "p90MaxDrawdownPct": quantile(shuffled_drawdowns, 0.9),
        "p95MaxDrawdownPct": p95_dd,
        "p99MaxDrawdownPct": quantile(shuffled_drawdowns, 0.99),
        "currentRuinProbability": current_ruin,
        "costStressBreakEvenSlippageTicks": cost_stress.get("breakEvenSlippageTicks"),
        "costStressWorstPnlPct": cost_stress.get("worstPnlPct"),
        "costStressStatus": cost_stress.get("status"),
        "marketRegimeStatus": market_regime_stress.get("status"),
        "overfitRisk": "unknown",
    }
    return MonteCarloReport(
        analysisId=analysis_id,
        source=_source(input_set, input_hash),
        config=_config(config),
        verdict=verdict,
        sampleQuality={
            "status": compare_metrics["sampleStatus"],
            "tradeCount": trade_count,
            "dailyReturnCount": len(input_set.daily_pnl),
            "warnings": [] if trade_count >= 30 else ["Small trade sample; treat confidence intervals as unstable."],
        },
        reliability={
            "expectancyCi": [compare_metrics["expectancyCiLow"], compare_metrics["expectancyCiHigh"]],
            "sharpeCi": [compare_metrics["sharpeCiLow"], compare_metrics["sharpeCiHigh"]],
            "profitFactorCi": [compare_metrics["profitFactorCiLow"], compare_metrics["profitFactorCiHigh"]],
            "originalPnlPercentile": compare_metrics["originalPnlPercentile"],
            "luckAssessment": _luck_assessment(float(compare_metrics["originalPnlPercentile"])),
        },
        drawdown={
            "originalMaxDrawdownPct": observed_dd,
            "originalMaxDrawdownPercentile": compare_metrics["originalMaxDrawdownPercentile"],
            "p50MaxDrawdownPct": compare_metrics["p50MaxDrawdownPct"],
            "p90MaxDrawdownPct": compare_metrics["p90MaxDrawdownPct"],
            "p95MaxDrawdownPct": compare_metrics["p95MaxDrawdownPct"],
            "p99MaxDrawdownPct": compare_metrics["p99MaxDrawdownPct"],
        },
        riskOfRuin={
            "currentQuantity": current_quantity,
            "currentRuinProbability": current_ruin,
            "recommendedQuantity": recommended_quantity,
            "recommendedRuinProbability": recommended_ruin,
            "quantityCandidates": [
                {"quantity": quantity, "ruinProbability": probability}
                for quantity, probability in sorted(ruin_by_quantity.items())
            ],
        },
        costStress=cost_stress,
        intradayStopRules=intraday_stop_rules,
        marketRegimeStress=market_regime_stress,
        overfit={"risk": "unknown", "reason": "Overfit analysis requires batch/window inputs."},
        recommendations=recommendations,
        compareMetrics=compare_metrics,
        generatedAt=generated,
    )


def _daily_block_bootstrap(
    *,
    input_set: MonteCarloInputSet,
    config: MonteCarloAnalysisConfig,
    initial_cash: float,
) -> dict[str, Any]:
    methods = {str(item) for item in config.methods}
    if methods and "daily_block_bootstrap" not in methods:
        return {
            "status": "not_evaluated",
            "reason": "daily_block_bootstrap was not selected in methods.",
        }
    daily_pnls: list[float] = []
    for row in input_set.daily_pnl:
        if not isinstance(row, dict):
            continue
        raw = row.get("pnl", row.get("value", row.get("dailyPnl")))
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value == value:
            daily_pnls.append(value)
    day_count = len(daily_pnls)
    if day_count < 5:
        return {
            "status": "insufficient_daily_sample",
            "dayCount": day_count,
            "warnings": ["Daily block bootstrap requires at least 5 daily PnL observations."],
        }
    iterations = int(config.iteration_count)
    requested_block = config.constraints.get("dailyBlockLength")
    try:
        block_length = int(requested_block)
    except (TypeError, ValueError):
        block_length = max(2, min(10, round(day_count**0.5)))
    block_length = max(2, min(block_length, day_count))
    rng = random.Random(int(config.seed) + 7919)
    totals: list[float] = []
    drawdowns: list[float] = []
    for _ in range(iterations):
        sampled: list[float] = []
        while len(sampled) < day_count:
            start = rng.randrange(day_count)
            sampled.extend(
                daily_pnls[(start + offset) % day_count]
                for offset in range(block_length)
            )
        sampled = sampled[:day_count]
        totals.append(sum(sampled))
        drawdowns.append(max_drawdown_pct_from_pnls(sampled, initial_cash))
    total_ci = [quantile(totals, 0.05), quantile(totals, 0.95)]
    p95_drawdown = quantile(drawdowns, 0.95)
    loss_probability = sum(1 for item in totals if item <= 0) / len(totals)
    max_dd_limit = float(config.constraints.get("maxP95DrawdownPct") or 0.2)
    fragile = total_ci[0] <= 0 or loss_probability > 0.25 or p95_drawdown > max_dd_limit
    return {
        "status": "fragile" if fragile else "resilient",
        "method": "circular_moving_block_bootstrap",
        "dayCount": day_count,
        "blockLength": block_length,
        "iterations": iterations,
        "observedTotalPnl": sum(daily_pnls),
        "totalPnlCi": total_ci,
        "lossProbability": loss_probability,
        "p95MaxDrawdownPct": p95_drawdown,
    }


def _source(input_set: MonteCarloInputSet, input_hash: str) -> dict[str, Any]:
    return {
        "type": input_set.source_type,
        "runId": input_set.source_run_id,
        "workflowId": input_set.workflow_id,
        "workflowVersion": input_set.workflow_version,
        "inputHash": input_hash,
    }


def _run_backtest_batch_overfit(
    *,
    analysis_id: str,
    input_set: MonteCarloInputSet,
    config: MonteCarloAnalysisConfig,
    generated_at: datetime,
) -> MonteCarloReport:
    input_hash = stable_input_hash(input_set)
    runs = [item for item in input_set.batch_runs if isinstance(item, dict)]
    if len(runs) < 2:
        return MonteCarloReport(
            analysisId=analysis_id,
            source=_source(input_set, input_hash),
            config=_config(config),
            verdict="blocked",
            sampleQuality={
                "status": "insufficient_batch",
                "runCount": len(runs),
                "warnings": ["Batch overfit analysis requires at least two completed backtest runs."],
            },
            recommendations=[],
            compareMetrics={"status": "blocked", "analysisId": analysis_id, "sampleStatus": "insufficient_batch", "runCount": len(runs)},
            generatedAt=generated_at,
        )

    ranked = sorted(runs, key=lambda item: _batch_metric(item, "annualizedReturn"), reverse=True)
    best = ranked[0]
    returns = [_batch_metric(item, "annualizedReturn") for item in runs]
    sharpes = [_batch_metric(item, "sharpeRatio") for item in runs]
    plateau = _batch_parameter_plateau(ranked)
    window = _batch_window_stability(runs)
    combined = _combined_deployment_evidence(input_set.metadata.get("componentEvidence") if isinstance(input_set.metadata, dict) else {})
    overfit_risk = _classify_overfit_risk(plateau, window, combined)
    if overfit_risk == "high":
        verdict = "failed"
    elif (
        len(runs) < 5
        or overfit_risk == "medium"
        or plateau.get("status") == "not_evaluated"
        or window.get("status") == "not_evaluated"
        or (combined.get("status") == "evaluated" and combined.get("verdict") != "passed")
    ):
        verdict = "insufficient_evidence"
    else:
        verdict = "passed"
    recommendations = []
    if overfit_risk in {"high", "medium"}:
        recommendations.append(
            {
                "type": "overfit_analysis",
                "severity": "high" if overfit_risk == "high" else "medium",
                "title": "Do not promote the single best parameter set without additional OOS evidence",
                "recommendationType": "next_experiment",
                "details": {"plateau": plateau, "window": window},
            }
        )
    if combined.get("status") != "not_evaluated" and combined.get("verdict") != "ready":
        recommendations.append(
            {
                "type": "deployment_readiness",
                "severity": "medium",
                "title": "Resolve weaker Backtest MC or Simulation MC evidence before live observation",
                "recommendationType": "next_experiment",
                "details": combined,
            }
        )
    compare_metrics = {
        "status": "completed",
        "analysisId": analysis_id,
        "verdict": verdict,
        "sampleStatus": "usable" if len(runs) >= 5 else "small_batch",
        "runCount": len(runs),
        "bestRunId": best.get("runId"),
        "bestAnnualizedReturn": _batch_metric(best, "annualizedReturn"),
        "medianAnnualizedReturn": quantile(returns, 0.5),
        "bestSharpeRatio": _batch_metric(best, "sharpeRatio"),
        "medianSharpeRatio": quantile(sharpes, 0.5),
        "overfitRisk": overfit_risk,
        "plateauStatus": plateau.get("status"),
        "windowStatus": window.get("status"),
        "combinedVerdict": combined.get("verdict"),
    }
    return MonteCarloReport(
        analysisId=analysis_id,
        source=_source(input_set, input_hash),
        config=_config(config),
        verdict=verdict,
        sampleQuality={
            "status": compare_metrics["sampleStatus"],
            "runCount": len(runs),
            "excludedRuns": input_set.metadata.get("excludedRuns", 0) if isinstance(input_set.metadata, dict) else 0,
            "warnings": [] if len(runs) >= 5 else ["Small batch; plateau and window checks are directional only."],
        },
        reliability={
            "bestRunId": best.get("runId"),
            "bestAnnualizedReturn": compare_metrics["bestAnnualizedReturn"],
            "medianAnnualizedReturn": compare_metrics["medianAnnualizedReturn"],
            "bestSharpeRatio": compare_metrics["bestSharpeRatio"],
            "medianSharpeRatio": compare_metrics["medianSharpeRatio"],
        },
        overfit={
            "risk": overfit_risk,
            "plateau": plateau,
            "window": window,
            "combinedEvidence": combined,
        },
        recommendations=recommendations,
        compareMetrics=compare_metrics,
        generatedAt=generated_at,
    )


def _batch_metric(run: dict[str, Any], key: str) -> float:
    metrics = run.get("metrics") if isinstance(run.get("metrics"), dict) else {}
    return _float(metrics.get(key), 0.0)


def _batch_parameter_key(run: dict[str, Any]) -> str:
    payload = {
        "parameters": run.get("parameters") or {},
        "exitEngine": run.get("exitEngine") or {},
        "symbols": run.get("symbols") or [],
        "timeframe": run.get("timeframe"),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _batch_parameter_plateau(ranked: list[dict[str, Any]]) -> dict[str, Any]:
    if len(ranked) < 3:
        return {"status": "not_evaluated", "reason": "At least three completed runs are required for a plateau check."}
    best = ranked[0]
    best_return = _batch_metric(best, "annualizedReturn")
    returns = [_batch_metric(item, "annualizedReturn") for item in ranked]
    median_return = quantile(returns, 0.5)
    top_threshold = best_return - max(abs(best_return) * 0.1, 0.01)
    near_best = [item for item in ranked if _batch_metric(item, "annualizedReturn") >= top_threshold]
    unique_params = len({_batch_parameter_key(item) for item in ranked})
    top_unique_params = len({_batch_parameter_key(item) for item in near_best})
    concentration = 1.0 - (len(near_best) / max(len(ranked), 1))
    gap_to_median = best_return - median_return
    fragile = unique_params > 1 and (len(near_best) <= 1 or gap_to_median > max(abs(median_return) * 1.5, 0.15))
    return {
        "status": "fragile" if fragile else "stable",
        "bestRunId": best.get("runId"),
        "bestAnnualizedReturn": best_return,
        "medianAnnualizedReturn": median_return,
        "nearBestRunCount": len(near_best),
        "runCount": len(ranked),
        "uniqueParameterCount": unique_params,
        "topUniqueParameterCount": top_unique_params,
        "concentration": round(concentration, 4),
        "gapToMedian": round(gap_to_median, 4),
    }


def _batch_window_stability(runs: list[dict[str, Any]]) -> dict[str, Any]:
    windowed = []
    for run in runs:
        window = run.get("window") if isinstance(run.get("window"), dict) else {}
        start = _parse_datetime(window.get("startTime"))
        if start is not None:
            windowed.append((start, run))
    if len(windowed) < 4:
        return {"status": "not_evaluated", "reason": "At least four windowed runs are required for rolling/OOS analysis."}
    ordered = [item[1] for item in sorted(windowed, key=lambda item: item[0])]
    midpoint = len(ordered) // 2
    train = ordered[:midpoint]
    oos = ordered[midpoint:]
    train_returns = [_batch_metric(item, "annualizedReturn") for item in train]
    oos_returns = [_batch_metric(item, "annualizedReturn") for item in oos]
    train_median = quantile(train_returns, 0.5)
    oos_median = quantile(oos_returns, 0.5)
    decay = train_median - oos_median
    fragile = train_median > 0 and oos_median < train_median * 0.5
    return {
        "status": "fragile" if fragile else "stable",
        "trainRunCount": len(train),
        "oosRunCount": len(oos),
        "trainMedianAnnualizedReturn": train_median,
        "oosMedianAnnualizedReturn": oos_median,
        "decay": round(decay, 4),
    }


def _combined_deployment_evidence(component_evidence: Any) -> dict[str, Any]:
    if not isinstance(component_evidence, dict):
        return {"status": "not_evaluated", "verdict": "unknown", "items": []}
    items: list[dict[str, Any]] = []
    for source, reports in (("backtest_mc", component_evidence.get("backtestMc")), ("simulation_mc", component_evidence.get("simulationMc"))):
        if not isinstance(reports, list):
            continue
        for report in reports:
            if not isinstance(report, dict):
                continue
            items.append(
                {
                    "source": source,
                    "sourceRunId": report.get("sourceRunId"),
                    "analysisId": report.get("analysisId"),
                    "verdict": report.get("verdict"),
                }
            )
    if not items:
        return {"status": "not_evaluated", "verdict": "unknown", "items": []}
    verdicts = {str(item.get("verdict") or "unknown") for item in items}
    if verdicts & {"failed", "not_ready", "blocked"}:
        verdict = "failed"
    elif verdicts & {"insufficient_evidence", "watch", "unknown"}:
        verdict = "insufficient_evidence"
    else:
        verdict = "passed"
    return {"status": "evaluated", "verdict": verdict, "items": items}


def _classify_overfit_risk(plateau: dict[str, Any], window: dict[str, Any], combined: dict[str, Any]) -> str:
    if plateau.get("status") == "fragile" and window.get("status") == "fragile":
        return "high"
    if plateau.get("status") == "fragile" or window.get("status") == "fragile" or combined.get("verdict") == "failed":
        return "medium"
    return "low"


def _run_simulation_stress(
    *,
    analysis_id: str,
    input_set: MonteCarloInputSet,
    config: MonteCarloAnalysisConfig,
    generated_at: datetime,
) -> MonteCarloReport:
    input_hash = stable_input_hash(input_set)
    order_events = [item for item in input_set.order_events if isinstance(item, dict)]
    risk_events = [item for item in input_set.risk_events if isinstance(item, dict)]
    signal_events = [item for item in input_set.signal_events if isinstance(item, dict)]
    if not order_events:
        return MonteCarloReport(
            analysisId=analysis_id,
            source=_source(input_set, input_hash),
            config=_config(config),
            verdict="blocked",
            sampleQuality={
                "status": "missing_order_events",
                "orderEventCount": 0,
                "riskEventCount": len(risk_events),
                "signalEventCount": len(signal_events),
                "warnings": ["Simulation Monte Carlo requires persisted order events from a completed simulation run."],
            },
            recommendations=[],
            compareMetrics={
                "status": "blocked",
                "analysisId": analysis_id,
                "sampleStatus": "missing_order_events",
                "orderEventCount": 0,
            },
            generatedAt=generated_at,
        )

    baseline = _simulation_order_baseline(order_events)
    if baseline["missingSummaryCount"] or baseline["invalidSummaryCount"] or not baseline["simulatedOrderEvents"]:
        return MonteCarloReport(analysisId=analysis_id, source=_source(input_set, input_hash),
            config=_config(config), verdict="blocked",
            sampleQuality={"status": "missing_or_invalid_execution_summaries",
                "orderEventCount": len(order_events), "validSummaryCount": baseline["simulatedOrderEvents"],
                "missingSummaryCount": baseline["missingSummaryCount"], "invalidSummaryCount": baseline["invalidSummaryCount"],
                "warnings": ["Native execution probabilities/slippage are missing or invalid; execution stress cannot be evaluated."]},
            reliability={"baseline": baseline}, executionStress={"status": "not_evaluated",
                "statusReason": "MissingExecutionModelEvidence", "scenarios": []},
            recommendations=[], compareMetrics={"status": "blocked", "analysisId": analysis_id,
                "sampleStatus": "missing_or_invalid_execution_summaries", "avgFillProbability": None,
                "worstStressFillProbability": None, "avgExpectedSlippage": None}, generatedAt=generated_at)
    execution_stress = _simulation_execution_stress(baseline, config)
    risk_rule_stress = _simulation_risk_rule_stress(risk_events)
    parameter_fragility = _simulation_parameter_fragility(
        input_set.simulation_report,
        signal_events=signal_events,
        risk_events=risk_events,
        order_events=order_events,
    )
    worst_scenario = execution_stress.get("worstScenario") if isinstance(execution_stress.get("worstScenario"), dict) else {}
    worst_fill = float(worst_scenario.get("fillProbability", baseline["avgFillProbability"]))
    worst_slippage = float(worst_scenario.get("expectedSlippage", baseline["avgExpectedSlippage"]))
    parameter_status = str(parameter_fragility.get("status") or "not_evaluated")
    evidence_status = str(parameter_fragility.get("evidenceStatus") or "limited")
    if execution_stress.get("status") == "fragile" or parameter_status in {"fragile", "stable_but_worse"}:
        verdict = "failed"
    elif parameter_status not in {"stable", "improved"} or evidence_status != "sufficient":
        verdict = "insufficient_evidence"
    else:
        verdict = "passed"
    recommendations: list[dict[str, Any]] = []
    if execution_stress.get("status") == "fragile":
        recommendations.append(
            {
                "type": "execution_readiness",
                "severity": "high",
                "title": "Resolve the failed execution gate before live observation",
                "details": {
                    "statusReason": execution_stress.get("statusReason"),
                    "gateResults": execution_stress.get("gateResults"),
                    "baselineFillProbability": baseline["avgFillProbability"],
                    "worstStressFillProbability": worst_fill,
                    "worstExpectedSlippage": worst_slippage,
                },
            }
        )
    if risk_rule_stress.get("candidates"):
        recommendations.append(
            {
                "type": "risk_config",
                "severity": "medium",
                "title": "Promote simulation-derived daily stop candidates into Risk configuration experiments",
                "details": {"candidates": risk_rule_stress.get("candidates")},
            }
        )
    if parameter_status in {"fragile", "stable_but_worse"}:
        recommendations.append(
            {
                "type": "parameter_fragility",
                "severity": "high" if parameter_status == "fragile" else "medium",
                "title": (
                    "Reject regressive candidates and revise the strategy before another validation run"
                    if parameter_status == "stable_but_worse"
                    else "Run narrower parameter candidates before continuing paper observation"
                ),
                "details": parameter_fragility,
            }
        )
    elif evidence_status != "sufficient":
        recommendations.append(
            {
                "type": "parameter_evidence",
                "severity": "medium",
                "title": "Run at least two comparable parameter candidates before passing stability",
                "details": parameter_fragility,
            }
        )

    compare_metrics = {
        "status": "completed",
        "analysisId": analysis_id,
        "verdict": verdict,
        "sampleStatus": "usable",
        "orderEventCount": baseline["orderEvents"],
        "simulatedOrderEventCount": baseline["simulatedOrderEvents"],
        "rejectedOrderEventCount": baseline["rejectedOrderEvents"],
        "avgFillProbability": baseline["avgFillProbability"],
        "avgExpectedSlippage": baseline["avgExpectedSlippage"],
        "avgPLoss": baseline["avgPLoss"],
        "worstStressFillProbability": worst_fill,
        "worstStressExpectedSlippage": worst_slippage,
        "executionFragility": execution_stress.get("status"),
        "parameterFragility": parameter_fragility.get("status"),
    }
    return MonteCarloReport(
        analysisId=analysis_id,
        source=_source(input_set, input_hash),
        config=_config(config),
        verdict=verdict,
        sampleQuality={
            "status": "usable",
            "orderEventCount": baseline["orderEvents"],
            "riskEventCount": len(risk_events),
            "signalEventCount": len(signal_events),
            "warnings": [] if baseline["simulatedOrderEvents"] else ["No asset-level simulated order summaries were available."],
        },
        reliability={
            "baseline": baseline,
            "worstScenario": worst_scenario,
        },
        executionStress=execution_stress,
        riskRuleStress=risk_rule_stress,
        parameterFragility=parameter_fragility,
        recommendations=recommendations,
        compareMetrics=compare_metrics,
        generatedAt=generated_at,
    )


def _simulation_order_baseline(order_events: list[dict[str, Any]]) -> dict[str, Any]:
    summaries: list[dict[str, Any]] = []
    rejected = 0
    total_quantity = 0.0
    commission_estimates: list[float] = []
    missing_summaries = invalid_summaries = 0
    for event in order_events:
        payload = _event_payload(event)
        if str(payload.get("status") or "").startswith("rejected"):
            rejected += 1
        total_quantity += max(_float(payload.get("quantity"), 0.0), 0.0)
        commission = payload.get("commission")
        if commission is None:
            commission = payload.get("estimatedCommission")
        if commission is None:
            asset_simulation = payload.get("assetSimulation")
            diagnostics = asset_simulation.get("diagnostics") if isinstance(asset_simulation, dict) else None
            if isinstance(diagnostics, dict):
                commission = diagnostics.get("commission") or diagnostics.get("estimated_commission")
        parsed_commission = _float(commission, 0.0)
        if parsed_commission > 0:
            commission_estimates.append(parsed_commission)
        asset_simulation = payload.get("assetSimulation")
        summary = asset_simulation.get("summary") if isinstance(asset_simulation, dict) else None
        if isinstance(summary, dict):
            values = [summary.get(key) for key in ("expected_slippage", "fill_prob_30s", "p_loss")]
            if (all(type(value) in {int, float} and math.isfinite(value) for value in values)
                    and values[0] >= 0 and 0 <= values[1] <= 1 and 0 <= values[2] <= 1):
                summaries.append(summary)
            else:
                invalid_summaries += 1
        elif not str(payload.get("status") or "").startswith("rejected"):
            missing_summaries += 1
    total_commission = sum(commission_estimates)
    if total_commission <= 0 and order_events:
        total_commission = len(order_events) * 1.0
    if not summaries:
        return {
            "orderEvents": len(order_events),
            "simulatedOrderEvents": 0,
            "missingSummaryCount": missing_summaries,
            "invalidSummaryCount": invalid_summaries,
            "rejectedOrderEvents": rejected,
            "avgExpectedSlippage": None,
            "avgFillProbability": None,
            "avgPLoss": None,
            "totalQuantity": total_quantity or float(len(order_events)),
            "estimatedCommission": round(total_commission, 4),
        }
    return {
        "orderEvents": len(order_events),
        "simulatedOrderEvents": len(summaries),
        "missingSummaryCount": missing_summaries,
        "invalidSummaryCount": invalid_summaries,
        "rejectedOrderEvents": rejected,
        "avgExpectedSlippage": round(mean(_float(summary.get("expected_slippage"), 0.0) for summary in summaries), 4),
        "avgFillProbability": round(mean(_float(summary.get("fill_prob_30s"), 0.0) for summary in summaries), 4),
        "avgPLoss": round(mean(_float(summary.get("p_loss"), 0.0) for summary in summaries), 4),
        "totalQuantity": total_quantity or float(len(order_events)),
        "estimatedCommission": round(total_commission, 4),
    }


def _simulation_execution_stress(baseline: dict[str, Any], config: MonteCarloAnalysisConfig) -> dict[str, Any]:
    stress = config.stress or {}
    constraints = config.constraints or {}
    execution_constraints = (
        constraints.get("executionStress")
        if isinstance(constraints.get("executionStress"), dict)
        else {}
    )
    slippage_ticks = _float_list(stress.get("slippageTicks"), [0.0, 1.0, 2.0, 4.0])
    fill_failure_rates = _float_list(stress.get("fillFailureRates"), [0.0, 0.02, 0.05])
    latency_seconds = _float_list(stress.get("latencySeconds"), [0.0, 5.0, 30.0])
    commission_multipliers = _float_list(stress.get("commissionMultipliers"), [1.0, 1.5, 2.0])
    order_count = int(baseline.get("orderEvents") or 0)
    avg_fill = float(baseline.get("avgFillProbability") or 0.0)
    avg_slippage = float(baseline.get("avgExpectedSlippage") or 0.0)
    estimated_commission = float(baseline.get("estimatedCommission") or 0.0)
    scenarios: list[dict[str, Any]] = []
    for slip in slippage_ticks:
        for failure_rate in fill_failure_rates:
            for latency in latency_seconds:
                for commission_multiplier in commission_multipliers:
                    fill_probability = max(0.0, min(1.0, avg_fill * (1.0 - failure_rate) - latency * 0.001))
                    expected_slippage = avg_slippage + slip + (latency / 30.0 * 0.25)
                    commission_extra = estimated_commission * max(commission_multiplier - 1.0, 0.0)
                    stress_cost_score = expected_slippage + commission_extra / max(order_count, 1)
                    scenarios.append(
                        {
                            "slippageTicks": slip,
                            "fillFailureRate": failure_rate,
                            "latencySeconds": latency,
                            "commissionMultiplier": commission_multiplier,
                            "commissionExtra": round(commission_extra, 4),
                            "fillProbability": round(fill_probability, 4),
                            "expectedSlippage": round(expected_slippage, 4),
                            "stressCostScore": round(stress_cost_score, 4),
                            "failureCountEstimate": int(round(order_count * (1.0 - fill_probability))),
                        }
                    )
    worst = min(
        scenarios,
        key=lambda item: (
            float(item["fillProbability"]),
            -float(item["expectedSlippage"]),
            -float(item.get("commissionExtra") or 0.0),
        ),
        default={},
    )
    min_fill_probability = _float(
        execution_constraints.get("minFillProbability"),
        0.65,
    )
    raw_max_slippage = execution_constraints.get("maxExpectedSlippageTicks")
    max_expected_slippage = (
        _float(raw_max_slippage, 0.0) if raw_max_slippage is not None else None
    )
    raw_max_commission = execution_constraints.get("maxCommissionIncreasePerOrder")
    max_commission_increase = (
        _float(raw_max_commission, 0.0) if raw_max_commission is not None else None
    )
    worst_fill_probability = _float(worst.get("fillProbability"), 0.0)
    worst_expected_slippage = _float(worst.get("expectedSlippage"), 0.0)
    worst_commission_per_order = _float(worst.get("commissionExtra"), 0.0) / max(
        order_count, 1
    )
    gate_results = [
        {
            "gate": "minimum_fill_probability",
            "configured": True,
            "value": round(worst_fill_probability, 4),
            "threshold": round(min_fill_probability, 4),
            "status": "pass" if worst_fill_probability >= min_fill_probability else "fail",
            "unit": "ratio",
        },
        {
            "gate": "maximum_expected_slippage",
            "configured": max_expected_slippage is not None,
            "value": round(worst_expected_slippage, 4),
            "threshold": round(max_expected_slippage, 4) if max_expected_slippage is not None else None,
            "status": (
                "pass"
                if max_expected_slippage is not None
                and worst_expected_slippage <= max_expected_slippage
                else "fail"
                if max_expected_slippage is not None
                else "not_configured"
            ),
            "unit": "ticks",
        },
        {
            "gate": "maximum_commission_increase_per_order",
            "configured": max_commission_increase is not None,
            "value": round(worst_commission_per_order, 4),
            "threshold": round(max_commission_increase, 4) if max_commission_increase is not None else None,
            "status": (
                "pass"
                if max_commission_increase is not None
                and worst_commission_per_order <= max_commission_increase
                else "fail"
                if max_commission_increase is not None
                else "not_configured"
            ),
            "unit": "currency_per_order",
        },
    ]
    failed_gates = [item for item in gate_results if item["status"] == "fail"]
    return {
        "status": "fragile" if failed_gates else "resilient",
        "statusReason": (
            "One or more configured execution gates failed."
            if failed_gates
            else "All configured execution gates passed; unconfigured cost dimensions remain informational."
        ),
        "gateResults": gate_results,
        "legacyStressCostScore": {
            "value": worst.get("stressCostScore") if worst else None,
            "status": "diagnostic_only",
            "reason": "This legacy composite mixes ticks and currency per order and is not an execution gate.",
        },
        "baseline": baseline,
        "worstScenario": worst,
        "scenarios": scenarios,
    }


def _simulation_risk_rule_stress(risk_events: list[dict[str, Any]]) -> dict[str, Any]:
    evaluated = []
    for event in risk_events:
        payload = _event_payload(event)
        decision = str(payload.get("decision") or event.get("decision") or "").lower()
        if decision:
            evaluated.append({"event": event, "payload": payload, "decision": decision})
    blocked = [item for item in evaluated if item["decision"] == "block"]
    degraded = [item for item in evaluated if item["decision"] == "degrade"]
    allowed = [item for item in evaluated if item["decision"] in {"allow", "allowed"}]
    stressed_events = [*blocked, *degraded]
    blocked_breakdown = _risk_event_breakdown(stressed_events)
    per_day: dict[str, int] = {}
    timezone = ZoneInfo("America/New_York")
    for item in evaluated:
        timestamp = _parse_datetime(item["event"].get("eventTime"))
        if timestamp is None:
            continue
        day = timestamp.astimezone(timezone).date().isoformat()
        per_day[day] = per_day.get(day, 0) + 1
    counts = [float(value) for value in per_day.values()]
    candidates: list[dict[str, Any]] = []
    if counts:
        candidates.append(
            {
                "rule": "maxTradesPerDay",
                "value": max(1, int(round(quantile(counts, 0.9)))),
                "basis": "P90 evaluated risk decisions per America/New_York trading day",
                "blockedEventTypes": blocked_breakdown,
                "sampleEventIds": _risk_event_ids(stressed_events),
            }
        )
    if blocked or degraded:
        candidates.append(
            {
                "rule": "haltAfterRiskBlocks",
                "value": max(1, int(round(quantile([float(len(blocked) + len(degraded))], 0.75)))),
                "basis": "Observed blocked/degraded risk decisions in the simulation run",
                "blockedEventTypes": blocked_breakdown,
                "sampleEventIds": _risk_event_ids(stressed_events),
            }
        )
    return {
        "status": "candidate_generated" if candidates else "observed",
        "evaluatedEvents": len(evaluated),
        "allowed": len(allowed),
        "degraded": len(degraded),
        "blocked": len(blocked),
        "blockedEventBreakdown": blocked_breakdown,
        "timezone": "America/New_York",
        "candidates": candidates,
    }


def _risk_event_breakdown(items: list[dict[str, Any]]) -> dict[str, Any]:
    by_source: dict[str, int] = {}
    by_rule: dict[str, int] = {}
    by_symbol: dict[str, int] = {}
    by_side: dict[str, int] = {}
    for item in items:
        event = item.get("event") if isinstance(item.get("event"), dict) else {}
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        source = str(payload.get("source") or payload.get("stage") or event.get("stageId") or "unknown")
        rule_id = str(payload.get("ruleId") or payload.get("rule_id") or payload.get("rule") or payload.get("reason") or "unknown")
        symbol = str(payload.get("symbol") or event.get("symbol") or "unknown")
        side = str(payload.get("side") or event.get("side") or "unknown")
        by_source[source] = by_source.get(source, 0) + 1
        by_rule[rule_id] = by_rule.get(rule_id, 0) + 1
        by_symbol[symbol] = by_symbol.get(symbol, 0) + 1
        by_side[side] = by_side.get(side, 0) + 1
    return {
        "bySource": by_source,
        "byRule": by_rule,
        "bySymbol": by_symbol,
        "bySide": by_side,
    }


def _risk_event_ids(items: list[dict[str, Any]], limit: int = 8) -> list[str]:
    output: list[str] = []
    for item in items[:limit]:
        event = item.get("event") if isinstance(item.get("event"), dict) else {}
        event_id = str(event.get("id") or "")
        if event_id:
            output.append(event_id)
    return output


def _simulation_parameter_fragility(
    report: dict[str, Any],
    *,
    signal_events: list[dict[str, Any]],
    risk_events: list[dict[str, Any]],
    order_events: list[dict[str, Any]],
) -> dict[str, Any]:
    diagnostics = report.get("signalDiagnostics") if isinstance(report, dict) else None
    comparisons = diagnostics.get("candidateComparisons") if isinstance(diagnostics, dict) else None
    event_metrics = _simulation_event_fragility_metrics(
        signal_events=signal_events,
        risk_events=risk_events,
        order_events=order_events,
    )
    if not isinstance(comparisons, list) or not comparisons:
        return {
            "status": "not_evaluated",
            "evidenceStatus": "missing",
            "reason": "No simulation candidate comparisons are available.",
            "eventMetrics": event_metrics,
        }
    max_signal_delta = 0.0
    max_slippage_delta = 0.0
    max_flip_delta = 0.0
    candidate_count = 0
    comparable_count = 0
    severe_regressions: list[dict[str, Any]] = []
    regressions: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []
    performance_results: list[dict[str, Any]] = []
    baseline = diagnostics.get("baseline") if isinstance(diagnostics, dict) else {}
    baseline_trades = baseline.get("tradeMetrics") if isinstance(baseline, dict) else {}
    thresholds = {
        "pnlRegression": -0.05,
        "sharpeRegression": -0.10,
        "profitFactorRegression": -0.10,
        "expectancyRegression": -0.10,
        "drawdownRegression": 0.20,
        "tradeCountRegression": -0.10,
        "severePnlRegression": -0.20,
        "severeQualityRegression": -0.20,
        "severeDrawdownRegression": 0.50,
        "severeTradeCountRegression": -0.25,
        "meaningfulImprovement": 0.05,
        "meaningfulDrawdownImprovement": -0.10,
        "minimumComparableCandidates": 2,
    }
    for item in comparisons:
        if not isinstance(item, dict):
            continue
        candidate_count += 1
        if item.get("comparable") is False:
            continue
        comparable_count += 1
        max_signal_delta = max(max_signal_delta, abs(_float(item.get("avgSignalsPerDayDelta"), 0.0)))
        max_slippage_delta = max(max_slippage_delta, abs(_float(item.get("avgExpectedSlippageDelta"), 0.0)))
        max_flip_delta = max(max_flip_delta, abs(_float(item.get("trendFlipRateDelta"), 0.0)))

        def relative(metric: str, explicit: str) -> float:
            if item.get(explicit) is not None:
                return _float(item.get(explicit), 0.0)
            baseline_value = _float(baseline_trades.get(metric), 0.0) if isinstance(baseline_trades, dict) else 0.0
            candidate_value = _float(item.get(metric), baseline_value)
            return (candidate_value - baseline_value) / max(abs(baseline_value), 1e-9)

        deltas = {
            "totalPnl": relative("totalPnl", "totalPnlRelativeDelta"),
            "sharpeRatio": relative("sharpeRatio", "sharpeRatioRelativeDelta"),
            "profitFactor": relative("profitFactor", "profitFactorRelativeDelta"),
            "expectancy": relative("expectancy", "expectancyRelativeDelta"),
            "maxDrawdown": relative("maxDrawdown", "maxDrawdownRelativeDelta"),
            "closedTrades": relative("closedTrades", "closedTradesRelativeDelta"),
        }
        severe_metrics = [
            name for name, value in deltas.items()
            if (
                (name == "totalPnl" and value < thresholds["severePnlRegression"])
                or (name in {"sharpeRatio", "profitFactor", "expectancy"} and value < thresholds["severeQualityRegression"])
                or (name == "maxDrawdown" and value > thresholds["severeDrawdownRegression"])
                or (name == "closedTrades" and value < thresholds["severeTradeCountRegression"])
            )
        ]
        regressed_metrics = [
            name for name, value in deltas.items()
            if (
                (name == "totalPnl" and value < thresholds["pnlRegression"])
                or (name == "sharpeRatio" and value < thresholds["sharpeRegression"])
                or (name == "profitFactor" and value < thresholds["profitFactorRegression"])
                or (name == "expectancy" and value < thresholds["expectancyRegression"])
                or (name == "maxDrawdown" and value > thresholds["drawdownRegression"])
                or (name == "closedTrades" and value < thresholds["tradeCountRegression"])
            )
        ]
        improved_metrics = [
            name for name, value in deltas.items()
            if (
                (name in {"totalPnl", "sharpeRatio", "profitFactor", "expectancy"} and value > thresholds["meaningfulImprovement"])
                or (name == "maxDrawdown" and value < thresholds["meaningfulDrawdownImprovement"])
            )
        ]
        result = {
            "experimentId": item.get("experimentId"),
            "label": item.get("label"),
            "relativeDeltas": {name: round(value, 6) for name, value in deltas.items()},
            "regressedMetrics": regressed_metrics,
            "improvedMetrics": improved_metrics,
            "outcome": "fragile" if severe_metrics else "worse" if regressed_metrics else "improved" if improved_metrics else "stable",
        }
        performance_results.append(result)
        if severe_metrics:
            severe_regressions.append(result)
        elif regressed_metrics:
            regressions.append(result)
        elif improved_metrics:
            improvements.append(result)

    operational_fragile = (
        max_signal_delta >= 3.0
        or max_slippage_delta >= 2.0
        or max_flip_delta >= 0.25
        or event_metrics.get("riskBlockRate", 0.0) >= 0.25
        or event_metrics.get("orderRejectRate", 0.0) >= 0.15
    )
    if comparable_count == 0:
        status = "not_evaluated"
    elif operational_fragile or severe_regressions:
        status = "fragile"
    elif regressions:
        status = "stable_but_worse"
    elif improvements:
        status = "improved"
    else:
        status = "stable"
    evidence_status = "sufficient" if comparable_count >= thresholds["minimumComparableCandidates"] else "limited"
    return {
        "status": status,
        "evidenceStatus": evidence_status,
        "candidateCount": candidate_count,
        "comparableCandidateCount": comparable_count,
        "maxAvgSignalsPerDayDelta": round(max_signal_delta, 4),
        "maxExpectedSlippageDelta": round(max_slippage_delta, 4),
        "maxTrendFlipRateDelta": round(max_flip_delta, 4),
        "performanceGateResults": performance_results,
        "thresholds": thresholds,
        "eventMetrics": event_metrics,
    }


def _simulation_event_fragility_metrics(
    *,
    signal_events: list[dict[str, Any]],
    risk_events: list[dict[str, Any]],
    order_events: list[dict[str, Any]],
) -> dict[str, Any]:
    risk_decisions = []
    for event in risk_events:
        payload = _event_payload(event)
        decision = str(payload.get("decision") or "").lower()
        if decision:
            risk_decisions.append(decision)
    order_rejected = 0
    for event in order_events:
        payload = _event_payload(event)
        if str(payload.get("status") or "").startswith("rejected"):
            order_rejected += 1
    signal_days = {
        str((_parse_datetime(event.get("eventTime")) or datetime.now(UTC)).date())
        for event in signal_events
    }
    risk_blocked = sum(1 for decision in risk_decisions if decision == "block")
    risk_degraded = sum(1 for decision in risk_decisions if decision == "degrade")
    return {
        "signalEventCount": len(signal_events),
        "signalDays": len(signal_days),
        "signalsPerDay": round(len(signal_events) / max(len(signal_days), 1), 4),
        "riskEventCount": len(risk_decisions),
        "riskBlockRate": round(risk_blocked / max(len(risk_decisions), 1), 4),
        "riskDegradeRate": round(risk_degraded / max(len(risk_decisions), 1), 4),
        "orderEventCount": len(order_events),
        "orderRejectRate": round(order_rejected / max(len(order_events), 1), 4),
    }


def _event_payload(event: dict[str, Any]) -> dict[str, Any]:
    payload = event.get("payload")
    return payload if isinstance(payload, dict) else event


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def _float(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed == parsed else default


def _config(config: MonteCarloAnalysisConfig) -> dict[str, Any]:
    return {
        "seed": config.seed,
        "iterationCount": config.iteration_count,
        "algorithmVersion": ALGORITHM_VERSION,
        "methods": list(config.methods),
    }


def _quantity_candidates(config: MonteCarloAnalysisConfig, current_quantity: float) -> list[float]:
    raw = config.position_sizing.get("candidateQuantities")
    values: list[float] = []
    if isinstance(raw, list):
        for item in raw:
            try:
                value = float(item)
            except (TypeError, ValueError):
                continue
            if value > 0:
                values.append(value)
        if len(set(values)) > _MAX_EXPLICIT_QUANTITY_CANDIDATES:
            raise ValueError(
                "positionSizing.candidateQuantities supports at most "
                f"{_MAX_EXPLICIT_QUANTITY_CANDIDATES} unique positive values"
            )
    if not values:
        # Enumerating every integer up to 2x quantity made the bootstrap cost
        # grow with the order unit. A 100-share backtest produced 200 separate
        # ruin simulations (and Topstep's 10k iterations could then run for
        # hours). Use a fixed proportional grid so the analysis cost is bounded
        # and equivalent positions expressed in shares/contracts cost the same.
        if current_quantity >= 1 and current_quantity.is_integer():
            values = [
                float(max(1, round(current_quantity * multiplier)))
                for multiplier in _DEFAULT_QUANTITY_MULTIPLIERS
            ]
        else:
            values = [
                max(current_quantity * multiplier, 1e-9)
                for multiplier in _DEFAULT_QUANTITY_MULTIPLIERS
            ]
    return sorted(set(values))


def _nearest_quantity_value(values: dict[float, float], quantity: float) -> float:
    if not values:
        return 1.0
    nearest = min(values, key=lambda item: abs(item - quantity))
    return values[nearest]


def _backtest_verdict(
    *,
    trade_count: int,
    expectancy_low: float,
    p95_drawdown: float,
    ruin_probability: float,
    cost_stress: dict[str, Any],
    market_regime_stress: dict[str, Any],
    config: MonteCarloAnalysisConfig,
) -> str:
    max_drawdown = float(config.constraints.get("maxP95DrawdownPct") or 0.25)
    max_ruin = float(config.constraints.get("maxRuinProbability") or 0.03)
    if (
        expectancy_low <= 0
        or p95_drawdown > max_drawdown
        or ruin_probability > max_ruin
        or cost_stress.get("status") == "sensitive"
        or market_regime_stress.get("status") == "fragile"
    ):
        return "failed"
    if trade_count < 30 or market_regime_stress.get("status") != "resilient":
        return "insufficient_evidence"
    return "passed"


def _luck_assessment(percentile: float) -> str:
    if percentile >= 0.9:
        return "strong_tailwind"
    if percentile >= 0.75:
        return "moderate_tailwind"
    if percentile <= 0.1:
        return "strong_headwind"
    if percentile <= 0.25:
        return "moderate_headwind"
    return "typical_path"


def _cost_stress(
    input_set: MonteCarloInputSet,
    config: MonteCarloAnalysisConfig,
    pnls: list[float],
    initial_cash: float,
) -> dict[str, Any]:
    stress = config.stress or {}
    slippage_ticks = _float_list(stress.get("slippageTicks"), [0.0, 1.0, 2.0])
    commission_multipliers = _float_list(stress.get("commissionMultipliers"), [1.0])
    fill_failure_rates = _float_list(stress.get("fillFailureRates"), [0.0])
    latency_seconds = _float_list(stress.get("latencySeconds"), [0.0])
    tick_value = max(float(input_set.tick_value or 1.0), 0.0)
    base_commission = max(float(input_set.commission or 0.0), 0.0)
    total_quantity = sum(max(float(trade.quantity or 0.0), 0.0) for trade in input_set.trades) or len(pnls)
    winning_pnl = sum(pnl for pnl in pnls if pnl > 0)
    baseline_pnl = sum(pnls)
    scenarios: list[dict[str, Any]] = []
    for slip in slippage_ticks:
        for multiplier in commission_multipliers:
            for failure_rate in fill_failure_rates:
                for latency in latency_seconds:
                    slippage_cost = slip * tick_value * total_quantity
                    latency_cost = (latency / 30.0) * 0.25 * tick_value * total_quantity
                    commission_extra = base_commission * max(multiplier - 1.0, 0.0)
                    failed_pnl = winning_pnl * max(failure_rate, 0.0)
                    stress_cost = slippage_cost + latency_cost + commission_extra + failed_pnl
                    stressed_pnl = baseline_pnl - stress_cost
                    scenarios.append(
                        {
                            "slippageTicks": slip,
                            "commissionMultiplier": multiplier,
                            "fillFailureRate": failure_rate,
                            "latencySeconds": latency,
                            "slippageCost": slippage_cost,
                            "latencyCost": latency_cost,
                            "commissionExtra": commission_extra,
                            "failedWinningPnl": failed_pnl,
                            "stressCost": stress_cost,
                            "totalPnl": stressed_pnl,
                            "totalPnlPct": stressed_pnl / initial_cash if initial_cash > 0 else 0.0,
                            "pnlImpact": stressed_pnl - baseline_pnl,
                            "pnlImpactPct": (stressed_pnl - baseline_pnl) / initial_cash if initial_cash > 0 else 0.0,
                        }
                    )
    worst = min(scenarios, key=lambda item: float(item["totalPnl"]), default={})
    break_even = None
    zero_failure_base_commission = [
        item
        for item in scenarios
        if float(item.get("fillFailureRate") or 0.0) == 0.0
        and float(item.get("commissionMultiplier") or 1.0) == 1.0
        and float(item.get("latencySeconds") or 0.0) == 0.0
    ]
    for scenario in sorted(zero_failure_base_commission, key=lambda item: float(item["slippageTicks"])):
        if float(scenario["totalPnl"]) <= 0:
            break_even = scenario["slippageTicks"]
            break
    return {
        "status": "sensitive" if worst and float(worst.get("totalPnlPct") or 0.0) < 0 else "resilient",
        "baselinePnl": baseline_pnl,
        "breakEvenSlippageTicks": break_even,
        "worstPnlPct": worst.get("totalPnlPct") if worst else None,
        "worstScenario": worst,
        "scenarios": scenarios,
    }


def _float_list(value: Any, default: list[float]) -> list[float]:
    if not isinstance(value, list):
        return default
    output: list[float] = []
    for item in value:
        try:
            parsed = float(item)
        except (TypeError, ValueError):
            continue
        if parsed >= 0:
            output.append(parsed)
    return output or default


def _intraday_stop_rules(input_set: MonteCarloInputSet) -> dict[str, Any]:
    count = len(input_set.trades) if all(
        fixed_clock(trade.exit_time or trade.entry_time) for trade in input_set.trades
    ) else 0
    with intraday_trade_rows(count) as timestamped_trades:
        return _intraday_stop_rules_with_rows(input_set, timestamped_trades)


def _intraday_stop_rules_with_rows(input_set, timestamped_trades):
    timezone = ZoneInfo("America/New_York")
    daily: dict[str, dict[str, Any]] = {}
    for trade in input_set.trades:
        timestamp = trade.exit_time or trade.entry_time
        if timestamp is None:
            continue
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        timestamp = storage_clock(timestamp)
        day = timestamp.astimezone(timezone).date().isoformat()
        timestamped_trades.append(
            {
                "tradeId": trade.trade_id,
                "timestamp": timestamp,
                "day": day,
                "pnl": float(trade.pnl),
            }
        )
        bucket = daily.setdefault(
            day,
            {
                "pnl": 0.0,
                "trades": 0,
                "maxLossStreak": 0,
                "currentLossStreak": 0,
                "tailLoss": 0.0,
            },
        )
        pnl = float(trade.pnl)
        bucket["pnl"] += pnl
        bucket["trades"] += 1
        if pnl < 0:
            bucket["tailLoss"] += abs(pnl)
        if pnl < 0:
            bucket["currentLossStreak"] += 1
            bucket["maxLossStreak"] = max(bucket["maxLossStreak"], bucket["currentLossStreak"])
        else:
            bucket["currentLossStreak"] = 0
    if not daily:
        return {"status": "blocked", "reason": "No timestamped trades are available for intraday stop rule synthesis."}
    losing_days = [abs(float(item["pnl"])) for item in daily.values() if float(item["pnl"]) < 0]
    trade_counts = [float(item["trades"]) for item in daily.values()]
    loss_streaks = [float(item["maxLossStreak"]) for item in daily.values()]
    candidates: list[dict[str, Any]] = []
    # Small/custom-clock fallbacks keep their original per-candidate traversal.
    shared = nullcontext(None) if type(timestamped_trades) is list else _intraday_replay(timestamped_trades)
    with shared as prepared:
        if losing_days:
            candidates.append(_evaluate_intraday_stop_rule(timestamped_trades, "maxDailyLossAmount", round(quantile(losing_days, 0.75), 2), prepared=prepared))
        if loss_streaks and max(loss_streaks) > 0:
            candidates.append(_evaluate_intraday_stop_rule(timestamped_trades, "maxConsecutiveLosses", max(1, int(round(quantile(loss_streaks, 0.75)))), prepared=prepared))
        if trade_counts:
            candidates.append(_evaluate_intraday_stop_rule(timestamped_trades, "maxTradesPerDay", max(1, int(round(quantile(trade_counts, 0.9)))), prepared=prepared))
    daily_summaries = [
        {
            "day": day,
            "pnl": round(float(item["pnl"]), 2),
            "trades": int(item["trades"]),
            "maxLossStreak": int(item["maxLossStreak"]),
            "tailLoss": round(float(item["tailLoss"]), 2),
        }
        for day, item in sorted(daily.items())
    ]
    return {
        "status": "candidate_generated" if candidates else "insufficient_signal",
        "timezone": "America/New_York",
        "dayCount": len(daily),
        "daily": daily_summaries,
        "candidates": candidates,
    }


@contextmanager
def _intraday_replay(trades):
    # Preserve input-order floating sums before chronological replay, including
    # the original stable ordering of equal timestamps and custom tz/fold cases.
    original_total = sum(float(item["pnl"]) for item in trades)
    original_daily_tail_loss = _daily_tail_loss(trades)
    with normalized_path(trades, lambda rows: sorted(rows, key=lambda item: item["timestamp"])) as ordered:
        yield ordered, original_total, original_daily_tail_loss


def _evaluate_intraday_stop_rule(
    trades: Sequence[dict[str, Any]],
    rule: str,
    value: float | int,
    *,
    prepared=None,
) -> dict[str, Any]:
    if prepared is None:
        with _intraday_replay(trades) as prepared:
            return _evaluate_intraday_stop_rule(trades, rule, value, prepared=prepared)
    ordered, original_total, original_daily_tail_loss = prepared
    with intraday_partitions(ordered) as (indexed, allowed, blocked):
        return _evaluate_intraday_stop_rule_with_rows(
            indexed, rule, value, original_total, original_daily_tail_loss, allowed, blocked
        )


def _evaluate_intraday_stop_rule_with_rows(
    ordered, rule, value, original_total, original_daily_tail_loss, allowed, blocked
):
    basis_by_rule = {
        "maxDailyLossAmount": "P75 absolute losing-day PnL in America/New_York trading days",
        "maxConsecutiveLosses": "P75 daily max consecutive losing trades",
        "maxTradesPerDay": "P90 daily trade count",
    }
    path_by_rule = {
        "maxDailyLossAmount": "runtimeSpecs.riskSpec.rules.account[daily_max_loss].params.maxDailyLoss",
        "maxConsecutiveLosses": "runtimeSpecs.riskSpec.rules.preEntry[loss_streak_gate].params.maxConsecutiveLosses",
        "maxTradesPerDay": "runtimeSpecs.riskSpec.rules.preEntry[daily_trade_limit].params.maxTradesPerDay",
    }
    trigger_count = 0
    state: dict[str, dict[str, Any]] = {}
    for ordinal, trade in ordered:
        day = str(trade["day"])
        bucket = state.setdefault(day, {"pnl": 0.0, "trades": 0, "lossStreak": 0, "halted": False})
        should_block = bool(bucket["halted"])
        if not should_block and rule == "maxTradesPerDay" and int(bucket["trades"]) >= int(value):
            should_block = True
        if should_block:
            blocked.keep(ordinal, trade)
            continue
        allowed.keep(ordinal, trade)
        pnl = float(trade["pnl"])
        bucket["pnl"] += pnl
        bucket["trades"] += 1
        if pnl < 0:
            bucket["lossStreak"] += 1
        else:
            bucket["lossStreak"] = 0
        triggered = False
        if rule == "maxDailyLossAmount" and float(bucket["pnl"]) <= -abs(float(value)):
            triggered = True
        elif rule == "maxConsecutiveLosses" and int(bucket["lossStreak"]) >= int(value):
            triggered = True
        if triggered and not bucket["halted"]:
            bucket["halted"] = True
            trigger_count += 1
    if rule == "maxTradesPerDay":
        trigger_count = len({str(item["day"]) for item in blocked})
    allowed_total = sum(float(item["pnl"]) for item in allowed)
    blocked_pnl = sum(float(item["pnl"]) for item in blocked)
    stressed_tail_loss = _daily_tail_loss(allowed)
    return {
        "rule": rule,
        "value": value,
        "basis": basis_by_rule.get(rule, "Monte Carlo intraday replay candidate"),
        "recommendationType": "next_experiment",
        "triggerCount": trigger_count,
        "blockedTradeCount": len(blocked),
        "blockedPnl": round(blocked_pnl, 2),
        "pnlImpact": round(allowed_total - original_total, 2),
        "tailLossImprovement": round(original_daily_tail_loss - stressed_tail_loss, 2),
        "originalTailLoss": round(original_daily_tail_loss, 2),
        "stressedTailLoss": round(stressed_tail_loss, 2),
        "patch": {
            "mode": "manual_review",
            "targetPath": path_by_rule.get(rule),
            "operation": "set",
            "value": value,
        },
    }


def _daily_tail_loss(trades: Sequence[dict[str, Any]]) -> float:
    daily: dict[str, float] = {}
    for trade in trades:
        pnl = float(trade["pnl"])
        if pnl < 0:
            daily[str(trade["day"])] = daily.get(str(trade["day"]), 0.0) + abs(pnl)
    return sum(daily.values())
