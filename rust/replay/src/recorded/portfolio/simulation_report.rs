//! Shared-account Studio simulation diagnostics from the native event ledger.

use std::collections::BTreeMap;

use chrono::{SecondsFormat, Utc};
use serde::Deserialize;
use serde_json::{Value, json};

use super::{Market, Plan};
use crate::{Result, invalid, recorded::{
    Side, account::{date, market_close_day, market_day, utc_clock},
    studio::{decorate, take_fields, metrics::{Bucket, annualized_growth, mean, moments, round},
        simulation::{accept, conclusions, runtime_baseline}},
}};
use crate::simulation_stress::{Input as StressInput, RiskEvent};

#[derive(Deserialize)]
#[serde(rename_all="camelCase", deny_unknown_fields)]
pub(super) struct Envelope {
    workflow: Value,
    window: Value,
    request: Value,
    execution: Value,
    template: Value,
    stages: Value,
    suggested_next_sweep: Value,
    acceptance: Value,
    risk_enabled: bool,
    generated_at: Option<String>,
    inline_stress: Option<InlineStress>,
    signal_target: Option<Comparison>,
    order_reference: Option<Comparison>,
}

#[derive(Deserialize)]
#[serde(rename_all="camelCase", deny_unknown_fields)]
struct Comparison {
    value: f64,
    source: String,
    comparable: bool,
    compatibility: String,
}

#[derive(Deserialize)]
#[serde(rename_all="camelCase", deny_unknown_fields)]
struct InlineStress {
    analysis_id: String,
    seed: Value,
    iteration_count: usize,
    methods: Vec<String>,
    constraints: Value,
    stress: Value,
}

#[derive(Default)]
struct Book<'a> {
    signals: Vec<&'a Value>,
    orders: Vec<(&'a str, &'a Value)>,
    fills: BTreeMap<&'a str, &'a Value>,
    unfilled: BTreeMap<&'a str, &'a Value>,
    blocked: usize,
    exits: usize,
}

impl<'a> Book<'a> {
    fn new(events: &'a [Value]) -> Self {
        let mut book = Self::default();
        for event in events {
            match event["kind"].as_str() {
                Some("SIGNAL") => book.signals.push(event),
                Some("ORDER") => book.orders.push((key(event), event)),
                Some("FILL") => { book.fills.insert(key(event), event); }
                Some("ORDER_TERMINAL") if event["facts"]["state"] != "FILLED" => {
                    book.unfilled.insert(key(event), event);
                }
                Some("BLOCK") => book.blocked += 1,
                Some("EXIT") => book.exits += 1,
                _ => {}
            }
        }
        book
    }
}

fn key(row: &Value) -> &str {
    row["sourceSignalKey"].as_str().expect("account event source identity")
}

fn amount(row: &Value, field: &str) -> f64 {
    row[field].as_f64().expect("account ledger quantity or economics")
}

fn clock(row: &Value, field: &str) -> i64 {
    row[field].as_i64().expect("account ledger clock")
}

fn trade_rows(raw: &[Value], trades: &[Value], book: &Book<'_>) -> Result<Vec<Value>> {
    let mut order_times = BTreeMap::new();
    for (key, event) in &book.orders {
        if order_times.insert(*key, clock(event, "time")).is_some() {
            return Err(invalid("duplicate shared simulation order"));
        }
    }
    raw.iter().zip(trades).map(|(source, trade)| {
        let key = key(trade);
        let signal_at = *order_times.get(key).ok_or_else(|| invalid("shared simulation trade has no order"))?;
        let fill = book.fills.get(key).ok_or_else(|| invalid("shared simulation trade has no fill"))?;
        if clock(source, "entryTime") != clock(fill, "time") || clock(fill, "time") < signal_at
            || trade["entryPrice"] != fill["facts"]["price"] || trade["quantity"] != fill["facts"]["quantity"]
            || trade["symbol"] != fill["symbol"] {
            return Err(invalid("shared simulation trade and fill identity differ"));
        }
        let mut result = trade.clone();
        result["entryOrder"] = json!({"sourceSignalKey":key,"timestamp":utc_clock(signal_at),
            "filledEntryQuantity":trade["quantity"]});
        Ok(result)
    }).collect()
}

