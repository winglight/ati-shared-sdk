//! Single-process Studio report construction for the recorded BBE75 contract.

pub(super) mod asset_execution;
mod audit;
mod backtest;
pub(super) mod metrics;
mod model_account;
mod model_settlements;
pub(super) mod prop;
pub(super) mod shadow;
pub(super) mod simulation;
mod source_window;
pub(super) mod trace;

use std::{
    collections::BTreeMap,
    fs::{self, File},
    io::{BufWriter, Write},
    path::Path,
    time::Instant,
};

use chrono::{DateTime, SecondsFormat, Utc};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{
    Decision, ReportInput, ReportReplay, Side,
    account::{source_key, utc_clock},
    execute,
    ledger::{Entry, Exit},
};
use crate::{
    Result, invalid, json_line,
    plan::Task,
};

const SYMBOL: &str = "MNQ";
pub(super) const PRICE_VERSION: &str = "historical-execution-prices.v2";

pub(super) struct DayEquity {
    pub(super) rows: Vec<Value>,
    pub(super) contract: Value,
    pub(super) ending: f64,
    pub(super) returns: Vec<f64>,
}

pub(super) fn observed_data_days(
    days: &BTreeMap<i64, (usize, f64)>, initial: f64, expected: usize,
) -> Result<DayEquity> {
    let mut rows = Vec::new();
    let mut returns = Vec::new();
    let mut equity = initial;
    let mut observed = 0;
    for (&day, &(count, mark)) in days {
        let pnl = mark - equity;
        rows.push(json!({"date": super::account::date(day), "observedBarCount": count, "equity": mark, "pnl": pnl}));
        if equity > 0.0 {
            returns.push(pnl / equity);
        }
        equity = mark;
        observed += count;
    }
    if observed != expected {
        return Err(invalid("incomplete Studio data-day equity"));
    }
    let contract = json!({
        "schemaVersion": metrics::DAY_VERSION, "status": if observed == 0 { "EMPTY" } else { "OBSERVED" },
        "observationBasis": metrics::DAY_BASIS, "timezone": metrics::MARKET_ZONE,
        "sessionCount": rows.len(), "observedBarCount": observed,
        "accountingBasis": "OBSERVED_LAST_BAR_MTM_WITH_TERMINAL_SETTLEMENT",
    });
    Ok(DayEquity { rows, contract, ending: equity, returns })
}

pub(super) struct Source {
    pub(super) key: String,
    pub(super) signal: Value,
    pub(super) index: usize,
    pub(super) order_id: String,
    pub(super) risk_decisions: Vec<Value>,
}

pub(super) type Sources = BTreeMap<(i64, usize), Source>;

pub(super) struct ModelReport {
    pub(super) diagnostics: Value,
    pub(super) orders: Value,
    pub(super) bars: Vec<super::Bar>,
    pub(super) risk_events: Vec<Value>,
    pub(super) signal_events: Vec<Value>,
    pub(super) exit_events: Vec<Value>,
    pub(super) execution_risks: Vec<Value>,
    pub(super) pre_execution: Option<(Vec<Value>, Value)>,
}

pub(super) struct SingleClockReport {
    pub(super) sources: Sources,
    pub(super) trades: Vec<Value>,
    pub(super) trace: Value,
    pub(super) signals: SignalSummary,
    pub(super) source_digest: String,
    pub(super) risk_spec: Option<Value>,
    pub(super) account_configuration: Option<Value>,
    pub(super) prop_path: Option<prop::ReplayPath>,
    pub(super) research_equity: Option<DayEquity>,
    pub(super) source_accounting: Option<Value>,
    pub(super) open_entries: Vec<OpenEntry>,
    pub(super) source_scoring: Option<Value>,
    pub(super) backtest_signal_evidence: Option<shadow::BacktestSignalEvidence>,
    pub(super) entry_rejections: Vec<EntryRejection>,
    pub(super) session_entry_cancellations: Vec<(i64, &'static str)>,
}

pub(super) struct OpenEntry {
    pub(super) source: i64,
    pub(super) occurrence: usize,
    pub(super) filled_at: i64,
    pub(super) side: Side,
    pub(super) price: f64,
    pub(super) quantity: f64,
}

pub(super) struct EntryRejection {
    pub(super) time: i64,
    pub(super) price: f64,
    pub(super) reason: &'static str,
    pub(super) sizing_side: Option<Side>,
}

#[derive(Default)]
pub(super) struct SignalSummary {
    pub(super) bars: usize,
    pub(super) buys: usize,
    pub(super) sells: usize,
    pub(super) exits: usize,
    pub(super) unclassified: usize,
    pub(super) first: Option<i64>,
    pub(super) last: Option<i64>,
}

struct Trade<'a> {
    fill: &'a Entry,
    exit: &'a Exit,
    source: &'a Source,
    row: Value,
}

