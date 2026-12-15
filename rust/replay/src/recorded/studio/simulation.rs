use std::collections::BTreeMap;

use serde::Deserialize;
use serde_json::{Value, json};

use super::{
    ReportInput, ReportReplay, Sources, Trade,
    audit::Audit,
    decorate,
    metrics::{Data, annualized_growth_with_year, mean, round, trade_metrics},
    take_fields,
};
use crate::Result;
use crate::simulation_stress::{Config as StressConfig, Input as StressInput, RiskEvent};
use chrono::{DateTime, SecondsFormat, Utc};

const TEMPLATE: &str = "deployment_readiness";
const OBJECTIVE: &str = "balanced_activity";
const DESCRIPTION: &str =
    "maximize risk-adjusted order/exit performance while preserving backtest-like trade activity";
pub(in crate::recorded) const YEAR: f64 = 365.25;
pub(in crate::recorded) const TRADING_YEAR: f64 = 250.0;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(in crate::recorded) struct OrderReference {
    value: f64,
    source: String,
    comparable: bool,
    compatibility: String,
}

impl OrderReference {
    pub(in crate::recorded) fn valid(&self) -> bool {
        self.value.is_finite() && self.value > 0.0 && !self.source.is_empty() && !self.compatibility.is_empty()
    }
}