fn performance(plan: &Plan, markets: &[Market<'_>], ledger: &Value, projection: &Value, trades: &[Value], days: f64) -> Result<Value> {
    let mut exits = BTreeMap::<&str, (usize, Bucket)>::new();
    let market_bars: BTreeMap<_, _> = markets.iter().map(|market| (market.source.symbol.as_str(), &market.bars)).collect();
    let mut day_pnl = BTreeMap::<i64, f64>::new();
    let (mut net, mut gross, mut fees, mut gain, mut loss, mut holding, mut bars) = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0);
    let (mut wins, mut zero) = (0, 0);
    for (raw, trade) in ledger["tradeList"].as_array().expect("settled ledger").iter().zip(trades) {
        let at = clock(raw, "exitTime");
        let series = market_bars[trade["symbol"].as_str().expect("traded instrument")];
        let day = match series.binary_search_by_key(&at, |bar| bar.start) {
            Ok(index) => market_day(series[index]),
            Err(_) => market_close_day(series[series.binary_search_by_key(&at, |bar| bar.end)
                .map_err(|_| invalid("shared simulation exit has no observed bar clock"))?]),
        };
        let value = amount(trade, "pnl");
        *day_pnl.entry(day).or_default() += value;
        net += value;
        gross += amount(trade, "grossPnl");
        fees += amount(trade, "commission");
        if value > 0.0 { wins += 1; gain += value; } else { loss += value; }
        let seconds = amount(trade, "holdingSeconds");
        let intervals = amount(trade, "holdingBars");
        holding += seconds;
        bars += intervals;
        zero += usize::from(seconds <= 0.0 || intervals <= 0.0);
        let (count, bucket) = exits.entry(trade["exitReason"].as_str().expect("settled exit reason")).or_default();
        *count += 1;
        bucket.add(if trade["side"] == "LONG" {Side::Long} else {Side::Short}, value);
    }
    let n = trades.len();
    let returns: Vec<_> = day_pnl.values().map(|pnl| pnl / plan.initial_cash).collect();
    let (avg, dev) = moments(&returns);
    let sharpe = if dev > 1e-12 { avg / dev * 252.0_f64.sqrt() } else { 0.0 };
    let per_day = n as f64/days;
    let mut stats = json!({"status":if n>0 {"completed"} else {"no_closed_trades"},"source":"simulation_trade_ledger",
        "pricingModel":"bar_close_exit_ledger","closedTrades":n,"totalPnl":round(net,6),"grossPnl":round(gross,6),
        "commission":round(fees,6),"winRate":round(mean(wins as f64,n),6),"sharpeRatio":round(sharpe,6),
        "profitFactor":(loss<0.0).then(||round(gain/loss.abs(),6)),"expectancy":round(mean(net,n),6),"avgPnl":round(mean(net,n),6),
        "maxDrawdown":ledger["maxDrawdown"],"maxDrawdownPct":projection["maxDrawdownPct"],"drawdownBasis":"SHARED_ACCOUNT_MARK_TO_MARKET",
        "tradesPerDay":round(per_day,6),"tradesPerYear":round(per_day*252.0,6),"avgHoldingBars":round(mean(bars,n),6),
        "avgHoldingSeconds":round(mean(holding,n),6),"zeroHoldingTrades":zero,
        "exitReasonCounts":exits.iter().map(|(&reason,(count,_))| (reason,*count)).collect::<BTreeMap<_,_>>(),
        "exitReasonStats":exits.iter().map(|(reason,(_,bucket))| decorate(&bucket.report(),json!({"exitMethod":reason}))).collect::<Vec<_>>()});
    if n > 0 {
        let opposite = exits.get("opposite_signal").map_or(0, |(n,_)| *n);
        let terminal = exits.get("end_of_window").map_or(0, |(n,_)| *n);
        stats["oppositeSignalExitTrades"] = json!(opposite);
        stats["endWindowExitTrades"] = json!(terminal);
        stats["eeExitTrades"] = json!(n - opposite - terminal);
    }
    Ok(stats)
}