impl Trade<'_> {
    fn position(&self, quantity: f64) -> Value {
        json!({"sourceSignalKey":self.source.key,"side":self.fill.side.position(),"quantity":quantity,
               "entryPrice":self.fill.price,"pointValue":self.row["pointValue"]})
    }
}

fn utc_z(epoch: i64) -> String {
    DateTime::from_timestamp(epoch, 0)
        .expect("validated report clock")
        .to_rfc3339_opts(SecondsFormat::Secs, true)
}

pub(super) struct TradeExecution<'a> {
    pub(super) index: usize,
    pub(super) side: Side,
    pub(super) quantity: f64,
    pub(super) symbol: &'a str,
    pub(super) point_value: f64,
    pub(super) tick_size: f64,
    pub(super) entry_time: i64,
    pub(super) exit_time: i64,
    pub(super) entry_price: f64,
    pub(super) exit_price: f64,
    pub(super) raw_entry: f64,
    pub(super) raw_exit: f64,
    pub(super) slippage_ticks: f64,
    pub(super) net: f64,
    pub(super) gross: f64,
    pub(super) fee: f64,
    pub(super) mae: f64,
    pub(super) mfe: f64,
    pub(super) reason: &'a str,
    pub(super) rule: Option<&'a str>,
    pub(super) initial_stop: Option<f64>,
    pub(super) initial_risk: Option<f64>,
    pub(super) protection: Option<&'a super::ledger::Protection>,
}

pub(super) fn trade_row(trade: TradeExecution<'_>) -> Value {
    let mut slippage = json!({
        "model": "fixed_ticks", "ticksPerFill": trade.slippage_ticks, "tickSize": trade.tick_size,
        "entryRawPrice": trade.raw_entry, "entryPriceImpact": (trade.entry_price - trade.raw_entry).abs(),
        "exitRawPrice": trade.raw_exit, "exitPriceImpact": (trade.exit_price - trade.raw_exit).abs(),
        "executionPriceVersion": PRICE_VERSION,
    });
    if let Some(protection) = trade.protection {
        slippage = decorate(&slippage, json!({
            "theoreticalTriggerPrice": protection.theoretical_price, "executableOrderPrice": protection.order_price,
            "orderType": if protection.reason == "stop_loss" { "STP" } else { "LMT" },
            "priceIncrement": trade.tick_size,
        }));
    }
    json!({
        "tradeId": format!("trade_{:04}", trade.index + 1), "symbol": trade.symbol, "side": trade.side.position(),
        "quantity": trade.quantity, "entryTime": utc_z(trade.entry_time), "entryPrice": trade.entry_price,
        "exitTime": utc_z(trade.exit_time), "exitPrice": trade.exit_price,
        "pnl": trade.net, "exitReason": trade.reason, "holdingSeconds": (trade.exit_time - trade.entry_time) as f64,
        "mae": trade.mae, "mfe": trade.mfe, "eeRuleId": trade.rule, "riskTrigger": null,
        "initialStopRisk": {
            "schemaVersion": "initial-stop-risk.v1", "basis": "CLOSED_LOT_QUANTITY",
            "state": if trade.initial_risk.is_some() { "OBSERVED" } else { "UNKNOWN" },
            "initialStopPrice": trade.initial_stop, "initialRiskPoints": trade.initial_risk,
            "initialRiskAmount": trade.initial_risk.map(|points| points * trade.quantity * trade.point_value),
        },
        "pointValue": trade.point_value, "grossPnl": trade.gross, "commission": trade.fee,
        "slippageEvidence": slippage, "orderRunnerPlan": null,
    })
}