type Stage = (&'static str, &'static [&'static str]);
const LOAD: Stage = ("historical_data_load", &["market_data"]);
const SIGNALS: Stage = ("signal_replay", &["signals"]);
const RISK: Stage = ("risk_policy_replay", &["signals", "risk"]);
const EXITS: Stage = ("exit_engine_replay", &["signals", "exit_engine"]);
const EXECUTION: Stage = ("asset_execution_simulation", &["orders", "asset_simulation"]);
const SWEEP: Stage = ("parameter_sweep", &["signals", "parameters", "counterfactual"]);
const CONSOLIDATED: Stage = ("consolidated_report", &["simulation", "recommendations"]);

fn analysis_templates(request: &Value) -> (Vec<&str>, Vec<Stage>) {
    let mut ids: Vec<_> = request["template"]["templateIds"].as_array().into_iter().flatten().filter_map(Value::as_str).collect();
    if ids.is_empty() {
        ids.push(TEMPLATE);
    }
    if ids == ["all_templates"] {
        ids = vec![TEMPLATE, "signal_diagnostics", "execution_readiness"];
    }
    let mut stages = Vec::new();
    for id in &ids {
        let selected: &[Stage] = match *id {
            "signal_diagnostics" => &[
                LOAD, SIGNALS, ("signal_spacing_audit", &["signals", "runtime_spacing"]),
                ("multi_timeframe_alignment", &["signals", "market_regime"]), SWEEP,
            ],
            "execution_readiness" => &[LOAD, SIGNALS, EXITS, EXECUTION],
            _ => &[LOAD, SIGNALS, RISK, EXITS, EXECUTION],
        };
        for stage in selected {
            if !stages.contains(stage) {
                stages.push(*stage);
            }
        }
    }
    stages.push(CONSOLIDATED);
    (ids, stages)
}

fn window_days(input: &ReportInput) -> f64 {
    ((input.spec.end - input.spec.start) as f64 / 86400.0).max(1.0 / 86400.0)
}

fn signals(sources: &Sources, days: f64, non_entry: usize, trading_year: f64, calendar_year: f64) -> Value {
    let mut metrics = signal_statistics(sources.len() + non_entry,
        sources.values().filter_map(|source| source.signal["action"].as_str()), days, trading_year, calendar_year);
    metrics["replaySources"] = json!(["shared_historical_workflow_replay"]);
    metrics["countBasis"] = json!("complete_source_occurrences");
    metrics
}

pub(in crate::recorded) fn signal_statistics<'a>(
    count: usize, sides: impl IntoIterator<Item = &'a str>, days: f64, trading_year: f64, calendar_year: f64,
) -> Value {
    let annual = count as f64 * calendar_year / days.max(1.0);
    let (mut buys, mut sells, mut flips, mut repeats) = (0, 0, 0, 0);
    let mut previous = None;
    for side in sides {
        match side {
            "BUY" => buys += 1,
            "SELL" => sells += 1,
            _ => continue,
        }
        if let Some(previous) = previous {
            if previous == side { repeats += 1; } else { flips += 1; }
        }
        previous = Some(side);
    }
    let denominator = (flips + repeats).max(1) as f64;
    let flip_ratio = round(flips as f64 / denominator, 4);
    let repeat_ratio = round(repeats as f64 / denominator, 4);
    json!({"signalCount":count,"windowDays":round(days.max(1.0),2),
        "calendarDaysPerYear":calendar_year,"tradingDaysPerYear":trading_year,"annualizedSignals":round(annual,4),"avgSignalsPerDay":round(annual/trading_year,4),
        "targetSignalsPerDay":null,"targetSignalsSource":"not_configured","targetSignalsComparable":true,"targetSignalsCompatibility":"comparable",
        "optimizationObjective":OBJECTIVE,"primaryObjective":DESCRIPTION,"signalTargetDeviationRatio":null,"excessSignalRatio":null,"signalShortfallRatio":null,
        "directionAlternationRate":flip_ratio,"directionRepeatRate":repeat_ratio,"trendFlipRate":flip_ratio,"sameDirectionRepeatRate":repeat_ratio,
        "directionSequencePolicy":"raw_signal_sequence","trendStabilityAssessment":"direction_sequence_diagnostic",
        "buySignals":buys,"sellSignals":sells})
}

pub(in crate::recorded) fn set_signal_target(signal: &mut Value, request: &Value, days: f64) -> Option<f64> {
    let objective = request["optimizationObjective"].as_str().unwrap_or(OBJECTIVE);
    signal["optimizationObjective"] = json!(objective);
    signal["primaryObjective"] = json!(objective_description(objective));
    let sweep = &request["template"]["parameterSweep"];
    let target = ["targetSignalsPerDay", "target_signals_per_day"].iter()
        .find_map(|field| suggested_number(&sweep[*field])).filter(|target| *target > 0.0);
    if let Some(target) = target {
        let count = signal["signalCount"].as_u64().expect("observed signal count") as f64;
        let calendar_year = signal["calendarDaysPerYear"].as_f64().unwrap_or(YEAR);
        let trading_year = signal["tradingDaysPerYear"].as_f64().unwrap_or(TRADING_YEAR);
        let average = count * calendar_year / days.max(1.0) / trading_year;
        signal["targetSignalsPerDay"] = json!(target);
        signal["targetSignalsSource"] = json!("request.template.parameterSweep.targetSignalsPerDay");
        signal["signalTargetDeviationRatio"] = json!(round((average - target).abs() / target, 4));
        signal["excessSignalRatio"] = json!(round((average / target - 1.0).max(0.0), 4));
        signal["signalShortfallRatio"] = json!(round((1.0 - average / target).max(0.0), 4));
    }
    target
}

pub(in crate::recorded) fn set_order_reference(order: &mut Value, reference: Option<&OrderReference>) {
    order["referenceOrdersPerDay"] = reference.map_or(Value::Null, |item| json!(item.value));
    order["referenceOrdersSource"] = json!(reference.map_or("not_configured", |item| &item.source));
    order["referenceComparable"] = json!(reference.is_none_or(|item| item.comparable));
    order["referenceCompatibility"] = json!(reference.map_or("comparable", |item| &item.compatibility));
}

fn risk(audit: &Audit) -> Value {
    let verified = audit.verified_blocks.values().sum::<usize>();
    let blocked = audit.risk_block_reasons.values().sum::<usize>() + verified;
    let count = audit.checked + blocked;
    let mut blocked_by_rule = BTreeMap::new();
    let reasons: Vec<_> = audit.risk_block_reasons.iter().map(|((kind, reason), count)| {
        *blocked_by_rule.entry(kind.as_str()).or_insert(0) += count;
        json!({"ruleType":kind,"reason":reason,"count":count})
    }).collect();
    for (&kind, &count) in &audit.verified_blocks {
        *blocked_by_rule.entry(kind).or_insert(0) += count;
    }
    json!({"riskEvents":count,"evaluatedEvents":count,"blocked":blocked,"allowed":audit.checked,"degraded":0,"coverage":if count>0 {1.0} else {0.0},
        "countBasis":"native_entry_admission_checks","blockedByRuleType":blocked_by_rule,"verifiedBlocks":verified,
        "verifiedBlocksByRuleType":audit.verified_blocks,
        "verifiedCooldownBlocks":audit.verified_blocks.get("cooldown_after_realized_loss").copied().unwrap_or(0),
        "riskEvaluationInputErrors":audit.risk_input_errors,"confirmedRiskIssues":0,"confirmedBlockIssues":0,"confirmedIssuesByReason":[],"ruleEvaluationSupported":audit.risk_supported,"unverifiedBlocksByReason":reasons})
}

fn orders(count: usize, not_filled: usize, days: f64, totals: [f64; 3], trading_year: f64, calendar_year: f64) -> Value {
    let filled = count - not_filled;
    let annual = (count as f64 / days) * calendar_year;
    let [slippage, p_loss, fill] = totals.map(|total| mean(total, count));
    json!({"orderEvents":count,"windowDays":round(days,2),"annualizedOrders":round(annual,4),"avgOrdersPerDay":round(annual/trading_year,4),
        "simulatedOrderEvents":count,"rejectedOrderEvents":0,"assetSimulationTimeouts":0,"avgExpectedSlippage":slippage,
        "avgFillProbability":fill,"avgPLoss":p_loss,"filledEntryOrders":filled,"notFilledEntryOrders":not_filled,
        "source":"shared_historical_order_lifecycle","countBasis":"native_admitted_entry_intents","previewEstimatesComputed":true,
        "previewAggregation":"native_sdk_summary_only","observedEntryFillRate":mean(filled as f64,count),"referenceOrdersPerDay":null,
        "referenceOrdersSource":"not_configured","referenceComparable":true,"referenceCompatibility":"comparable"})
}

pub(super) fn inline_stress(config: StressConfig, report: &Value, orders: &[Value]) -> Result<Value> {
    let commission = report["tradeDiagnostics"]["baseline"]["commission"].as_f64().expect("settled fee total")
        / orders.len().max(1) as f64;
    let rows = orders.iter().take(5_000).map(|order| {
        decorate(order,json!({"commission":commission,"assetSimulation":{"summary":order["executionPreview"]["summary"]}}))
    }).collect();
    let source=json!({"type":"studio_simulation","runId":report["runId"],"workflowId":report["workflow"]["workflowId"],
        "workflowVersion":report["workflow"]["workflowVersion"]});
    StressInput {analysis_id:config.analysis_id,source,generated_at:Utc::now().to_rfc3339_opts(SecondsFormat::Micros,true),
        seed:config.seed,iteration_count:config.iteration_count,methods:config.methods,constraints:config.constraints,stress:config.stress,
        orders:rows,risks:Vec::new(),signal_days:Vec::new(),diagnostics:report["signalDiagnostics"].clone(),
        report_context:None}.evaluate_inline(report)
}

pub(super) fn model_inline_stress(config: StressConfig, report: &Value, model: &super::ModelReport) -> Result<(Value, Vec<Value>)> {
    let orders = model.orders["events"].as_array().ok_or_else(|| crate::invalid("model stress requires estimated orders"))?;
    let commission = report["tradeDiagnostics"]["baseline"]["commission"].as_f64().unwrap_or_default()
        / orders.len().max(1) as f64;
    let rows = orders.iter().take(5_000).enumerate().map(|(index, event)| {
        let payload = decorate(event, json!({"commission":commission}));
        model_stress_row("order", index, event, payload)
    }).collect::<Vec<_>>();
    let risks = model.risk_events.iter().take(5_000).enumerate().map(|(index, risk)| RiskEvent {
        row:model_stress_row("risk", index, risk, risk.clone()),
        new_york_date: model_stress_clock(risk).map(|time|time.with_timezone(&chrono_tz::America::New_York).date_naive().to_string()),
    }).collect();
    let signal_days = model.signal_events.iter().take(5_000).filter_map(model_stress_clock)
        .map(|time|time.date_naive().to_string()).collect();
    let source = json!({"type":"studio_simulation","runId":report["runId"],"workflowId":report["workflow"]["workflowId"],
        "workflowVersion":report["workflow"]["workflowVersion"]});
    let output = StressInput {analysis_id:config.analysis_id,source,
        generated_at:Utc::now().to_rfc3339_opts(SecondsFormat::Micros,true),
        seed:config.seed,iteration_count:config.iteration_count,methods:config.methods,constraints:config.constraints,
        stress:config.stress,orders:rows,risks,signal_days,diagnostics:report["signalDiagnostics"].clone(),report_context:None}
        .evaluate_inline(report)?;
    Ok((output, orders.clone()))
}

fn model_stress_row(prefix: &str, index: usize, event: &Value, payload: Value) -> Value {
    let ordinal = index + 1;
    json!({"id":format!("runtime_{prefix}_{ordinal}"),"eventTime":event["timestamp"],
        "symbol":event["symbol"],"side":event["side"],"payload":payload})
}

fn model_stress_clock(row: &Value) -> Option<DateTime<Utc>> {
    DateTime::parse_from_rfc3339(row["timestamp"].as_str()?).ok().map(|time|time.with_timezone(&Utc))
}

pub(in crate::recorded) fn accept(
    requirements: &Value,
    evaluated: usize,
    exits: usize,
    ledger: &str,
    trades: &Value,
    orders: &Value,
    verdict: &str,
) -> Value {
    let coverage = &requirements["coverage"];
    let mut checks = Vec::new();
    let check = |key, actual: &Value, expected: &Value, comparison| {
        let status = match actual.as_f64().zip(expected.as_f64()) {
            Some((actual, expected)) if (comparison == "minimum" && actual >= expected)
                || (comparison == "maximum" && actual <= expected) => "PASS",
            Some(_) if key != "closedTrades" => "FAIL",
            _ => "INSUFFICIENT",
        };
        json!({"key":key,"actual":actual,"expected":expected,"comparison":comparison,"status":status})
    };
    if coverage["risk"] == true {
        checks.push(check("riskEvaluations", &json!((evaluated > 0).then_some(evaluated)), &json!(1), "minimum"));
    }
    if coverage["exits"] == true {
        checks.push(check("exitEvents", &json!((exits > 0).then_some(exits)), &json!(1), "minimum"));
    }
    if coverage["fillsAndFees"] == true {
        checks.push(json!({"key":"fillsAndFees","actual":ledger,"expected":"PASS","comparison":"equals",
            "status":if ledger=="PASS" {"PASS"} else {"INSUFFICIENT"}}));
    }
    checks.push(check("closedTrades", &trades["closedTrades"], &requirements["minimumClosedTrades"], "minimum"));
    if let Some(expected) = requirements.get("maximumDrawdownRatio").filter(|value| !value.is_null()) {
        checks.push(check("maximumDrawdownRatio", &trades["maxDrawdownPct"], expected, "maximum"));
    }
    if let Some(expected) = requirements.get("minimumNetPnl").filter(|value| !value.is_null()) {
        checks.push(check("netPnl", &trades["totalPnl"], expected, "minimum"));
    }
    if let Some(expected) = requirements.get("maximumRejectionRatio").filter(|value| !value.is_null()) {
        let ratio = orders["orderEvents"].as_f64().filter(|count| *count > 0.0)
            .zip(orders["rejectedOrderEvents"].as_f64()).map(|(count, rejected)| rejected / count);
        checks.push(check("rejectionRatio", &json!(ratio), expected, "maximum"));
    }
    let status = if checks.iter().any(|check| check["status"] == "FAIL") {
        "FAIL"
    } else if checks.iter().any(|check| check["status"] == "INSUFFICIENT") {
        "INSUFFICIENT"
    } else {
        "PASS"
    };
    let diagnostic_only = ["risk", "exits", "fillsAndFees"].iter().any(|&key| coverage[key] != true);
    json!({"requirements":requirements,"status":status,"checks":checks,"diagnosticOnly":diagnostic_only,
        "completeExecutionAcceptance":status=="PASS" && !diagnostic_only,"scope":"SIMULATION_TASK_ONLY","diagnosticVerdict":verdict})
}

fn decimal(value: &Value) -> String {
    // Fixture report prose uses the shortest Python spelling of finite floats.
    value.to_string()
}

fn objective_description(objective: &str) -> &'static str {
    match objective {
        "increase_trade_count" => "increase executable trade activity while preserving risk and closed-trade diagnostics",
        "decrease_trade_count" => "reduce excessive executable trade activity without collapsing the replay sample",
        "optimize_ee_rules" => "optimize Exit Engine rule behavior and holding-time outcomes",
        "optimize_risk_rules" => "optimize Risk Policy gates and pass/block diagnostics",
        _ => DESCRIPTION,
    }
}