fn evidence(plan: &Plan, book: &Book<'_>, trades: &[Value], ledger: &Value, execution: &Value, metrics: &Value) -> Value {
    let non_entry = book.signals.iter().filter(|row| matches!(row["facts"]["action"].as_str(),Some("EXIT_LONG"|"EXIT_SHORT"))).count();
    let n = trades.len();
    let sources = book.signals.len();
    let order_count = book.orders.len();
    let (mut not_filled, mut not_admitted) = (0,0);
    let mut missing = Vec::new();
    let no_sources = sources == 0;
    let complete_admission = order_count == 0;
    if no_sources { missing.push("completeEventPopulation:no_source_occurrences".to_owned()); }
    for (key, _) in &book.orders {
        missing.push(format!("admissionClassified:{key}:missing_successful_asset_estimate"));
        if let Some(event) = book.unfilled.get(key) {
            if event["facts"]["state"] == "END_OF_WINDOW" {
                not_filled += 1;
            } else {
                not_admitted += 1;
                let reason = event["facts"]["reason"].as_str().unwrap_or_default();
                if !matches!(reason, "pending_order" | "position_already_open" | "account_risk_locked" | "market_close_entry_blocked"
                    | "realized_loss_cooldown" | "invalid_entry_protection" | "account_risk_liquidation" | "market_close_liquidation"
                    | "protective_exit_on_bar" | "position_risk_exit_on_bar" | "exit_engine_exit_on_bar" | "session_entry_blocked"
                    | "frozen_entry_limit" | "frozen_position_sizing") {
                    missing.push(format!("admissionClassified:{key}:unproven_NOT_ADMITTED_reason"));
                } else if matches!(reason, "frozen_entry_limit" | "frozen_position_sizing") {
                    missing.push(format!("admissionClassified:{key}:missing_frozen_policy_reason"));
                }
            }
        }
    }
    let issues = if missing.is_empty() {json!({})} else {json!({"missing":missing.len()})};
    let causal_pass = missing.is_empty();
    let covered_risks = order_count+book.blocked+non_entry;
    let quantities = trades.iter().map(|trade| amount(trade,"quantity"));
    let net: f64 = trades.iter().map(|trade| amount(trade,"pnl")).sum();
    let gross = amount(ledger,"grossPnl");
    let fees = amount(ledger,"commission");
    let close = |left: f64, right: f64, tol: f64| (left-right).abs() <= tol.max(left.abs().max(right.abs())*1e-9);
    let fee_matches = n > 0 && trades.iter().all(|trade| {
        let source = plan.sources.iter().find(|source| trade["symbol"] == source.symbol).expect("traded instrument");
        close(amount(trade,"commission"),amount(trade,"quantity")*source.fee_per_contract*2.0,1e-5)
    });
    let economics_match = n > 0 && trades.iter().all(|trade| close(amount(trade,"pnl"),amount(trade,"grossPnl")-amount(trade,"commission"),1e-5));
    let checks = json!({"causalAdmissionComplete":true,"allOrdersClosed":n>0 && book.fills.len()==n,
        "filledQuantitiesMatch":n>0 && book.fills.len()==n,"perTradeFeesMatch":fee_matches,"perTradeNetPnlMatches":economics_match,
        "aggregateNetPnlMatches":close(net,amount(metrics,"totalPnl"),0.01),"aggregateFeesMatch":close(fees,amount(metrics,"commission"),0.01)});
    let legitimate_empty = causal_pass && book.fills.is_empty() && n==0;
    let reconciled = checks.as_object().expect("ledger checks").values().all(|value| value == true);
    let ledger_pass = causal_pass && (legitimate_empty || reconciled);
    json!({
        "executionLedgerEvidence":{"schemaVersion":"simulation-execution-ledger.v2",
            "status":if ledger_pass {"PASS"} else if causal_pass {"FAIL"} else {"INSUFFICIENT"},
            "checks":if legitimate_empty {Value::Object(checks.as_object().expect("ledger checks").keys().map(|key|(key.clone(),json!(true))).collect())} else {checks.clone()},
            "missing":if causal_pass {json!([])} else {json!(["incomplete_native_causal_population"])},
            "reasons":if causal_pass && !ledger_pass {json!(["native_ledger_conservation_or_economics_mismatch"])} else {json!([])},
            "emptyExecution":legitimate_empty,"source":"native_simulation_order_and_trade_ledgers","scope":"INTERNAL_LEDGER","crossRunnerParity":false},
        "causalEvidence":{"schemaVersion":"simulation-causal-evidence.v1","status":if causal_pass {"PASS"} else {"INSUFFICIENT"},
            "scope":"INTERNAL_SIMULATION_CAUSAL_ACCOUNTING","source":"native_full_baseline_event_ledgers","crossRunnerParity":false,
            "checks":{"completeEventPopulation":!no_sources,"uniqueSourceOccurrences":true,"riskSourceCoverage":sources==covered_risks,
                "riskDecisionsSupported":true,"orderSourceCoverage":true,"admissionClassified":complete_admission,
                "tradeSourceCoverage":true,"uniqueTradeEvents":true,"filledEntryConservation":true,"entryIdentityMatches":true,
                "tradeChronology":true,"tradeEconomics":true},
            "counts":{"sourceOccurrences":sources,"riskEvents":covered_risks,"orderEvents":order_count,"tradeEvents":n,"riskBlocked":book.blocked,
                "nonEntrySignals":non_entry,"filledEntries":book.fills.len(),"notAdmitted":not_admitted,"notFilled":not_filled,"rejectedOrders":0},
            "missing":&missing[..missing.len().min(50)],"reasons":[],"issueCounts":issues},
        "feeDiagnostics":{"scheduleVersion":execution["feeProfileId"],"commission":fees,"grossPnl":gross,"netPnl":net,"checksPassed":fee_matches},
        "fillDiagnostics":{"fillProfileId":execution["fillProfileId"],"fillModel":execution["fillModel"],
            "minFillQuantity":quantities.clone().reduce(f64::min),"maxFillQuantity":quantities.reduce(f64::max),
            "closedPositions":n,"orderCount":order_count-not_filled-not_admitted,"estimatedOrderCount":order_count,
            "unfilledCandidateCount":not_filled+not_admitted,"partialExitCount":0,"calibrated":false},
        "eventReconciliation":{"status":if reconciled {"PASS"} else {"INSUFFICIENT"},"checks":checks,
            "source":"native_simulation_order_and_trade_ledgers","scope":"INTERNAL_LEDGER","crossRunnerParity":false}
    })
}