pub(super) fn digest(value: &Value) -> String {
    format!("{:x}", Sha256::digest(value.to_string()))
}

// The archived Backtest source identity hashes Python's default separators.
fn spaced_digest(value: &Value) -> String {
    let mut spaced = Vec::new();
    let (mut quoted, mut escaped) = (false, false);
    for byte in value.to_string().bytes() {
        spaced.push(byte);
        if escaped {
            escaped = false;
        } else if quoted && byte == b'\\' {
            escaped = true;
        } else if byte == b'"' {
            quoted = !quoted;
        } else if !quoted && (byte == b',' || byte == b':') {
            spaced.push(b' ');
        }
    }
    format!("{:x}", Sha256::digest(spaced))
}

pub(super) fn decorate(base: &Value, fields: Value) -> Value {
    let mut base = base.as_object().expect("report object").clone();
    base.extend(fields.as_object().expect("report fields").clone());
    Value::Object(base)
}

fn signal(decision: Decision, timestamp: String) -> Value {
    let rule = if decision.side.action() == "BUY" {
        "main:long"
    } else {
        "main:short"
    };
    json!({"timestamp":timestamp,"barIndex":1,"symbol":SYMBOL,"timeframe":"1m",
        "action":decision.side.action(),"side":decision.side,"price":decision.price,"entryPrice":decision.price,
        "confidence":1,"reason":rule,"matchedRuleIds":[rule],"replaySource":"signal_rule_engine_dsl_v3",
        "referenceLevels":{"structureExtreme":decision.structure_extreme}})
}

fn sources(input: &ReportInput, decisions: &[Decision], simulation: bool) -> Sources {
    decisions.iter().copied().map(|d| {
        let index = input.facts.execution.signals[&d.time];
        let raw = signal(d, utc_clock(d.time));
        let mut identity = signal(d, utc_clock(d.time).replace('T', " "));
        let key = if simulation {
            let key = source_key(d.time, d.side, d.price, d.structure_extreme);
            identity["sourceSignalKey"] = json!(key);
            identity["barIndex"] = json!(index);
            key
        } else {
            spaced_digest(&json!({"runId":input.spec.run_id,"signal":identity}))
        };
        let order_id = digest(&json!({"kind":"entry","signal":identity,"barIndex":index,"timestamp":utc_z(d.time)}));
        ((d.time, 0), Source { key, signal: raw, index, order_id: format!("pending-entry-{}", &order_id[..16]),
            risk_decisions: Vec::new() })
    }).collect()
}

