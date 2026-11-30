//! Deterministic historical-simulation stress over frozen Studio evidence.

use std::{collections::{BTreeMap, BTreeSet}, io::{Read, Write}};

use serde::Deserialize;
use serde_json::{Value, json};

use crate::{Result, invalid};

mod presentation;
pub(crate) use presentation::ai_decision;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct Config {
    pub(crate) analysis_id: String,
    pub(crate) seed: Value,
    pub(crate) iteration_count: usize,
    pub(crate) methods: Vec<String>,
    pub(crate) constraints: Value,
    pub(crate) stress: Value,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct Input {
    pub(crate) analysis_id: String,
    pub(crate) source: Value,
    pub(crate) generated_at: String,
    pub(crate) seed: Value,
    pub(crate) iteration_count: usize,
    pub(crate) methods: Vec<String>,
    pub(crate) constraints: Value,
    pub(crate) stress: Value,
    pub(crate) orders: Vec<Value>,
    pub(crate) risks: Vec<RiskEvent>,
    pub(crate) signal_days: Vec<String>,
    pub(crate) diagnostics: Value,
    pub(crate) report_context: Option<ReportContext>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct ReportContext {
    simulation: Option<Value>,
    profile: String,
    profile_snapshot: Option<Value>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct RiskEvent {
    pub(crate) row: Value,
    pub(crate) new_york_date: Option<String>,
}

pub(crate) fn run(reader: impl Read, mut writer: impl Write) -> Result<()> {
    let input: Input = serde_json::from_reader(reader)?;
    let report = match &input.report_context {
        Some(context) => {
            let mut report = input.evaluate_report(context.simulation.as_ref())?;
            report["profile"] = json!(context.profile);
            if let Some(snapshot) = &context.profile_snapshot {
                report["profileSnapshot"] = snapshot.clone();
            }
            report
        }
        None => input.evaluate()?,
    };
    serde_json::to_writer(&mut writer, &report)?;
    writer.flush()?;
    Ok(())
}

fn number(value: &Value, default: f64) -> f64 {
    value.as_f64().or_else(|| value.as_bool().map(|value| f64::from(u8::from(value))))
        .or_else(|| value.as_str()?.trim().parse().ok())
        .filter(|value| value.is_finite()).unwrap_or(default)
}

fn rounded(value: f64, digits: usize) -> f64 {
    format!("{value:.digits$}").parse().expect("formatted float")
}

fn decimal_options(value: &Value, defaults: &[f64]) -> Vec<f64> {
    let options: Vec<_> = value.as_array().into_iter().flatten()
        .map(|value| number(value, -1.0)).filter(|value| *value >= 0.0).collect();
    if options.is_empty() { defaults.to_vec() } else { options }
}

fn object_payload(event: &Value) -> &Value {
    if event["payload"].is_object() { &event["payload"] } else { event }
}

fn text_option<'a>(fields: &[&'a Value], fallback: &'a str) -> &'a str {
    fields.iter().filter_map(|value| value.as_str()).find(|text| !text.is_empty()).unwrap_or(fallback)
}

struct Orders {
    count: usize,
    valid: usize,
    invalid: usize,
    missing: usize,
    rejected: usize,
    quantity: f64,
    commission: f64,
    slippage: Option<f64>,
    fill: Option<f64>,
    loss: Option<f64>,
}

impl Orders {
    fn evaluate(orders: &[Value]) -> Self {
        let (mut valid, mut invalid, mut missing, mut rejected) = (0, 0, 0, 0);
        let (mut quantity, mut commission) = (0.0, 0.0);
        let mut sums = [0.0; 3];
        for row in orders {
            let payload = object_payload(row);
            let is_rejected = payload["status"].as_str().is_some_and(|status| status.starts_with("rejected"));
            rejected += usize::from(is_rejected);
            quantity += number(&payload["quantity"], 0.0).max(0.0);
            let asset = &payload["assetSimulation"];
            let diagnostics = &asset["diagnostics"];
            let charge = if !payload["commission"].is_null() { &payload["commission"] }
                else if !payload["estimatedCommission"].is_null() { &payload["estimatedCommission"] }
                else if !diagnostics["commission"].is_null() && diagnostics["commission"].as_f64() != Some(0.0) {
                    &diagnostics["commission"]
                } else { &diagnostics["estimated_commission"] };
            commission += number(charge, 0.0).max(0.0);
            let summary = &asset["summary"];
            if !summary.is_object() {
                missing += usize::from(!is_rejected);
                continue;
            }
            let [slippage, fill, loss] = ["expected_slippage", "fill_prob_30s", "p_loss"]
                .map(|key| summary[key].as_f64().unwrap_or(f64::NAN));
            if !slippage.is_finite() || slippage < 0.0 || !(0.0..=1.0).contains(&fill) || !(0.0..=1.0).contains(&loss) {
                invalid += 1;
                continue;
            }
            valid += 1;
            for (sum, value) in sums.iter_mut().zip([slippage, fill, loss]) { *sum += value; }
        }
        let [slippage, fill, loss] = sums.map(|sum| (valid > 0).then(|| rounded(sum / valid as f64, 4)));
        Self {
            count: orders.len(), valid, invalid, missing, rejected, slippage, fill, loss,
            quantity: if quantity > 0.0 { quantity } else { orders.len() as f64 },
            commission: rounded(if commission > 0.0 { commission } else { orders.len() as f64 }, 4),
        }
    }

    fn report(&self) -> Value {
        json!({"orderEvents": self.count, "simulatedOrderEvents": self.valid,
            "missingSummaryCount": self.missing, "invalidSummaryCount": self.invalid, "rejectedOrderEvents": self.rejected,
            "avgExpectedSlippage": self.slippage, "avgFillProbability": self.fill, "avgPLoss": self.loss,
            "totalQuantity": self.quantity, "estimatedCommission": self.commission})
    }

    fn scenarios(&self, stress: &Value, constraints: &Value) -> Value {
        let slips = decimal_options(&stress["slippageTicks"], &[0.0, 1.0, 2.0, 4.0]);
        let failures = decimal_options(&stress["fillFailureRates"], &[0.0, 0.02, 0.05]);
        let latencies = decimal_options(&stress["latencySeconds"], &[0.0, 5.0, 30.0]);
        let commissions = decimal_options(&stress["commissionMultipliers"], &[1.0, 1.5, 2.0]);
        let count = self.count.max(1) as f64;
        let mut scenarios = Vec::new();
        let mut worst: Option<([f64; 3], usize)> = None;
        for slip in slips {
            for &failure in &failures {
                for &latency in &latencies {
                    for &multiplier in &commissions {
                        let fill = (self.fill.unwrap_or(0.0) * (1.0 - failure) - latency * 0.001).clamp(0.0, 1.0);
                        let slippage = self.slippage.unwrap_or(0.0) + slip + latency / 30.0 * 0.25;
                        let charge = self.commission * (multiplier - 1.0).max(0.0);
                        let rank = [rounded(fill, 4), -rounded(slippage, 4), -rounded(charge, 4)];
                        if worst.is_none_or(|(previous, _)| rank < previous) { worst = Some((rank, scenarios.len())); }
                        scenarios.push(json!({"slippageTicks": slip, "fillFailureRate": failure, "latencySeconds": latency,
                            "commissionMultiplier": multiplier, "commissionExtra": -rank[2], "fillProbability": rank[0],
                            "expectedSlippage": -rank[1], "stressCostScore": rounded(slippage + charge / count, 4),
                            "failureCountEstimate": (self.count as f64 * (1.0 - fill)).round_ties_even() as i64}));
                    }
                }
            }
        }
        let (rank, worst) = worst.expect("each stress axis has a default");
        let constraints = &constraints["executionStress"];
        let gate = |name, value, threshold: Option<f64>, minimum: bool, unit| {
            let status = threshold.map_or("not_configured", |limit| {
                if (minimum && value >= limit) || (!minimum && value <= limit) { "pass" } else { "fail" }
            });
            json!({"gate": name, "configured": threshold.is_some(), "value": rounded(value, 4),
                "threshold": threshold.map(|limit| rounded(limit, 4)), "status": status, "unit": unit})
        };
        let max = |key: &str| (!constraints[key].is_null()).then(|| number(&constraints[key], 0.0));
        let gates = [
            gate("minimum_fill_probability", rank[0], Some(number(&constraints["minFillProbability"], 0.65)), true, "ratio"),
            gate("maximum_expected_slippage", -rank[1], max("maxExpectedSlippageTicks"), false, "ticks"),
            gate("maximum_commission_increase_per_order", -rank[2] / count, max("maxCommissionIncreasePerOrder"), false, "currency_per_order"),
        ];
        let fragile = gates.iter().any(|gate| gate["status"] == "fail");
        json!({"status": if fragile { "fragile" } else { "resilient" },
            "statusReason": if fragile { "One or more configured execution gates failed." }
                else { "All configured execution gates passed; unconfigured cost dimensions remain informational." },
            "gateResults": gates, "legacyStressCostScore": {"value":scenarios[worst]["stressCostScore"],
                "status":"diagnostic_only", "reason":"This legacy composite mixes ticks and currency per order and is not an execution gate."},
            "baseline":self.report(), "worstScenario":scenarios[worst], "scenarios":scenarios})
    }
}

fn risk_stress(risks: &[RiskEvent]) -> (Value, [usize; 3]) {
    let (mut evaluated, mut allowed, mut blocked, mut degraded) = (0, 0, Vec::new(), Vec::new());
    let mut days = BTreeMap::new();
    let (mut direct, mut block_count, mut degrade_count) = (0, 0, 0);
    for item in risks {
        let event = &item.row;
        let payload = object_payload(event);
        let direct_decision = text_option(&[&payload["decision"]], "").to_ascii_lowercase();
        if !direct_decision.is_empty() {
            direct += 1;
            block_count += usize::from(direct_decision == "block");
            degrade_count += usize::from(direct_decision == "degrade");
        }
        let decision = text_option(&[&payload["decision"], &event["decision"]], "").to_ascii_lowercase();
        if decision.is_empty() { continue; }
        evaluated += 1;
        if let Some(day) = &item.new_york_date { *days.entry(day.as_str()).or_insert(0) += 1; }
        match decision.as_str() {
            "block" => blocked.push((event, payload)),
            "degrade" => degraded.push((event, payload)),
            "allow" | "allowed" => allowed += 1,
            _ => (),
        }
    }
    let mut breakdown: [BTreeMap<&str, usize>; 4] = std::array::from_fn(|_| BTreeMap::new());
    let stressed = blocked.iter().chain(&degraded);
    for (event, payload) in stressed.clone() {
        let labels = [
            text_option(&[&payload["source"], &payload["stage"], &event["stageId"]], "unknown"),
            text_option(&[&payload["ruleId"], &payload["rule_id"], &payload["rule"], &payload["reason"]], "unknown"),
            text_option(&[&payload["symbol"], &event["symbol"]], "unknown"),
            text_option(&[&payload["side"], &event["side"]], "unknown"),
        ];
        for (group, label) in breakdown.iter_mut().zip(labels) { *group.entry(label).or_default() += 1; }
    }
    let by = json!({"bySource":breakdown[0], "byRule":breakdown[1], "bySymbol":breakdown[2], "bySide":breakdown[3]});
    let ids: Vec<_> = stressed.take(8).filter_map(|(event, _)| event["id"].as_str().filter(|id| !id.is_empty())).collect();
    let mut candidates = Vec::new();
    if !days.is_empty() {
        let mut counts: Vec<_> = days.into_values().collect();
        counts.sort_unstable();
        let position = (counts.len() - 1) as f64 * 0.9;
        let fraction = position.fract();
        let p90 = counts[position.floor() as usize] as f64 * (1.0 - fraction)
            + counts[position.ceil() as usize] as f64 * fraction;
        candidates.push(json!({"rule":"maxTradesPerDay", "value":p90.round_ties_even() as usize,
            "basis":"P90 evaluated risk decisions per America/New_York trading day", "blockedEventTypes":by, "sampleEventIds":ids}));
    }
    if !blocked.is_empty() || !degraded.is_empty() {
        candidates.push(json!({"rule":"haltAfterRiskBlocks", "value":blocked.len() + degraded.len(),
            "basis":"Observed blocked/degraded risk decisions in the simulation run", "blockedEventTypes":by, "sampleEventIds":ids}));
    }
    (json!({"status": if candidates.is_empty() { "observed" } else { "candidate_generated" },
        "evaluatedEvents":evaluated, "allowed":allowed, "degraded":degraded.len(), "blocked":blocked.len(),
        "blockedEventBreakdown":by, "timezone":"America/New_York", "candidates":candidates}), [direct, block_count, degrade_count])
}

fn parameter_fragility(diagnostics: &Value, metrics: Value) -> Value {
    let Some(comparisons) = diagnostics["candidateComparisons"].as_array().filter(|items| !items.is_empty()) else {
        return json!({"status":"not_evaluated", "evidenceStatus":"missing",
            "reason":"No simulation candidate comparisons are available.", "eventMetrics":metrics});
    };
    let baseline = &diagnostics["baseline"]["tradeMetrics"];
    let (mut candidates, mut comparable) = (0, 0);
    let mut max_deltas = [0.0_f64; 3];
    let (mut severe, mut worse, mut better) = (false, false, false);
    let mut results = Vec::new();
    let limits = [
        ("totalPnl", -0.05, -0.20, 0.05), ("sharpeRatio", -0.10, -0.20, 0.05),
        ("profitFactor", -0.10, -0.20, 0.05), ("expectancy", -0.10, -0.20, 0.05),
        ("maxDrawdown", 0.20, 0.50, -0.10), ("closedTrades", -0.10, -0.25, f64::INFINITY),
    ];
    for item in comparisons.iter().filter(|item| item.is_object()) {
        candidates += 1;
        if item["comparable"] == false { continue; }
        comparable += 1;
        for (max, name) in max_deltas.iter_mut().zip(["avgSignalsPerDayDelta", "avgExpectedSlippageDelta", "trendFlipRateDelta"]) {
            *max = max.max(number(&item[name], 0.0).abs());
        }
        let mut deltas = BTreeMap::new();
        let (mut regressions, mut improvements) = (Vec::new(), Vec::new());
        let mut severe_candidate = false;
        for (name, regression, severe_limit, improvement) in limits {
            let explicit = &item[format!("{name}RelativeDelta")];
            let value = if explicit.is_null() {
                let baseline_value = number(&baseline[name], 0.0);
                (number(&item[name], baseline_value) - baseline_value) / baseline_value.abs().max(1e-9)
            } else { number(explicit, 0.0) };
            let drawdown = name == "maxDrawdown";
            let regressed = |limit| if drawdown { value > limit } else { value < limit };
            severe_candidate |= regressed(severe_limit);
            if regressed(regression) { regressions.push(name); }
            if (drawdown && value < improvement) || (!drawdown && value > improvement) { improvements.push(name); }
            deltas.insert(name, rounded(value, 6));
        }
        let outcome = if severe_candidate { severe = true; "fragile" }
            else if !regressions.is_empty() { worse = true; "worse" }
            else if !improvements.is_empty() { better = true; "improved" }
            else { "stable" };
        results.push(json!({"experimentId":item["experimentId"], "label":item["label"], "relativeDeltas":deltas,
            "regressedMetrics":regressions, "improvedMetrics":improvements, "outcome":outcome}));
    }
    let [signals, slippage, flips] = max_deltas;
    let operationally_fragile = signals >= 3.0 || slippage >= 2.0 || flips >= 0.25
        || number(&metrics["riskBlockRate"], 0.0) >= 0.25 || number(&metrics["orderRejectRate"], 0.0) >= 0.15;
    let status = if comparable == 0 { "not_evaluated" } else if severe || operationally_fragile { "fragile" }
        else if worse { "stable_but_worse" } else if better { "improved" } else { "stable" };
    json!({"status":status, "evidenceStatus":if comparable >= 2 { "sufficient" } else { "limited" },
        "candidateCount":candidates, "comparableCandidateCount":comparable,
        "maxAvgSignalsPerDayDelta":rounded(signals, 4), "maxExpectedSlippageDelta":rounded(slippage, 4),
        "maxTrendFlipRateDelta":rounded(flips, 4), "performanceGateResults":results, "eventMetrics":metrics,
        "thresholds":{"pnlRegression":-0.05,"sharpeRegression":-0.10,"profitFactorRegression":-0.10,
            "expectancyRegression":-0.10,"drawdownRegression":0.20,"tradeCountRegression":-0.10,
            "severePnlRegression":-0.20,"severeQualityRegression":-0.20,"severeDrawdownRegression":0.50,
            "severeTradeCountRegression":-0.25,"meaningfulImprovement":0.05,"meaningfulDrawdownImprovement":-0.10,
            "minimumComparableCandidates":2}})
}

impl Input {
    pub(crate) fn evaluate(&self) -> Result<Value> {
        if !(100..=20_000).contains(&self.iteration_count)
            || !matches!(self.source["type"].as_str(), Some("studio_simulation" | "local_simulation"))
            || self.analysis_id.is_empty()
        {
            return Err(invalid("invalid simulation stress input"));
        }
        Ok(self.report())
    }

    pub(crate) fn evaluate_inline(&self, simulation: &Value) -> Result<Value> {
        self.evaluate_report(Some(simulation))
    }

    fn evaluate_report(&self, simulation: Option<&Value>) -> Result<Value> {
        let mut report = self.evaluate()?;
        report["calculations"] = presentation::calculations(&report);
        if let Some(simulation) = simulation {
            let decision = presentation::final_decision(simulation, &report);
            report["proposedAction"] = decision["primaryAction"].clone();
            report["aiEvaluationDecision"] = decision["aiEvaluationDecision"].clone();
            report["finalDecision"] = decision;
        }
        Ok(report)
    }

    fn report(&self) -> Value {
        let mut report = json!({"analysisId":self.analysis_id, "source":self.source, "generatedAt":self.generated_at,
            "config":{"seed":self.seed,"iterationCount":self.iteration_count,"algorithmVersion":"mc.v6","methods":self.methods},
            "reliability":{}, "drawdown":{}, "riskOfRuin":{}, "costStress":{}, "overfit":{}, "recommendations":[]});
        let order = Orders::evaluate(&self.orders);
        let (signal_count, risk_count) = (self.signal_days.len(), self.risks.len());
        if order.count == 0 {
            report["verdict"] = json!("blocked");
            report["sampleQuality"] = json!({"status":"missing_order_events", "orderEventCount":0,
                "riskEventCount":risk_count, "signalEventCount":signal_count,
                "warnings":["Simulation Monte Carlo requires persisted order events from a completed simulation run."]});
            report["compareMetrics"] = json!({"status":"blocked", "analysisId":self.analysis_id,
                "sampleStatus":"missing_order_events", "orderEventCount":0});
            return report;
        }
        let baseline = order.report();
        if order.missing > 0 || order.invalid > 0 || order.valid == 0 {
            report["verdict"] = json!("blocked");
            report["sampleQuality"] = json!({"status":"missing_or_invalid_execution_summaries", "orderEventCount":order.count,
                "validSummaryCount":order.valid, "missingSummaryCount":order.missing, "invalidSummaryCount":order.invalid,
                "warnings":["Native execution probabilities/slippage are missing or invalid; execution stress cannot be evaluated."]});
            report["reliability"] = json!({"baseline":baseline});
            report["executionStress"] = json!({"status":"not_evaluated", "statusReason":"MissingExecutionModelEvidence", "scenarios":[]});
            report["compareMetrics"] = json!({"status":"blocked", "analysisId":self.analysis_id,
                "sampleStatus":"missing_or_invalid_execution_summaries", "avgFillProbability":null,
                "worstStressFillProbability":null, "avgExpectedSlippage":null});
            return report;
        }
        let execution = order.scenarios(&self.stress, &self.constraints);
        let (risk, [risk_decisions, blocked, degraded]) = risk_stress(&self.risks);
        let days = self.signal_days.iter().collect::<BTreeSet<_>>().len();
        let rate = |count, denominator: usize| rounded(count as f64 / denominator.max(1) as f64, 4);
        let parameter = parameter_fragility(&self.diagnostics, json!({"signalEventCount":signal_count,
            "signalDays":days, "signalsPerDay":rate(signal_count, days), "riskEventCount":risk_decisions,
            "riskBlockRate":rate(blocked, risk_decisions), "riskDegradeRate":rate(degraded, risk_decisions),
            "orderEventCount":order.count, "orderRejectRate":rate(order.rejected, order.count)}));
        let worst = &execution["worstScenario"];
        let failed_execution = execution["status"] == "fragile";
        let parameter_status = parameter["status"].as_str().expect("classified parameter status");
        let failed_parameter = matches!(parameter_status, "fragile" | "stable_but_worse");
        let enough_candidates = parameter["evidenceStatus"] == "sufficient";
        let verdict = if failed_execution || failed_parameter { "failed" }
            else if !enough_candidates || !matches!(parameter_status, "stable" | "improved") { "insufficient_evidence" }
            else { "passed" };
        let mut recommendations = Vec::new();
        if failed_execution {
            recommendations.push(json!({"type":"execution_readiness", "severity":"high",
                "title":"Resolve the failed execution gate before live observation",
                "details":{"statusReason":execution["statusReason"], "gateResults":execution["gateResults"],
                    "baselineFillProbability":order.fill, "worstStressFillProbability":worst["fillProbability"],
                    "worstExpectedSlippage":worst["expectedSlippage"]}}));
        }
        if risk["candidates"].as_array().is_some_and(|items| !items.is_empty()) {
            recommendations.push(json!({"type":"risk_config", "severity":"medium",
                "title":"Promote simulation-derived daily stop candidates into Risk configuration experiments",
                "details":{"candidates":risk["candidates"]}}));
        }
        if failed_parameter {
            let severe = parameter_status == "fragile";
            recommendations.push(json!({"type":"parameter_fragility", "severity":if severe { "high" } else { "medium" },
                "title":if severe { "Run narrower parameter candidates before continuing paper observation" }
                    else { "Reject regressive candidates and revise the strategy before another validation run" }, "details":parameter}));
        } else if !enough_candidates {
            recommendations.push(json!({"type":"parameter_evidence", "severity":"medium",
                "title":"Run at least two comparable parameter candidates before passing stability", "details":parameter}));
        }
        report["verdict"] = json!(verdict);
        report["sampleQuality"] = json!({"status":"usable", "orderEventCount":order.count,
            "riskEventCount":risk_count, "signalEventCount":signal_count, "warnings":[]});
        report["compareMetrics"] = json!({"status":"completed", "analysisId":self.analysis_id, "verdict":verdict,
            "sampleStatus":"usable", "orderEventCount":order.count, "simulatedOrderEventCount":order.valid,
            "rejectedOrderEventCount":order.rejected, "avgFillProbability":order.fill, "avgExpectedSlippage":order.slippage,
            "avgPLoss":order.loss, "worstStressFillProbability":worst["fillProbability"],
            "worstStressExpectedSlippage":worst["expectedSlippage"], "executionFragility":execution["status"],
            "parameterFragility":parameter_status});
        report["reliability"] = json!({"baseline":baseline, "worstScenario":worst});
        report["executionStress"] = execution;
        report["riskRuleStress"] = risk;
        report["parameterFragility"] = parameter;
        report["recommendations"] = json!(recommendations);
        report
    }
}