fn suggested_number(value: &Value) -> Option<f64> {
    value.as_f64().or_else(|| value.as_str()?.trim().parse().ok()).filter(|number| number.is_finite())
}

fn suggest_risk_patch(
    original: &Value, kind: &str, fields: &[&str], transform: impl Fn(f64) -> Value,
) -> Option<Value> {
    let mut patched = original.clone();
    let overlay = patched["schemaVersion"] == "strategy-risk-overlay.v3";
    let mut rules = patched.get_mut("rules")?;
    if !overlay {
        rules = rules.get_mut("preEntry")?;
    }
    for rule in rules.as_array_mut()? {
        let matches = if overlay { rule["ruleType"] == kind && rule["phase"] == "pre_trade" } else { rule["type"] == kind };
        if matches && let Some((field, value)) = fields.iter().find_map(|field| {
            suggested_number(&rule["params"][*field]).map(|value| (*field, value))
        }) {
            rule["params"][field] = transform(value);
            return Some(patched);
        }
    }
    None
}

fn suggested_next_sweep(input: &ReportInput, objective: &str) -> Value {
    let mut candidates = Vec::new();
    if matches!(input.replay, ReportReplay::SingleClock(_)) && objective != super::prop::OBJECTIVE {
        let risk = &input.spec.workflow["runtimeSpecs"]["riskSpec"];
        let increasing = objective == "increase_trade_count";
        if !increasing && let Some(guard) = input.spec.workflow["nodes"].as_array().into_iter().flatten()
            .find(|node| node["type"] == "risk.trend_guardrails" && node["enabled"] != false)
            && let Some(id) = guard["nodeId"].as_str()
        {
            for (field, suggestion, description, rationale) in [
                ("requireMtfAlignment", "suggested_require_mtf_alignment",
                    "Suggested comparable sweep: require configured multi-timeframe trend alignment.",
                    "Tests whether missing higher-timeframe confirmation is a strategy-quality issue rather than a downstream Risk-only throttle."),
                ("blockOnMissingHtf", "suggested_block_missing_htf_context",
                    "Suggested structural sweep: block entries when configured higher-timeframe context is missing.",
                    "Separates true trend-context availability from downstream order and runtime risk behavior."),
            ] {
                if guard["config"][field] != true {
                    candidates.push(json!({"id":suggestion,"description":description,"rationale":rationale,
                        "nodeOverrides":{(id):{(field):true}}}));
                }
            }
        }

        if matches!(objective, "balanced_activity" | "increase_trade_count" | "decrease_trade_count" | "optimize_risk_rules")
            && let Some(risk) = suggest_risk_patch(risk, "entry_location_gate",
                &["maxDistancePoints", "max_distance_points", "maxDistanceFromReference"],
                |value| json!(if increasing { value * 1.2 } else { (value * 0.8).max(0.0) }))
        {
            candidates.push(json!({
                "id":if increasing {"suggested_system_risk_looser_entry_location"} else {"suggested_system_risk_tighter_entry_location"},
                "description":if increasing {
                    "System-generated: widen entry-location distance by 20% to test whether Risk gating is suppressing valid entries."
                } else {
                    "System-generated: tighten entry-location distance by 20% to test whether late entries should be blocked earlier."
                },
                "runtimeSpecOverrides":{"riskSpec":risk},
            }));
        }
        if matches!(objective, "balanced_activity" | "decrease_trade_count" | "optimize_risk_rules")
            && risk["schemaVersion"] == "strategy-risk-overlay.v3"
            && let Some(risk) = suggest_risk_patch(risk, "daily_trade_limit", &["maxTradesPerDay", "max_trades_per_day"],
                |value| json!((value as i64).saturating_sub(1).max(1)))
        {
            candidates.push(json!({
                "id":"suggested_system_risk_lower_daily_trade_limit",
                "description":"System-generated: lower the Risk daily trade limit by one to measure sensitivity to trade-frequency control.",
                "runtimeSpecOverrides":{"riskSpec":risk},
            }));
        }
        let mut exit = input.spec.workflow["runtimeSpecs"]["eeSpec"].clone();
        if matches!(objective, "balanced_activity" | "increase_trade_count" | "decrease_trade_count" | "optimize_ee_rules")
            && let Some(rule) = exit["rules"].as_array_mut().and_then(|rules| rules.iter_mut().find(|rule| {
            matches!(rule["semantic"].as_str(), Some("hard_stop.atr_multiple" | "hard_stop.fixed_points" | "hard_stop.percent"))
                && rule["enabled"] != false
                && suggested_number(&rule["triggerParams"]["value"]).is_some_and(|value| value > 0.0)
        })) {
            let value = suggested_number(&rule["triggerParams"]["value"]).expect("validated stop");
            rule["triggerParams"]["value"] = json!(value * if increasing { 1.2 } else { 0.8 });
            candidates.push(json!({
                "id":if increasing {"suggested_system_ee_wider_hard_stop"} else {"suggested_system_ee_tighter_hard_stop"},
                "description":if increasing {
                    "System-generated: widen the EE hard-stop distance by 20% to test whether exits are cutting trade activity too early."
                } else {"System-generated: tighten the EE hard-stop distance by 20% to test downside-control sensitivity."},
                "runtimeSpecOverrides":{"eeSpec":exit},
            }));
        }
        for candidate in &mut candidates {
            candidate["generatedBy"] = json!("simulation_runner.suggested_next_sweep");
            if candidate.get("rationale").is_none() {
                candidate["rationale"] = json!("RuntimeSpec sensitivity candidate retained as execution/risk context, not as the primary signal-quality fix.");
            }
        }
    }
    let selection = match objective {
        "increase_trade_count" => "increase_trade_count_first",
        "decrease_trade_count" => "decrease_trade_count_first",
        "optimize_ee_rules" => "exit_engine_quality_first",
        "optimize_risk_rules" => "risk_policy_quality_first",
        _ => "comparable_sample_first",
    };
    json!({"available":!candidates.is_empty(),"selectionPolicy":selection,"source":"simulation_runner","candidates":candidates})
}