fn trades<'a>(
    input: &'a ReportInput,
    sources: &'a Sources,
    simulation: bool,
) -> Result<Vec<Trade<'a>>> {
    let entries: BTreeMap<_, _> = input
        .facts
        .execution
        .entries
        .iter()
        .map(|entry| ((entry.source, entry.source_occurrence), entry))
        .collect();
    if entries.len() != input.facts.execution.entries.len() {
        return Err(invalid("Studio entry fills must have unique identities"));
    }
    let mut remaining: BTreeMap<_, _> = entries.iter().map(|(&time, entry)| (time, entry.quantity)).collect();
    let trades = input.facts.execution.exits.iter().enumerate().map(|(index, exit)| {
        let fill = entries.get(&exit.entry_source).ok_or_else(|| invalid("missing report fill"))?;
        let native_entry_protection = exit.time == fill.time
            && exit.raw_price == fill.price
            && matches!(&input.replay, ReportReplay::SingleClock(_))
            && matches!(exit.reason.as_str(), "required_reference_take_profit_missing" | "invalid_reference_take_profit"
                | "required_reference_stop_missing" | "invalid_reference_stop" | "reference_stop_crossed");
        if exit.entry_time != fill.time || exit.time < fill.time || (exit.time == fill.time && !native_entry_protection) {
            return Err(invalid("invalid report settlement time"));
        }
        let source = sources.get(&(fill.source, fill.source_occurrence)).ok_or_else(|| invalid("missing report source"))?;
        let open_quantity = remaining.get_mut(&exit.entry_source).expect("quantity for saved entry fill");
        if let ReportReplay::SingleClock(report) = &input.replay {
            let row = report.trades.get(index).ok_or_else(|| invalid("missing native trade detail"))?;
            let settled = row["quantity"].as_f64().filter(|quantity| *quantity > 0.0 && *quantity <= *open_quantity)
                .ok_or_else(|| invalid("native settlement quantity exceeds its fill"))?;
            *open_quantity -= settled;
            return Ok(Trade { fill, exit, source, row: row.clone() });
        }
        if *open_quantity <= 0.0 { return Err(invalid("repeated report settlement")); }
        *open_quantity = 0.0;
        let rule = exit.protection.as_ref().map(|_| exit.reason.as_str());
        let mut row = trade_row(TradeExecution {
            index, side: fill.side, entry_time: fill.time, exit_time: exit.time,
            quantity: input.spec.quantity,
            symbol: input.spec.symbol(), point_value: input.spec.point_value, tick_size: input.spec.tick_size,
            entry_price: fill.price, exit_price: exit.price, raw_entry: fill.raw_price, raw_exit: exit.raw_price,
            slippage_ticks: input.spec.slippage_ticks, net: exit.net, gross: exit.gross, fee: exit.fee,
            mae: exit.mae, mfe: exit.mfe, reason: &exit.reason, rule,
            initial_stop: fill.initial_stop, initial_risk: fill.initial_stop.map(|stop| (fill.price - stop).abs()),
            protection: exit.protection.as_ref(),
        });
        if simulation {
            row = decorate(&row, json!({"holdingBars":exit.holding_bars,"entryOrder":{
                "quantity":1.0,"filledEntryQuantity":1.0,"timestamp":utc_clock(fill.source),"sourceSignalKey":source.key,"nativeOrderId":source.order_id},
                "experimentId":"baseline","maePoints":-exit.mae.abs(),"mfePoints":exit.mfe}));
        }
        Ok(Trade { fill, exit, source, row })
    }).collect::<Result<Vec<_>>>()?;
    if let ReportReplay::SingleClock(report) = &input.replay {
        for open in &report.open_entries {
            let key = (open.source, open.occurrence);
            let saved = entries.get(&key).ok_or_else(|| invalid("open position has no native fill"))?;
            if saved.time != open.filled_at || saved.price != open.price || saved.side != open.side
                || remaining.remove(&key) != Some(open.quantity) {
                return Err(invalid("Studio open position does not reconcile with its entry and settlements"));
            }
        }
    }
    if remaining.values().any(|quantity| *quantity != 0.0) {
        return Err(invalid("Studio report has missing terminal positions"));
    }
    Ok(trades)
}

fn request(input: &ReportInput, simulation: bool) -> Result<Value> {
    if let Some(value) = &input.spec.request {
        return Ok(value.clone());
    }
    let source = if simulation {
        include_str!("contracts/simulation-request.json")
    } else {
        include_str!("contracts/backtest-request.json")
    };
    let frozen = serde_json::from_str(source)?;
    Ok(decorate(
        &frozen,
        json!({"workflowId":input.spec.workflow["workflowId"],"startTime":utc_z(input.spec.start),"endTime":utc_z(input.spec.end)}),
    ))
}

pub(super) fn take_fields(value: &Value, keys: &[&str]) -> Value {
    Value::Object(
        keys.iter()
            .map(|key| ((*key).to_owned(), value[*key].clone()))
            .collect(),
    )
}

fn append_historical_model_fields(report: &mut Value, metadata: &Value) {
    for field in ["historicalBarModel", "historicalBarModelDisclosure"] {
        if let Some(value) = metadata.get(field) {
            report[field] = value.clone();
        }
    }
}

pub(super) fn write_json(output: &Path, name: &str, value: &impl serde::Serialize) -> Result<()> {
    let mut stream = BufWriter::with_capacity(128 * 1024, File::create_new(output.join(name))?);
    json_line(&mut stream, value)?;
    stream.flush()?;
    Ok(())
}

fn write_report(output: &Path, report: &impl serde::Serialize, verify_readback: bool) -> Result<()> {
    write_json(output, "studio-report.json", report)?;
    if verify_readback {
        let readback: Value = serde_json::from_slice(&fs::read(output.join("studio-report.json"))?)?;
        if readback != serde_json::to_value(report)? {
            return Err(invalid("Studio report readback differs from constructed result"));
        }
    }
    Ok(())
}

