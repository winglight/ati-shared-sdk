mod batch;
mod decision;
mod intraday;
mod mean;
mod paths;
mod presentation;
mod program;
pub(crate) mod random;

use std::io::{Read, Write};

use serde::Deserialize;
use serde_json::{Value, json};

use crate::{Result, invalid, json_line};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct Trade {
    pub(crate) quantity: f64,
    pub(crate) pnl: f64,
    pub(crate) entry_time: Option<String>,
    pub(crate) exit_time: Option<String>,
    pub(crate) new_york_day: Option<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Input {
    analysis_id: String,
    generated_at: String,
    source: Value,
    // The transport keeps the JSON-compatible seed alongside its exact integer spelling.
    seed: i128,
    report_seed: Value,
    iteration_count: usize,
    methods: Vec<String>,
    constraints: Value,
    stress: Value,
    sizing: Value,
    initial_cash: f64,
    current_quantity: f64,
    commission: f64,
    tick_value: f64,
    trades: Vec<Trade>,
    daily_pnl: Vec<Value>,
    #[serde(default)]
    equity_curve: Vec<Value>,
    backtest_report: Option<Value>,
    profile: Option<String>,
    profile_snapshot: Option<Value>,
    #[serde(default)]
    batch_runs: Vec<Value>,
    #[serde(default)]
    batch_metadata: Value,
    batch_id: Option<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct InlineConfig {
    analysis_id: String,
    seed: i128,
    report_seed: Value,
    iteration_count: usize,
    methods: Vec<String>,
    constraints: Value,
    stress: Value,
    sizing: Value,
    profile: String,
    profile_snapshot: Option<Value>,
}

pub(crate) struct Baseline {
    pub(crate) report: Value,
    pub(crate) initial_cash: f64,
    pub(crate) current_quantity: f64,
    pub(crate) commission: f64,
    pub(crate) tick_value: f64,
    pub(crate) trades: Vec<Trade>,
    pub(crate) daily_pnl: Vec<Value>,
    pub(crate) equity_curve: Vec<Value>,
}

pub(crate) fn number(value: &Value) -> Option<f64> {
    value.as_f64().or_else(|| value.as_str().and_then(|text| text.trim().parse().ok()))
        .or_else(|| value.as_bool().map(|value| f64::from(u8::from(value)))).filter(|value| value.is_finite())
}

fn positive_or(value: &Value, fallback: f64) -> f64 {
    number(value).filter(|number| *number != 0.0).unwrap_or(fallback)
}

fn grid(value: &Value, defaults: &[f64]) -> Vec<f64> {
    let supplied: Vec<f64> = value.as_array().into_iter().flatten().filter_map(number).filter(|value| *value >= 0.0).collect();
    if supplied.is_empty() { defaults.to_vec() } else { supplied }
}

fn cost_stress(input: &Input, pnls: &[f64], cash: f64) -> Value {
    let slips = grid(&input.stress["slippageTicks"], &[0.0, 1.0, 2.0]);
    let commissions = grid(&input.stress["commissionMultipliers"], &[1.0]);
    let failures = grid(&input.stress["fillFailureRates"], &[0.0]);
    let delays = grid(&input.stress["latencySeconds"], &[0.0]);
    let tick = if input.tick_value == 0.0 { 1.0 } else { input.tick_value.max(0.0) };
    let base_fee = input.commission.max(0.0);
    let quantity = input.trades.iter().map(|trade| trade.quantity.max(0.0)).sum::<f64>();
    let quantity = if quantity == 0.0 { pnls.len() as f64 } else { quantity };
    let winning = pnls.iter().filter(|pnl| **pnl > 0.0).sum::<f64>();
    let baseline = pnls.iter().sum::<f64>();
    let mut scenarios = Vec::new();
    let (mut worst, mut break_even) = (None::<(usize, f64)>, None::<f64>);
    for slip in slips {
        for &commission in &commissions {
            for &failure in &failures {
                for &delay in &delays {
                    let slippage_cost = slip * tick * quantity;
                    let latency_cost = (delay / 30.0) * 0.25 * tick * quantity;
                    let commission_extra = base_fee * (commission - 1.0).max(0.0);
                    let missed = winning * failure;
                    let cost = slippage_cost + latency_cost + commission_extra + missed;
                    let pnl = baseline - cost;
                    if worst.is_none_or(|(_, prior)| pnl < prior) { worst = Some((scenarios.len(), pnl)); }
                    if failure == 0.0 && (commission == 1.0 || commission == 0.0) && delay == 0.0 && pnl <= 0.0 {
                        break_even = Some(break_even.map_or(slip, |prior| prior.min(slip)));
                    }
                    scenarios.push(json!({"slippageTicks":slip,"commissionMultiplier":commission,"fillFailureRate":failure,
                        "latencySeconds":delay,"slippageCost":slippage_cost,"latencyCost":latency_cost,"commissionExtra":commission_extra,
                        "failedWinningPnl":missed,"stressCost":cost,"totalPnl":pnl,"totalPnlPct":pnl/cash,
                        "pnlImpact":pnl-baseline,"pnlImpactPct":(pnl-baseline)/cash}));
                }
            }
        }
    }
    let (index, pnl) = worst.expect("nonempty stress grids");
    json!({"status":if pnl < 0.0 {"sensitive"} else {"resilient"},"baselinePnl":baseline,"breakEvenSlippageTicks":break_even,
        "worstPnlPct":pnl/cash,"worstScenario":scenarios[index],"scenarios":scenarios})
}

impl Input {
    fn evaluate(&self) -> Result<Value> {
        if self.analysis_id.is_empty() || !(100..=20_000).contains(&self.iteration_count)
            || !matches!(self.source["type"].as_str(), Some("backtest" | "backtest_batch")) {
            return Err(invalid("invalid backtest Monte Carlo input"));
        }
        if self.seed.checked_add(7919).is_none() { return Err(invalid("backtest Monte Carlo seed exceeds the native integer range")); }
        let count = self.trades.len();
        let mut report = json!({"analysisId":self.analysis_id,"source":self.source,"generatedAt":self.generated_at,
            "config":{"seed":self.report_seed,"iterationCount":self.iteration_count,"algorithmVersion":"mc.v6","methods":self.methods},
            "reliability":{},"drawdown":{},"riskOfRuin":{},"costStress":{},"overfit":{},"recommendations":[]});
        if self.source["type"] == "backtest_batch" {
            return Ok(batch::evaluate(report, &self.batch_runs, &self.batch_metadata));
        }
        if count < 10 {
            report["verdict"] = json!("blocked");
            report["sampleQuality"] = json!({"status":"insufficient_sample","tradeCount":count,"dailyReturnCount":self.daily_pnl.len(),
                "warnings":["Monte Carlo requires at least 10 completed trades."]});
            report["compareMetrics"] = json!({"status":"blocked","analysisId":self.analysis_id,"sampleStatus":"insufficient_sample","tradeCount":count});
            return Ok(report);
        }
        let pnls: Vec<_> = self.trades.iter().map(|trade| trade.pnl).collect();
        let cash = self.initial_cash.max(1.0);
        let paths::Paths {reliability, drawdowns, ruin, regime} = paths::Paths::evaluate(self, &pnls, cash)?;
        let cost = cost_stress(self, &pnls, cash);
        let stops = intraday::evaluate(&self.trades)?;
        let read = |value: &Value| number(value).expect("public Monte Carlo metric");
        let expectancy = read(&reliability["expectancyCi"][0]);
        let downside = read(&drawdowns["p95MaxDrawdownPct"]);
        let current_ruin = read(&ruin["currentRuinProbability"]);
        let verdict = if expectancy <= 0.0 || downside > positive_or(&self.constraints["maxP95DrawdownPct"], 0.25)
            || current_ruin > positive_or(&self.constraints["maxRuinProbability"], 0.03)
            || cost["status"] == "sensitive" || regime["status"] == "fragile" {
            "failed"
        } else if count < 30 || regime["status"] != "resilient" {
            "insufficient_evidence"
        } else {
            "passed"
        };
        let quality = if count < 30 { "small_sample" } else { "usable" };
        let mut recommendations = Vec::new();
        let recommended = read(&ruin["recommendedQuantity"]);
        let current = read(&ruin["currentQuantity"]);
        if recommended < current {
            let target_ruin = read(&ruin["recommendedRuinProbability"]);
            recommendations.push(json!({"type":"position_sizing","recommendationType":"verified_recommendation",
                "change":format!("Reduce default quantity from {current} to {recommended}."),
                "reason":format!("Current position size exceeds the configured ruin/drawdown target in Monte Carlo paths; estimated ruin probability changes from {current_ruin:.4} to {target_ruin:.4}."),
                "patch":{"target":"execution.defaultQuantity","value":recommended}}));
        }
        if stops["candidates"].as_array().is_some_and(|rows| !rows.is_empty()) {
            recommendations.push(json!({"type":"risk_config","severity":"medium","title":"Review intraday stop rules from Monte Carlo replay",
                "recommendationType":"manual_review_patch","details":{"timezone":stops["timezone"],"candidates":stops["candidates"]}}));
        }
        report["compareMetrics"] = json!({"status":"completed","analysisId":self.analysis_id,"verdict":verdict,"sampleStatus":quality,
            "tradeCount":count,"originalPnlPercentile":reliability["originalPnlPercentile"],
            "originalMaxDrawdownPercentile":drawdowns["originalMaxDrawdownPercentile"],
            "expectancyCiLow":expectancy,"expectancyCiHigh":reliability["expectancyCi"][1],
            "sharpeCiLow":reliability["sharpeCi"][0],"sharpeCiHigh":reliability["sharpeCi"][1],
            "profitFactorCiLow":reliability["profitFactorCi"][0],"profitFactorCiHigh":reliability["profitFactorCi"][1],
            "p50MaxDrawdownPct":drawdowns["p50MaxDrawdownPct"],"p90MaxDrawdownPct":drawdowns["p90MaxDrawdownPct"],
            "p95MaxDrawdownPct":downside,"p99MaxDrawdownPct":drawdowns["p99MaxDrawdownPct"],"currentRuinProbability":current_ruin,
            "costStressBreakEvenSlippageTicks":cost["breakEvenSlippageTicks"],"costStressWorstPnlPct":cost["worstPnlPct"],
            "costStressStatus":cost["status"],"marketRegimeStatus":regime["status"],"overfitRisk":"unknown"});
        report["verdict"] = json!(verdict);
        report["sampleQuality"] = json!({"status":quality,"tradeCount":count,"dailyReturnCount":self.daily_pnl.len(),
            "warnings":if count < 30 {json!(["Small trade sample; treat confidence intervals as unstable."])} else {json!([])}});
        report["reliability"] = reliability;
        report["drawdown"] = drawdowns;
        report["riskOfRuin"] = ruin;
        report["costStress"] = cost;
        report["intradayStopRules"] = stops;
        report["marketRegimeStress"] = regime;
        report["overfit"] = json!({"risk":"unknown","reason":"Overfit analysis requires batch/window inputs."});
        report["recommendations"] = json!(recommendations);
        Ok(report)
    }
}

fn full_report(input: Input) -> Result<Value> {
    let mut report = input.evaluate()?;
    if input.backtest_report.as_ref().is_some_and(|base|base["request"]["taskTemplateId"] == "run_template.topstep_50k_combine") {
        let snapshot = input.profile_snapshot.as_ref().ok_or_else(|| invalid("Topstep Monte Carlo requires a versioned program profile snapshot"))?;
        report["topstepProgramAnalysis"] = program::evaluate(&input.equity_curve, input.initial_cash, snapshot,
            input.iteration_count, input.seed, &input.report_seed);
    }
    if let Some(batch_id) = input.batch_id.as_deref() {
        let batch_report = batch::evaluate(json!({"analysisId":format!("{}_batch", input.analysis_id)}),
            &input.batch_runs, &input.batch_metadata);
        batch::integrate(&mut report, &batch_report, batch_id, &input.batch_metadata);
    }
    report["calculations"] = if input.source["type"] == "backtest_batch" {
        batch::calculations(&report)
    } else {
        presentation::calculations(&report)
    };
    if let Some(profile) = input.profile {
        report["profile"] = json!(profile);
    }
    if let Some(snapshot) = input.profile_snapshot {
        report["profileSnapshot"] = snapshot;
    }
    if let Some(base) = input.backtest_report {
        let decision = decision::resolve(&base, &report);
        report["proposedAction"] = decision["primaryAction"].clone();
        report["aiEvaluationDecision"] = decision["aiEvaluationDecision"].clone();
        report["finalDecision"] = decision;
    }
    Ok(report)
}

impl InlineConfig {
    pub(crate) fn analyze(self, baseline: Baseline) -> Result<Value> {
        use chrono::{SecondsFormat, Utc};

        let base = baseline.report;
        let source = json!({"type":"backtest","runId":base["runId"],"workflowId":base["workflow"]["workflowId"],
            "workflowVersion":base["workflow"]["workflowVersion"]});
        full_report(Input {
            analysis_id:self.analysis_id,source,generated_at:Utc::now().to_rfc3339_opts(SecondsFormat::Micros,true),
            seed:self.seed,report_seed:self.report_seed,iteration_count:self.iteration_count,methods:self.methods,
            constraints:self.constraints,stress:self.stress,sizing:self.sizing,profile:Some(self.profile),profile_snapshot:self.profile_snapshot,
            initial_cash:baseline.initial_cash,current_quantity:baseline.current_quantity,commission:baseline.commission,
            tick_value:baseline.tick_value,trades:baseline.trades,daily_pnl:baseline.daily_pnl,equity_curve:baseline.equity_curve,backtest_report:Some(base),
            batch_runs:Vec::new(),batch_metadata:Value::Null,batch_id:None,
        })
    }
}

pub(crate) fn run(input: impl Read, mut output: impl Write) -> Result<()> {
    let input: Input = serde_json::from_reader(input)?;
    json_line(&mut output, full_report(input)?)?;
    output.flush()?;
    Ok(())
}