pub(in crate::recorded) fn runtime_baseline(report: &Value) -> Value {
    let signal = &report["signalDiagnostics"]["metrics"];
    let order = &report["orderDiagnostics"];
    let trade = &report["tradeDiagnostics"]["baseline"];
    let mut baseline = json!({
        "tradeCount": trade["closedTrades"], "totalPnl": trade["totalPnl"], "netPnl": trade["totalPnl"],
        "commission": trade["commission"], "signalCount": signal["signalCount"],
        "signalFrequency": signal["avgSignalsPerDay"], "trendFlipRate": signal["trendFlipRate"],
        "assumedSlippage": order["avgExpectedSlippage"], "orderEvents": order["orderEvents"],
    });
    if signal["targetSignalsPerDay"].is_number() {
        baseline["targetSignalFrequency"] = signal["targetSignalsPerDay"].clone();
    }
    json!({
        "sourceType":"simulation", "sourceId":report["runId"], "workflowId":report["workflow"]["workflowId"],
        "workflowVersion":report["workflow"]["workflowVersion"], "generatedAt":report["generatedAt"],
        "baseline":baseline, "summary":{
            "window":report["window"], "verdict":report["verdict"], "confidenceScore":report["confidenceScore"],
            "signalMetrics":signal, "orderMetrics":order, "tradeMetrics":trade,
        },
    })
}