pub fn run(
    fixture: &Path,
    output: &Path,
    task: Task,
    smoke: bool,
    report_only: bool,
) -> Result<()> {
    let clock = Instant::now();
    fs::create_dir(output)?;
    let input = execute(fixture, &output.join("rust-features"), smoke, true)?;
    build(input, output, task, report_only, clock, true, None, None)
}

pub(super) fn build(
    mut input: ReportInput, output: &Path, task: Task, report_only: bool, clock: Instant, verify_readback: bool,
    inline_stress: Option<crate::simulation_stress::Config>,
    inline_backtest_analysis: Option<crate::backtest_analysis::InlineConfig>,
) -> Result<()> {
    let native = clock.elapsed().as_secs_f64();
    let report_started = Instant::now();
    let simulation = matches!(task, Task::Simulation);
    let request = request(&input, simulation)?;
    let single_clock_trace = match &mut input.replay {
        ReportReplay::SingleClock(report) => Some(std::mem::take(&mut report.trace)),
        ReportReplay::MarketMomentum { .. } => None,
    };
    let generated;
    let sources = match &input.replay {
        ReportReplay::MarketMomentum { decisions, .. } => {
            generated = self::sources(&input, decisions, simulation);
            &generated
        }
        ReportReplay::SingleClock(report) => &report.sources,
    };
    let trades = trades(&input, sources, simulation)?;
    let trace = match &input.replay {
        ReportReplay::MarketMomentum { economics, .. } => trace::build(&input, economics, sources, &trades, output, report_only)?,
        ReportReplay::SingleClock(_) => single_clock_trace.expect("captured single-clock trace"),
    };
    let requested = request["startTime"].as_str().and_then(|value| DateTime::parse_from_rfc3339(value).ok());
    let requested_start = requested.as_ref().map_or(input.spec.start, |value| {
        value.timestamp() + i64::from(value.timestamp_subsec_nanos() != 0)
    });
    let requested_text = requested.map_or_else(|| utc_clock(input.spec.start),
        |value| value.to_utc().to_rfc3339_opts(SecondsFormat::AutoSi, true));
    let window = json!({"startTime":utc_clock(input.spec.start),"endTime":utc_clock(input.spec.end),
        "requestedStartTime":requested_text,"executionStartTime":utc_clock(input.spec.start),
        "warmupSkippedInterval":(requested_start<input.spec.start).then(||json!({
            "startTime":requested_text,"endTime":utc_clock(input.spec.start),"endExclusive":true,
        }))});
    let data = metrics::Data::new(&input, &trades, simulation)?;
    let generated_at = || json!(Utc::now().to_rfc3339_opts(SecondsFormat::Micros, true));
    let source_scoring = match &input.replay {
        ReportReplay::SingleClock(report) if !simulation && report.source_scoring.is_some() => Some(report),
        _ => None,
    };
    let mut model_rows = None;
    let fields = if let Some(scoring) = source_scoring {
        let mut report = source_window::build(&input, scoring, &trades, &request)?;
        report["engineeringPerformance"] = backtest::engineering_performance(native, report_started.elapsed().as_secs_f64());
        if !report_only { write_json(output, "execution-trace.json", &trace)?; }
        report["generatedAt"] = generated_at();
        if inline_backtest_analysis.is_some() {
            return Err(invalid("source scoring requires its own inline analysis basis"));
        }
        write_report(output, &report, verify_readback)?;
        report.as_object().expect("source score report object").keys().cloned().collect::<Vec<_>>()
    } else if simulation {
        let capture_orders = inline_stress.is_some() && input.spec.model_report.is_none();
        let (mut report,analysis_orders) = simulation::build(&input, sources, &trades, &data, &request, window, &trace, capture_orders)?;
        if let Some(model) = &input.spec.model_report {
            let rows = model_settlements::render(&input, &trades, &model.orders)?;
            if let Some(account) = model_account::render(&input, model, &trades, &rows)? {
                if let Some(causal) = model_account::causal(&report, model, &account, &rows)? {
                    if causal["status"] == "INSUFFICIENT" {
                        report["executionLedgerEvidence"]["status"] = json!("INSUFFICIENT");
                        report["executionLedgerEvidence"]["missing"] = json!(["incomplete_native_causal_population"]);
                    }
                    report["causalEvidence"] = causal;
                }
                report["accountRuleLedger"] = account;
            }
            report["tradeList"] = json!(rows);
            report["tradeDiagnostics"]["sampleTrades"] = json!(&rows[..rows.len().min(20)]);
            model_rows = Some(rows);
            report["executionTrace"] = Value::Null;
        } else {
            report["executionTrace"] = trace;
        }
        report["generatedAt"] = generated_at();
        if !request["unifiedRuntimeShadow"].is_null() {
            report["causalEvidence"] = shadow::empty_simulation_causality(&input, &report)?;
            report["executionLedgerEvidence"]["status"] = json!("INSUFFICIENT");
            report["executionLedgerEvidence"]["checks"] = report["eventReconciliation"]["checks"].clone();
            report["executionLedgerEvidence"]["missing"] = json!(["incomplete_native_causal_population"]);
            report["executionLedgerEvidence"]["emptyExecution"] = json!(false);
            report["runtimeParityShadow"] = shadow::empty_simulation(&request, &input.spec.run_id,
                &report["generatedAt"], &trades, &report)?;
        }
        if input.spec.request.is_some() {
            report["runtimeBaseline"] = simulation::runtime_baseline(&report);
        }
        if let Some(config)=inline_stress {
            let (stress, orders) = if let Some(model) = &input.spec.model_report {
                simulation::model_inline_stress(config, &report, model)?
            } else {
                let orders = analysis_orders.expect("native inline analysis order evidence");
                (simulation::inline_stress(config,&report,&orders)?, orders)
            };
            let mut writer=BufWriter::new(File::create_new(output.join("simulation-stress.json"))?);
            let mut receipt = json!({"report":stress,"orders":orders});
            if let Some(model) = &input.spec.model_report {
                receipt["runtimeEvents"] = model_settlements::runtime_events(
                    model, &report["accountRuleLedger"], &report["tradeList"])?;
            }
            json_line(&mut writer, receipt)?;
            writer.flush()?;
        }
        write_report(output, &report, verify_readback)?;
        report.as_object().expect("Studio report object").keys().cloned().collect::<Vec<_>>()
    } else {
        let mut report = backtest::build(&input, &trades, &data, &request, window)?;
        report.fields.insert("engineeringPerformance".into(),
            backtest::engineering_performance(native, report_started.elapsed().as_secs_f64()));
        report.fields.insert("executionTrace".into(), trace);
        report.fields.insert("generatedAt".into(), generated_at());
        if !request["unifiedRuntimeShadow"].is_null() {
            report.attach_shadow(&request, &input)?;
        }
        if let Some(config) = inline_backtest_analysis {
            let analysis = config.analyze(report.inline_baseline(&input, &data, &trades))?;
            write_json(output, "backtest-analysis.json", &analysis)?;
        }
        write_report(output, &report, verify_readback)?;
        let mut fields = report.fields.into_iter().map(|(key, _)| key).collect::<Vec<_>>();
        fields.extend(["chart".into(), "curves".into()]);
        fields.sort_unstable();
        fields
    };
    let rows = model_rows.map_or_else(|| json!(trades.iter().map(|trade| &trade.row).collect::<Vec<_>>()), Value::Array);
    write_json(output, "trades.json", &rows)?;
    if verify_readback {
        let trade_readback: Value = serde_json::from_slice(&fs::read(output.join("trades.json"))?)?;
        if trade_readback != rows {
            return Err(invalid("Studio trade readback differs from constructed result"));
        }
    }
    write_json(
        output,
        "measurement.json",
        &json!({"mode":if simulation {"simulation"} else {"backtest"},
        "inputDigest":input.spec.manifest_digest,"scoredBars":input.facts.execution.bars,"graphExecutor":"rust",
        "reportExecutor":"rust","closedTrades":trades.len(),"reportFields":fields,"elapsedAfterImports":clock.elapsed().as_secs_f64(),
        "rustReportPhases":{"nativeExecution":native,"reportAndReadback":report_started.elapsed().as_secs_f64()}}),
    )
}