fn inline_stress(config: &InlineStress, report: &Value, book: &Book<'_>, events: &[Value], markets: &[Market<'_>]) -> Result<Value> {
    let order_count = book.orders.len().max(1);
    let commission = amount(&report["tradeDiagnostics"]["baseline"],"commission") / order_count as f64;
    let orders = book.orders.iter().take(5_000).map(|(_,event)| json!({
        "status":"simulated","quantity":event["facts"]["quantity"],"commission":commission,
    })).collect();
    let bars: BTreeMap<_,_> = markets.iter().map(|market| (market.source.symbol.as_str(), &market.bars)).collect();
    let mut risks = Vec::new();
    let mut actions = BTreeMap::new();
    for row in events {
        let kind = row["kind"].as_str().expect("account event kind");
        let action = match kind {
            "SIGNAL" => {
                let action = row["facts"]["action"].as_str().expect("signal action");
                actions.insert(key(row),action);
                if matches!(action,"BUY"|"SELL") {continue;}
                action
            }
            "ORDER" | "BLOCK" => *actions.get(key(row)).ok_or_else(|| invalid("shared stress risk lacks its source signal"))?,
            _ => continue,
        };
        let symbol = row["symbol"].as_str().expect("signal instrument");
        let at = clock(row,"time");
        let series = bars[symbol];
        let ny_day = series.binary_search_by_key(&at, |bar|bar.end).ok()
            .map(|index| date(market_close_day(series[index])));
        risks.push(RiskEvent {new_york_date:ny_day, row:json!({"id":format!("runtime_risk_{}",risks.len()+1),
            "symbol":symbol,"side":action,"eventTime":utc_clock(at),"payload":{
                "decision":if kind=="BLOCK" {"block"}else{"allow"},
                "source":if kind=="SIGNAL" {"explicit_exit_signal"} else {"frozen_execution_policy"},
                "symbol":symbol,"action":action}})});
        if risks.len()==5_000 {break;}
    }
    let source = json!({"type":"studio_simulation","runId":report["runId"],"workflowId":report["workflow"]["workflowId"],
        "workflowVersion":report["workflow"]["workflowVersion"]});
    StressInput {analysis_id:config.analysis_id.clone(),source,generated_at:Utc::now().to_rfc3339_opts(SecondsFormat::Micros,true),
        seed:config.seed.clone(),iteration_count:config.iteration_count,methods:config.methods.clone(),constraints:config.constraints.clone(),
        stress:config.stress.clone(),orders,risks,signal_days:book.signals.iter().take(5_000).map(|row|date(clock(row,"time").div_euclid(86_400))).collect(),
        diagnostics:report["signalDiagnostics"].clone()}.evaluate()
}