pub(in crate::recorded) fn conclusions(
    signal: &Value,
    orders: &Value,
    trades: &Value,
    verdict: &str,
    coverage: &Value,
    downgraded: bool,
    acceptance: &Value,
) -> (Value, Value) {
    let label = match verdict {
        "ready" => "ready for paper deployment",
        "watch" => "needs monitoring before deployment",
        _ => "not ready for deployment",
    };
    let target = signal["targetSignalsPerDay"].as_f64().filter(|target| *target > 0.0);
    let target_text = match target {
        Some(_) if signal["targetSignalsComparable"] == true => {
            format!(" versus configured signal target {}", decimal(&signal["targetSignalsPerDay"]))
        }
        Some(_) => format!("; reference {} is informational only because {}", decimal(&signal["targetSignalsPerDay"]),
            signal["targetSignalsCompatibility"].as_str().unwrap_or_default()),
        None => "; no explicit signal-frequency target is configured".to_owned(),
    };
    let reference = orders["referenceOrdersPerDay"].as_f64().filter(|value| *value > 0.0);
    let order_reference_text = if reference.is_some() {
        format!(" versus backtest order reference {} orders/day", decimal(&orders["referenceOrdersPerDay"]))
    } else {
        " with no matched backtest order reference".to_owned()
    };
    let summary = json!([
        format!(
            "Deployment-readiness verdict is {label}; the replay emitted {} actual signal event(s), averaging {} per day{target_text}.",
            signal["signalCount"],
            decimal(&signal["avgSignalsPerDay"])
        ),
        format!(
            "Order simulation produced {} order candidate(s): {} simulated and {} rejected, averaging {} candidates/day{order_reference_text}.",
            orders["orderEvents"],
            orders["simulatedOrderEvents"],
            orders["rejectedOrderEvents"],
            decimal(&orders["avgOrdersPerDay"])
        ),
        format!(
            "Closed-trade ledger produced {} trade(s), annualized to {} trades/year, with total PnL {} using bar_close_exit_ledger.",
            trades["closedTrades"],
            decimal(&trades["tradesPerYear"]),
            decimal(&trades["totalPnl"])
        ),
        "No parameter candidates were configured, so unselected parameter suggestions are next experiments rather than verified conclusions."
    ]);
    let mut recommendations = Vec::new();
    let priority = if acceptance["diagnosticVerdict"] == "not_ready" {"high"} else {"medium"};
    let more_trades = signal["optimizationObjective"] == "increase_trade_count";
    if let Some((avg, reference)) = orders["avgOrdersPerDay"].as_f64().zip(reference) {
        let ratio = avg / reference;
        let avg = json!(round(avg,4));
        let reference = json!(round(reference,4));
        if (more_trades && ratio < 0.95) || ratio > 1.25 {
            let change = if ratio > 1.25 {
                "Reduce executable order frequency only through candidates that preserve closed-trade quality."
            } else {
                "Increase executable order frequency only through replay-verified signal, Risk, EE, or Order candidates."
            };
            recommendations.push(json!({"scope":"strategy.orderActivity","priority":priority,"change":change,
                "reason":format!("Simulation produced {avg} orders/day versus backtest reference {reference} orders/day. No parameter candidates were verified in this run."),
                "recommendationType":"verified_or_next_experiment"}));
        } else if ratio < 0.75 {
            recommendations.push(json!({"scope":"simulation.riskExitOrderFlow","priority":priority,
                "change":"Inspect Risk, flat-position gating, and EE state handling before treating low simulated PnL as a strategy conclusion.",
                "reason":format!("Simulation produced only {avg} orders/day versus backtest reference {reference} orders/day."),
                "recommendationType":"diagnostic_required"}));
        }
    }
    if signal["targetSignalsComparable"] == true && signal["excessSignalRatio"].as_f64().is_some_and(|ratio| ratio > 0.25) {
        recommendations.push(json!({"scope":"strategy.signalPolicy","priority":priority,
            "change":"Reduce signal frequency, but do not directly apply unbalanced strict-score candidates without additional sweep points.",
            "reason":format!("Baseline replay produced {} signals/day versus target {}. No parameter candidates were verified in this run.",
                decimal(&signal["avgSignalsPerDay"]),decimal(&signal["targetSignalsPerDay"])),
            "recommendationType":"next_experiment_recommendation"}));
    }
    if signal["directionAlternationRate"].as_f64().unwrap_or(0.0) >= 0.28 {
        recommendations.push(json!({"scope":"strategy.trendFilter","priority":"high",
            "change":"Test ADX threshold, minBarsConfirm, slopeLookback, and multi-timeframe confirmation candidates.",
            "reason":format!("Baseline trend flip rate is {}, indicating unstable direction changes in historical replay.",decimal(&signal["trendFlipRate"])),
            "recommendationType":"next_experiment_recommendation"}));
    }
    if signal["signalCount"] == 0 {
        recommendations.push(json!({"scope":"strategy.signalPolicy","priority":"medium",
            "change":"Review TrendTracker signal thresholds and run a parameter sweep before drawing Risk/EE/Order conclusions.",
            "reason":"The selected historical window produced zero replayed signal events, so downstream Risk, Exit Engine, and Order behavior could not be meaningfully evaluated.",
            "recommendationType":"verified_conclusion"}));
    }
    if coverage.as_f64().unwrap_or_default() < 1.0 {
        recommendations.push(json!({"scope":"riskPolicy","priority":"high",
            "change":"Expose or wire Risk evaluator outputs into simulation replay before relying on Risk pass/block conclusions.",
            "reason":format!("Risk evaluator coverage is {}; missing events are not treated as verified allows.",decimal(coverage)),"recommendationType":"implementation_required"}));
    }
    if recommendations.is_empty() {
        recommendations.push(json!({"scope":"simulation","priority":"low","change":"Baseline replay is within configured signal/execution thresholds for the tested window.",
            "reason":"No high-priority signal or execution pressure was detected from replay-backed diagnostics.","recommendationType":"verified_conclusion"}));
    }
    if downgraded {
        recommendations.push(json!({"priority":"high","category":"task_acceptance","summary":"This task has not satisfied its frozen acceptance requirements.",
            "evidence":take_fields(acceptance,&["status","checks"])}));
    }
    (summary, json!(recommendations))
}