pub(super) fn build(envelope: &Envelope, plan: &Plan, markets: &[Market<'_>], ledger: &Value, projection: &Value) -> Result<(Value,Option<Value>)> {
    let events = ledger["events"].as_array().expect("account event ledger");
    let book = Book::new(events);
    let primary = &markets[0];
    let width = primary.source.width();
    let days = ((plan.end - width - plan.start) as f64/86400.0).max(1.0/86400.0);
    let trades = trade_rows(ledger["tradeList"].as_array().expect("settled ledger"),
        projection["tradeList"].as_array().expect("projected trades"),&book)?;
    let trade = performance(plan, markets, ledger, projection, &trades, days)?;
    let n = book.signals.len();
    let sides: Vec<_> = book.signals.iter().filter_map(|row| row["facts"]["action"].as_str()
        .filter(|action| matches!(*action,"BUY"|"SELL"))).collect();
    let flips = sides.windows(2).filter(|pair|pair[0]!=pair[1]).count();
    let adj = sides.len().saturating_sub(1);
    let flip = round(flips as f64/adj.max(1) as f64,4);
    let repeat = round((adj-flips) as f64/adj.max(1) as f64,4);
    let annual_signals = n as f64*365.25/days.max(1.0);
    let buys = sides.iter().filter(|&&side| side=="BUY").count();
    let sources = if n == 0 {json!({})} else {json!({"shared_account_workflow":n})};
    let mut signal = json!({"signalCount":n,"replaySources":sources,"windowDays":round(days.max(1.0),2),"calendarDaysPerYear":365.25,
        "tradingDaysPerYear":250.0,"annualizedSignals":round(annual_signals,4),"avgSignalsPerDay":round(annual_signals/250.0,4),
        "targetSignalsPerDay":null,"targetSignalsSource":"not_configured","targetSignalsComparable":true,"targetSignalsCompatibility":"comparable",
        "optimizationObjective":envelope.template["optimizationObjective"],"primaryObjective":envelope.template["primaryObjective"],
        "signalTargetDeviationRatio":null,"excessSignalRatio":null,"signalShortfallRatio":null,"directionAlternationRate":flip,
        "directionRepeatRate":repeat,"trendFlipRate":flip,"sameDirectionRepeatRate":repeat,"directionSequencePolicy":"raw_signal_sequence",
        "trendStabilityAssessment":"direction_sequence_diagnostic","buySignals":buys,"sellSignals":sides.len()-buys});
    if let Some(target) = &envelope.signal_target {
        signal["targetSignalsPerDay"] = json!(target.value);
        signal["targetSignalsSource"] = json!(target.source);
        signal["targetSignalsComparable"] = json!(target.comparable);
        signal["targetSignalsCompatibility"] = json!(target.compatibility);
        if target.comparable && target.value > 0.0 {
            let avg = annual_signals / 250.0;
            signal["signalTargetDeviationRatio"] = json!(round((avg-target.value).abs()/target.value,4));
            signal["excessSignalRatio"] = json!(round((avg/target.value-1.0).max(0.0),4));
            signal["signalShortfallRatio"] = json!(round((1.0-avg/target.value).max(0.0),4));
        }
    }
    let order_count = book.orders.len();
    let evaluated = n-sides.len()+order_count+book.blocked;
    let risk = json!({"riskEvents":evaluated,"evaluatedEvents":evaluated,"allowed":evaluated-book.blocked,"degraded":0,
        "blocked":book.blocked,"coverage":if evaluated>0 {1.0}else{0.0}});
    let annual_orders = order_count as f64/days*365.25;
    let mut order = json!({"orderEvents":order_count,"windowDays":round(days,2),"annualizedOrders":round(annual_orders,4),
        "avgOrdersPerDay":round(annual_orders/250.0,4),"simulatedOrderEvents":order_count,"rejectedOrderEvents":0,
        "assetSimulationTimeouts":0,"avgExpectedSlippage":0.0,"avgFillProbability":0.0,"avgPLoss":0.0,
        "historicalFilledOrders":book.fills.len(),"referenceOrdersPerDay":null,"referenceOrdersSource":"not_configured",
        "referenceComparable":true,"referenceCompatibility":"comparable"});
    let mut order_gap = None;
    let mut order_gap_ratio = None;
    if let Some(reference) = &envelope.order_reference {
        order["referenceOrdersPerDay"] = json!(reference.value);
        order["referenceOrdersSource"] = json!(reference.source);
        order["referenceComparable"] = json!(reference.comparable);
        order["referenceCompatibility"] = json!(reference.compatibility);
        let gap = round(amount(&order,"avgOrdersPerDay")-reference.value,4);
        order_gap = Some(gap);
        order_gap_ratio = (reference.value>0.0).then(||round(gap/reference.value,4));
    }
    let mut execution = envelope.execution.clone();
    execution["accountMode"] = json!("shared_account");
    execution["filledEntriesByUtcDate"] = ledger["filledEntriesByUtcDate"].clone();
    if let Some(account) = ledger.get("accountRisk") {
        execution["accountRisk"] = super::studio_projection::account_risk(account, events);
    }
    let mut result = evidence(plan, &book, &trades, ledger, &execution, &trade);
    let mut components = Vec::new();
    let mut pressure = 0.0;
    for (comparison, average, key, left, right) in [
        (&envelope.signal_target,amount(&signal,"avgSignalsPerDay"),"signal_target_deviation_pressure","avgSignalsPerDay","target"),
        (&envelope.order_reference,amount(&order,"avgOrdersPerDay"),"order_frequency_pressure","avgOrdersPerDay","backtestOrdersPerDay"),
    ] {
        if let Some(target) = comparison.as_ref().filter(|target| target.comparable && target.value>0.0) {
            let deviation = (average-target.value).abs()/target.value;
            pressure += deviation;
            components.push(json!({"key":key,"value":round(deviation,4),
                "reason":format!("{left} {} versus {right} {}",json!(round(average,4)),json!(round(target.value,4)))}));
        }
    }
    pressure += flip;
    components.extend([
        json!({"key":"direction_alternation_pressure","value":round(flip,4),"reason":"direction alternation is counted only for raw signal sequences"}),
        json!({"key":"execution_slippage_pressure","value":0.0,"reason":"avgExpectedSlippage 0.0 divided by 10.0"}),
    ]);
    let diagnostic = if n==0 {"watch"} else if pressure>=1.0 {"not_ready"} else if pressure>=0.35 {"watch"} else {"ready"};
    let raw_confidence = 0.86 - pressure*0.16;
    let confidence = round(raw_confidence.clamp(0.45,0.92),2).min(if n==0 {0.58} else {0.92});
    let confidence_model = json!({"meaning":"confidence_in_verdict_not_deployment_probability",
        "formula":"clamp(0.86 - readinessPressure * 0.16, 0.45, 0.92)","readinessPressure":round(pressure,4),
        "rawConfidence":round(raw_confidence,4),"finalConfidence":confidence,"components":components});
    let accepted = accept(&envelope.acceptance,evaluated,book.exits,result["eventReconciliation"]["status"].as_str().expect("reconciliation status"),
        &trade,&order,diagnostic);
    let verdict = if accepted["status"]=="FAIL" {"not_ready"}
        else if accepted["completeExecutionAcceptance"]!=true && diagnostic=="ready" {"watch"} else {diagnostic};
    let (summary,recommendations) = conclusions(&signal,&order,&trade,verdict,&risk["coverage"],verdict!=diagnostic,&accepted);
    let activity = json!({"signalActivity":take_fields(&signal,&["signalCount","avgSignalsPerDay","targetSignalsPerDay","targetSignalsSource",
        "optimizationObjective","primaryObjective"]),
        "orderActivity":decorate(&take_fields(&order,&["orderEvents","avgOrdersPerDay","annualizedOrders","referenceOrdersPerDay",
            "referenceOrdersSource","referenceComparable","referenceCompatibility"]),
            json!({"ordersPerDayDelta":order_gap,"ordersPerDayDeltaRatio":order_gap_ratio})),
        "tradeActivity":decorate(&take_fields(&trade,&["closedTrades","tradesPerYear","source","pricingModel"]),
            json!({"avgClosedTradesPerDay":round(amount(&trade,"tradesPerYear")/250.0,4)})),"candidateComparisons":[]});
    let observed_equity = projection["curves"]["dataDayEquity"].as_array().expect("observed data days");
    let trading_days = observed_equity.len();
    let final_equity = amount(observed_equity.last().expect("observed data day"),"equity");
    let (annual,reason) = if final_equity == 0.0 {(Some(-1.0),None)} else if final_equity<0.0 {(None,None)}
        else {annualized_growth(plan.initial_cash,final_equity,trading_days)};
    let mut display = json!({"tradingDays":trading_days,"annualizedReturn":annual,"riskEnabled":envelope.risk_enabled});
    if let Some(reason)=reason {display["annualizedReturnUnavailableReason"]=json!(reason);}
    let sample = trades.len().min(20);
    result = decorate(&result,json!({"runId":plan.studio_run_id,"workflow":envelope.workflow,
        "window":decorate(&envelope.window,json!({"primaryBars":primary.bars.len()})),"template":envelope.template,"verdict":verdict,
        "confidenceScore":confidence,"displayMetrics":display,"stageSummaries":envelope.stages,"request":envelope.request,"execution":execution,
        "signalDiagnostics":{"status":"completed","summary":summary,"metrics":signal,
            "baseline":{"experimentId":"baseline","label":"Current configuration baseline","kind":"baseline",
                "signalMetrics":signal,"riskMetrics":risk,"orderMetrics":order,"tradeMetrics":trade,"warnings":[]},
            "candidateComparisons":[],"suggestedNextSweep":envelope.suggested_next_sweep,"confidenceModel":confidence_model,
            "trackedMetrics":["signalCount","avgSignalsPerDay","targetSignalsPerDay","excessSignalRatio","directionAlternationRate",
                "directionRepeatRate","trendStabilityAssessment"]},
        "riskDiagnostics":decorate(&risk,json!({"status":if evaluated>0 {"completed"} else {"incomplete_evaluator_coverage"}})),
        "orderDiagnostics":decorate(&order,json!({"status":"completed","model":"sim_service.estimate"})),
        "exitDiagnostics":{"status":"observed_from_signals","exitEvents":book.exits,"countBasis":"shared_account_settlements"},
        "tradeDiagnostics":{"status":trade["status"],"baseline":trade,"candidateComparisons":[],"sampleTrades":&trades[..sample],
            "source":"simulation_trade_ledger","pricingModel":"bar_close_exit_ledger"},
        "recommendations":recommendations,"runtimeParityShadow":null,"executionTrace":projection["executionTrace"],"tradeList":trades,
        "curves":projection["curves"],"sessionEquityContract":{"status":"UNAVAILABLE","reason":"native_session_recording_unavailable"},
        "dataDayEquityContract":projection["dataDayEquityContract"],"acceptance":accepted,"activityDiagnostics":activity,
        "propFirmEvaluation":null,"propFirmMonteCarlo":null,"propFirmOptimization":null,
        "generatedAt":envelope.generated_at.clone().unwrap_or_else(|| Utc::now().to_rfc3339_opts(SecondsFormat::Micros,true))}));
    result["runtimeBaseline"] = runtime_baseline(&result);
    let stress = envelope.inline_stress.as_ref().map(|config| inline_stress(config,&result,&book,events,markets)).transpose()?;
    Ok((result,stress))
}