pub(super) fn build(
    input: &ReportInput,
    sources: &Sources,
    trades: &[Trade<'_>],
    data: &Data,
    request: &Value,
    window: Value,
    trace: &Value,
    capture_orders: bool,
) -> Result<(Value,Option<Vec<Value>>)> {
    let full_execution = request["execution"]
        .as_object()
        .expect("simulation request execution");
    let execution = Value::Object(
        full_execution
            .iter()
            .filter(|(_, value)| !value.is_null())
            .map(|(key, value)| (key.clone(), value.clone()))
            .collect(),
    );
    let audit = Audit::build(input, sources, trades, request, &execution, capture_orders)?;
    let days = window_days(input);
    let non_entry = match &input.replay {
        ReportReplay::MarketMomentum { .. } => 0,
        ReportReplay::SingleClock(report) => report.signals.exits + report.signals.unclassified,
    };
    let model = input.spec.model_report.as_ref().map(|model| &model.diagnostics);
    let (trading_year, calendar_year) = if input.spec.crypto_market.is_some() {
        (input.spec.annual_days(), input.spec.annual_days())
    } else { (TRADING_YEAR, YEAR) };
    let mut signal = model.map_or_else(|| signals(sources, days, non_entry, trading_year, calendar_year),
        |diagnostics| diagnostics["signalMetrics"].clone());
    let objective = request["optimizationObjective"].as_str().unwrap_or(OBJECTIVE);
    let description = objective_description(objective);
    let target = set_signal_target(&mut signal, request, days);
    let risk = model.map_or_else(|| risk(&audit), |diagnostics| without_keys(&diagnostics["riskDiagnostics"], &["status"]));
    let evaluated = risk["evaluatedEvents"].as_u64().expect("risk evaluation count") as usize;
    let mut order = model.map_or_else(|| orders(audit.checked, audit.not_filled, days, audit.preview_totals, trading_year, calendar_year),
        |diagnostics| without_keys(&diagnostics["orderDiagnostics"], &["status", "model"]));
    let mut order_gap = None;
    let mut order_gap_ratio = None;
    set_order_reference(&mut order, input.spec.simulation_order_reference.as_ref());
    if let Some(reference) = &input.spec.simulation_order_reference {
        let average = order["avgOrdersPerDay"].as_f64().expect("observed order frequency");
        let gap = round(average - reference.value, 4);
        order_gap = Some(gap);
        order_gap_ratio = Some(round(gap / reference.value, 4));
    }
    let mut trade = trade_metrics(input, trades, data, days);
    if model.is_some() {
        trade.as_object_mut().expect("trade metrics object").remove("drawdownBasis");
        trade["maxDrawdownPct"] = json!(round(data.closed_drawdown / input.spec.initial_cash, 6));
    }
    let exit = model.map_or_else(|| json!({"exitEvents":trace["counts"]["EE_DECISION"].as_u64().unwrap_or(0),
        "countBasis":"native_held_position_checks"}), |diagnostics| without_keys(&diagnostics["exitDiagnostics"], &["status"]));
    let exit_count = exit["exitEvents"].as_u64().expect("exit diagnostics count") as usize;
    let n = trades.len();
    let mut settled_quantities = BTreeMap::<_, f64>::new();
    for trade in trades {
        *settled_quantities.entry((trade.fill.source, trade.fill.source_occurrence)).or_default() +=
            trade.row["quantity"].as_f64().expect("validated settlement quantity");
    }
    let closed_positions = settled_quantities.len();
    let minimum_fill = settled_quantities.values().copied().reduce(f64::min);
    let maximum_fill = settled_quantities.values().copied().reduce(f64::max);
    let has_fills = n > 0;
    let totals_match =
        |field: &str, total: f64| (trade[field].as_f64().unwrap_or(f64::NAN) - total).abs() <= 0.01;
    let closed_without_fill = audit.geometry_rejected + audit.portfolio_cancellations;
    let admission_complete = closed_without_fill == 0;
    let entry_fills = &input.facts.execution.entries;
    let quantities_match = has_fills && entry_fills.iter().all(|fill| {
        settled_quantities.get(&(fill.source,fill.source_occurrence)).is_none_or(|quantity|
            (quantity - fill.quantity).abs() <= f64::max(1e-8, quantity.abs().max(fill.quantity.abs()) * 1e-9))
    });
    let legacy_checks = json!({"causalAdmissionComplete":admission_complete,
        "allOrdersClosed":has_fills && admission_complete && closed_positions == entry_fills.len(),"filledQuantitiesMatch":quantities_match,
        "perTradeFeesMatch":has_fills,"perTradeNetPnlMatches":has_fills,"aggregateNetPnlMatches":totals_match("totalPnl",data.net_sum),
        "aggregateFeesMatch":totals_match("commission",data.fees)});
    let passed = legacy_checks
        .as_object()
        .expect("ledger checks")
        .values()
        .all(|value| value == true);
    let reconciliation = if passed { "PASS" } else { "INSUFFICIENT" };
    let causal_complete = audit.causal["status"] == "PASS";
    let causal_contradiction = audit.causal["status"] == "FAIL";
    let empty_execution = causal_complete && entry_fills.is_empty() && !has_fills;
    let ledger_checks = if empty_execution {
        Value::Object(
            legacy_checks
                .as_object()
                .expect("zero-fill checks")
                .keys()
                .map(|k| (k.clone(), json!(true)))
                .collect(),
        )
    } else {
        legacy_checks.clone()
    };
    let acceptance_req = &request["acceptanceRequirements"];
    let flip = signal["directionAlternationRate"]
        .as_f64()
        .expect("direction pressure");
    let slippage = order["avgExpectedSlippage"]
        .as_f64()
        .expect("slippage pressure");
    let slippage_pressure = (slippage / 10.0).min(1.0);
    let mut components = Vec::new();
    let mut pressure = 0.0;
    if let Some(target) = target {
        let average = signal["avgSignalsPerDay"].as_f64().expect("observed average frequency");
        let target_pressure = (average - target).abs() / target;
        pressure += target_pressure;
        components.push(json!({
            "key":"signal_target_deviation_pressure","value":round(target_pressure,4),
            "reason":format!("avgSignalsPerDay {} versus target {}", json!(round(average,4)), json!(round(target,4))),
        }));
    }
    if let Some(reference) = &input.spec.simulation_order_reference && reference.comparable {
        let average = order["avgOrdersPerDay"].as_f64().expect("observed average order frequency");
        let order_pressure = (average - reference.value).abs() / reference.value;
        pressure += order_pressure;
        components.push(json!({
            "key":"order_frequency_pressure","value":round(order_pressure,4),
            "reason":format!("avgOrdersPerDay {} versus backtestOrdersPerDay {}", json!(round(average,4)), json!(round(reference.value,4))),
        }));
    }
    pressure += flip;
    pressure += slippage_pressure;
    components.extend([
        json!({"key":"direction_alternation_pressure","value":round(flip,4),
            "reason":"direction alternation is counted only for raw signal sequences"}),
        json!({"key":"execution_slippage_pressure","value":round(slippage_pressure,4),
            "reason":format!("avgExpectedSlippage {} divided by 10.0",json!(round(slippage,4)))}),
    ]);
    let no_signals = signal["signalCount"] == 0;
    let diagnostic_verdict = if pressure >= 1.0 {
        "not_ready"
    } else if pressure >= 0.35 || no_signals {
        "watch"
    } else {
        "ready"
    };
    let raw_confidence = 0.86 - pressure * 0.16;
    let mut confidence = round(raw_confidence.clamp(0.45, 0.92), 2);
    if no_signals {
        confidence = confidence.min(0.58);
    }
    let confidence_model = json!({"meaning":"confidence_in_verdict_not_deployment_probability","formula":"clamp(0.86 - readinessPressure * 0.16, 0.45, 0.92)",
        "readinessPressure":round(pressure,4),"rawConfidence":round(raw_confidence,4),"finalConfidence":confidence,"components":components});
    let (prop_evaluation, prop_monte_carlo, prop_optimization) =
        super::prop::simulation(trades, request, input.spec.initial_cash);
    let evaluation_verdict = match prop_evaluation["status"].as_str() {
        Some("passed") => "ready",
        Some("failed") => "not_ready",
        Some(_) => "watch",
        None => diagnostic_verdict,
    };
    let acceptance = accept(
        acceptance_req,
        evaluated,
        exit_count,
        reconciliation,
        &trade,
        &order,
        evaluation_verdict,
    );
    let verdict = if acceptance["status"] == "FAIL" {
        "not_ready"
    } else if evaluation_verdict == "ready" && acceptance["completeExecutionAcceptance"] != true {
        "watch"
    } else {
        evaluation_verdict
    };
    let summary_verdict = if verdict != evaluation_verdict { verdict } else { diagnostic_verdict };
    let recommendation_verdict = if prop_evaluation.is_null() { verdict } else { diagnostic_verdict };
    let (mut summary, recommendations) = conclusions(
        &signal, &order, &trade, recommendation_verdict, &risk["coverage"],
        verdict != evaluation_verdict, &acceptance,
    );
    if summary_verdict != recommendation_verdict {
        (summary, _) = conclusions(&signal, &order, &trade, summary_verdict, &risk["coverage"], false, &acceptance);
    }
    let (template_ids, stages) = analysis_templates(request);
    let template_id = if template_ids.len() > 1 { "all_templates" } else { template_ids[0] };
    let staged: Vec<_> = stages.iter().map(|(stage, scope)| json!({
        "stageId":stage,"status":if *stage == SWEEP.0 {"not_configured"} else {"completed"},
        "templateIds":template_ids,"scope":scope,
    })).collect();
    let (annual, unavailable_reason) = match data.days.last().and_then(|row| row["equity"].as_f64()) {
        Some(0.0) => (Some(-1.0), None),
        Some(equity) if equity > 0.0 => annualized_growth_with_year(input.spec.initial_cash, equity, data.days.len(), input.spec.annual_days()),
        _ => (None, None),
    };
    let mut display = json!({"tradingDays":data.days.len(),"annualizedReturn":annual,
        "riskEnabled":input.spec.workflow["runtimeSpecs"]["riskSpec"].as_object().is_some_and(|spec|!spec.is_empty() && spec.get("enabled")!=Some(&json!(false)))});
    if let Some(reason) = unavailable_reason {
        display["annualizedReturnUnavailableReason"] = json!(reason);
    }
    let trade_rows: Vec<_> = trades.iter().map(|row| &row.row).collect();
    let mut report_request = take_fields(request, &["workflowId", "workflowVersion", "symbols", "timeframe", "timeframes",
        "startTime", "endTime", "execution", "marketDataSnapshotLocator", "marketDataAdjustmentView"]);
    if request["workerContext"]["__cloudStudyDataPolicy__"] == "OBSERVED_SOURCE_BARS_V1" {
        report_request["workerContext"] = take_fields(&request["workerContext"],
            &["__cloudStudyDataPolicy__", "__cloudStudyOperationId__"]);
        report_request["dataSource"] = take_fields(&request["dataSource"], &["type", "requireCompleteCoverage"]);
        report_request["marketDataSourceBindings"] = request["marketDataSourceBindings"].clone();
    }
    let activity = json!({"signalActivity":take_fields(&signal,&["signalCount","avgSignalsPerDay","targetSignalsPerDay","targetSignalsSource","optimizationObjective","primaryObjective"]),
        "orderActivity":decorate(&take_fields(&order,&["orderEvents","avgOrdersPerDay","annualizedOrders","referenceOrdersPerDay","referenceOrdersSource","referenceComparable","referenceCompatibility"]),
           json!({"ordersPerDayDelta":order_gap,"ordersPerDayDeltaRatio":order_gap_ratio})),
        "tradeActivity":decorate(&take_fields(&trade,&["closedTrades","tradesPerYear","source","pricingModel"]),
           json!({"avgClosedTradesPerDay":round(trade["tradesPerYear"].as_f64().expect("trades/year")/TRADING_YEAR,4)})),"candidateComparisons":[]});
    let mut report = json!({"runId":input.spec.run_id,"workflow":{"workflowId":request["workflowId"],"workflowVersion":request["workflowVersion"],"name":input.spec.workflow["name"]},
        "window":decorate(&window,json!({"symbols":request["symbols"],"timeframes":request["timeframes"],"primaryBars":input.facts.execution.bars})),
        "template":{"templateId":template_id,"templateIds":template_ids,"stages":stages.iter().map(|(stage,_)|stage).collect::<Vec<_>>(),"executionModel":"single_run_consolidated_experiments",
          "optimizationObjective":objective,"primaryObjective":description,"taskTemplateId":request["taskTemplateId"],"taskTemplateVersion":request["taskTemplateVersion"],
          "taskTemplateHash":request["taskTemplateHash"],"feeProfileId":execution["feeProfileId"]},"verdict":verdict,"confidenceScore":confidence,"displayMetrics":display,"stageSummaries":staged,
        "signalDiagnostics":{"status":"completed","summary":summary,"metrics":signal,
          "baseline":{"experimentId":"baseline","label":if input.spec.request.is_some() {"Current configuration baseline"} else {"Baseline"},"kind":"baseline","signalMetrics":signal,"riskMetrics":risk,"orderMetrics":order,"tradeMetrics":trade,"warnings":[]},
          "candidateComparisons":[],"suggestedNextSweep":suggested_next_sweep(input, objective),
          "confidenceModel":confidence_model,"trackedMetrics":["signalCount","avgSignalsPerDay","targetSignalsPerDay","excessSignalRatio","directionAlternationRate","directionRepeatRate","trendStabilityAssessment"]},
        "riskDiagnostics":decorate(&risk,json!({"status":if evaluated>0 {"completed"}else{"incomplete_evaluator_coverage"}})),
        "exitDiagnostics":decorate(&exit,json!({"status":"observed_from_signals"})),"orderDiagnostics":decorate(&order,json!({"status":"completed","model":"sim_service.estimate"})),
        "tradeDiagnostics":{"status":trade["status"],"baseline":trade,"candidateComparisons":[],"sampleTrades":&trade_rows[..n.min(20)],"source":"simulation_trade_ledger","pricingModel":"bar_close_exit_ledger"},
        "recommendations":recommendations,"runtimeParityShadow":null,"executionLedgerEvidence":{"schemaVersion":"simulation-execution-ledger.v2",
            "status":if causal_contradiction {"FAIL"} else if !causal_complete {"INSUFFICIENT"} else if passed || empty_execution {"PASS"} else {"FAIL"},
            "checks":ledger_checks,"missing":if causal_complete || causal_contradiction {json!([])} else {json!(["incomplete_native_causal_population"])},
            "reasons":if causal_contradiction {json!(["contradictory_native_causal_population"])}
                else if causal_complete && !passed && !empty_execution {json!(["native_ledger_conservation_or_economics_mismatch"])} else {json!([])},
            "emptyExecution":empty_execution,
            "source":"native_simulation_order_and_trade_ledgers","scope":"INTERNAL_LEDGER","crossRunnerParity":false},
        "causalEvidence":audit.causal,"feeDiagnostics":{"scheduleVersion":execution["feeProfileId"],"commission":data.fees,"grossPnl":data.gross,"netPnl":data.net_sum,"checksPassed":has_fills},
        "fillDiagnostics":{"fillProfileId":execution["fillProfileId"],"fillModel":execution["fillModel"],"minFillQuantity":minimum_fill,"maxFillQuantity":maximum_fill,
             "closedPositions":closed_positions,"orderCount":entry_fills.len() + closed_without_fill,
             "estimatedOrderCount":audit.checked,"unfilledCandidateCount":audit.not_filled - closed_without_fill,
             "partialExitCount":n-closed_positions,"calibrated":false},
        "eventReconciliation":{"status":reconciliation,"checks":legacy_checks,"source":"native_simulation_order_and_trade_ledgers","scope":"INTERNAL_LEDGER","crossRunnerParity":false},
        "accountRuleLedger":audit.account,"request":report_request,
        "tradeList":trade_rows,"acceptance":acceptance,"execution":execution,"activityDiagnostics":activity,
        "propFirmEvaluation":prop_evaluation,"propFirmMonteCarlo":prop_monte_carlo,"propFirmOptimization":prop_optimization});
    if model.is_some() {
        let estimates = order["simulatedOrderEvents"].as_u64().unwrap_or(0);
        report["fillDiagnostics"]["estimatedOrderCount"] = json!(estimates);
        report["fillDiagnostics"]["unfilledCandidateCount"] = json!(estimates.saturating_sub(entry_fills.len() as u64));
    }
    if data.research_session {
        report["sessionEquityContract"] = data.day_contract.clone();
        report["curves"] = json!({"sessionEquity":data.days});
    } else {
        report["sessionEquityContract"] = json!({"status":"UNAVAILABLE","reason":"native_session_recording_unavailable"});
        report["curves"] = json!({"dataDayEquity":data.days});
        report["dataDayEquityContract"] = data.day_contract.clone();
    }
    Ok((report,audit.orders))
}

fn without_keys(value: &Value, keys: &[&str]) -> Value {
    let mut filtered = value.as_object().expect("model diagnostics object").clone();
    for key in keys {
        filtered.remove(*key);
    }
    Value::Object(filtered)
}
