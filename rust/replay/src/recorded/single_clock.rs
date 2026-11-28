//! Local evidence for single-clock historical workflow decisions.

mod decision;
pub(super) mod lifecycle;
mod machine;
pub(super) mod report;

use std::{
    collections::{BTreeMap, VecDeque},
    fs::{self, File},
    io::{BufWriter, Write},
    path::Path,
    time::Instant,
};

use chrono::{DateTime, SecondsFormat};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::{
    Result, formula::{Scalar, ScalarFormula}, indicators::{Atr, Ema, Macd, Rsi}, invalid, json_line,
    workflow::WorkflowGraph,
};

use super::{Bar, Manifest, ReportInput, read, studio};
use decision::DecisionRules;
use machine::Machines;

const RAW_FIELDS: [&str; 10] = [
    "symbol", "timeframe", "timestamp", "time", "barIndex", "open", "high", "low", "close", "volume",
];

#[derive(Clone, Deserialize, Serialize)]
#[serde(untagged)]
enum ScalarValue {
    Null,
    Bool(bool),
    Number(f64),
    Text(String),
}

impl ScalarValue {
    fn as_scalar(&self) -> Scalar<'_> {
        match self {
            Self::Null => Scalar::Null,
            Self::Bool(value) => Scalar::Bool(*value),
            Self::Number(value) => Scalar::Number(*value),
            Self::Text(value) => Scalar::Text(value),
        }
    }
}

impl From<Scalar<'_>> for ScalarValue {
    fn from(value: Scalar<'_>) -> Self {
        match value {
            Scalar::Null => Self::Null,
            Scalar::Bool(value) => Self::Bool(value),
            Scalar::Number(value) => Self::Number(value),
            Scalar::Text(value) => Self::Text(value.to_owned()),
        }
    }
}

fn field_slot(names: &[&str], field: &str) -> Result<usize> {
    names.iter().position(|name| *name == field)
        .ok_or_else(|| invalid(format!("unknown single-clock workflow field {field}")))
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct IndicatorPack {
    version: String,
    #[serde(default)]
    features: Vec<Indicator>,
    #[serde(default)]
    derived_features: BTreeMap<String, String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Indicator {
    #[serde(rename = "type")]
    kind: String,
    outputs: Vec<String>,
    params: BTreeMap<String, u32>,
}

enum IndicatorKernel {
    Atr(Atr),
    Ema(Ema),
    Rsi(Rsi),
    Sma { length: usize, window: VecDeque<f64> },
    Macd(Macd),
}

impl IndicatorKernel {
    fn compile(indicator: &Indicator, width: i64) -> Result<Self> {
        let params = &indicator.params;
        let length = |key: &str| -> Result<u32> {
            params.get(key).copied().filter(|value| *value > 0)
                .ok_or_else(|| invalid(format!("invalid single-clock indicator {key}")))
        };
        if indicator.kind == "macd" && indicator.outputs.len() == 3 && params.len() == 3 {
            return Ok(Self::Macd(Macd::new(length("fastLength")?, length("slowLength")?, length("signalLength")?)));
        }
        if indicator.outputs.len() != 1 || params.len() != 1 {
            return Err(invalid("unsupported single-clock indicator configuration"));
        }
        let length = length("length")?;
        match indicator.kind.as_str() {
            "atr" => Ok(Self::Atr(Atr::new(length, width))),
            "ema" => Ok(Self::Ema(Ema::new(length))),
            "rsi" => Ok(Self::Rsi(Rsi::new(length))),
            "sma" => Ok(Self::Sma { length: length as usize, window: VecDeque::new() }),
            _ => Err(invalid(format!("unsupported single-clock indicator {}", indicator.kind))),
        }
    }

    fn append(&mut self, bar: Bar, row: &mut Vec<ScalarValue>) {
        let value = match self {
            Self::Atr(atr) => atr.update(bar.start, bar.high, bar.low, bar.close),
            Self::Ema(ema) => Some(ema.update(bar.close)),
            Self::Rsi(rsi) => rsi.update(bar.close),
            Self::Sma { length, window } => {
                if window.len() == *length {
                    window.pop_front();
                }
                window.push_back(bar.close);
                (window.len() == *length).then(|| window.iter().sum::<f64>() / *length as f64)
            }
            Self::Macd(macd) => {
                let (line, signal) = macd.update(bar.close);
                row.extend([line, signal, line - signal].map(ScalarValue::Number));
                return;
            }
        };
        row.push(value.map_or(ScalarValue::Null, ScalarValue::Number));
    }
}

struct Features {
    names: Vec<String>,
    indicators: Vec<IndicatorKernel>,
    formulas: Vec<(usize, ScalarFormula)>,
    formula_slots: Vec<usize>,
    capacity: usize,
    history: VecDeque<Vec<ScalarValue>>,
}

impl Features {
    fn compile(config: &Value, width: i64) -> Result<Self> {
        let config: IndicatorPack = serde_json::from_value(config.clone())?;
        if config.version != "indicator_pack.v2" {
            return Err(invalid("unsupported single-clock indicator pack version"));
        }
        let mut names: Vec<_> = RAW_FIELDS.into_iter().map(str::to_owned).collect();
        let mut indicators = Vec::with_capacity(config.features.len());
        for indicator in config.features {
            indicators.push(IndicatorKernel::compile(&indicator, width)?);
            names.extend(indicator.outputs);
        }
        let first_formula = names.len();
        names.extend(config.derived_features.keys().cloned());
        if names.iter().collect::<std::collections::BTreeSet<_>>().len() != names.len() {
            return Err(invalid("single-clock indicator pack has duplicate output fields"));
        }
        let aliases: Vec<_> = RAW_FIELDS.iter().map(|name| format!("bar.{name}")).collect();
        let formula_names: Vec<_> = names.iter().chain(&aliases).map(String::as_str).collect();
        let formula_slots: Vec<_> = (0..names.len()).chain(0..RAW_FIELDS.len()).collect();
        let mut pending = config.derived_features.values().enumerate().map(|(index, source)| {
            let formula = ScalarFormula::compile(source, &formula_names)?;
            let dependencies: Vec<_> = formula.input_dependencies().into_iter().map(|slot| formula_slots[slot]).collect();
            Ok((first_formula + index, formula, dependencies))
        }).collect::<Result<Vec<_>>>()?;
        let mut evaluated = vec![true; names.len()];
        evaluated[first_formula..].fill(false);
        let mut formulas = Vec::with_capacity(pending.len());
        let mut capacity = 1;
        while !pending.is_empty() {
            let index = pending.iter().position(|(_, _, deps)| deps.iter().all(|&slot| evaluated[slot]))
                .ok_or_else(|| invalid("single-clock derived features contain a cycle"))?;
            let (slot, formula, _) = pending.remove(index);
            evaluated[slot] = true;
            capacity = capacity.max(formula.lookback() + 1);
            formulas.push((slot, formula));
        }
        Ok(Self { names, indicators, formulas, formula_slots, capacity, history: VecDeque::new() })
    }

    fn step(&mut self, bar: Bar, clock: &Clock<'_>, index: usize) -> Result<Vec<ScalarValue>> {
        let mut row = vec![
            ScalarValue::Text(clock.symbol.into()),
            ScalarValue::Text(clock.timeframe.into()),
            ScalarValue::Text(clock.timestamp.clone()),
            ScalarValue::Text(clock.local_time.clone()),
            ScalarValue::Number(index as f64),
            ScalarValue::Number(bar.open),
            ScalarValue::Number(bar.high),
            ScalarValue::Number(bar.low),
            ScalarValue::Number(bar.close),
            ScalarValue::Number(bar.volume),
        ];
        for indicator in &mut self.indicators {
            indicator.append(bar, &mut row);
        }
        row.resize(self.names.len(), ScalarValue::Null);
        for (slot, formula) in &self.formulas {
            let value = formula.evaluate_with_history(|slot, age| {
                let slot = self.formula_slots[slot];
                if age == 0 {
                    row[slot].as_scalar()
                } else {
                    self.history.get(age - 1).map_or(Scalar::Null, |past| past[slot].as_scalar())
                }
            })?;
            row[*slot] = value.into();
        }
        self.history.push_front(row.clone());
        self.history.truncate(self.capacity - 1);
        Ok(row)
    }
}

struct Clock<'a> {
    symbol: &'a str,
    timeframe: &'a str,
    timestamp: String,
    signal_timestamp: String,
    local_time: String,
}

impl<'a> Clock<'a> {
    fn new(bar: Bar, symbol: &'a str, timeframe: &'a str) -> Result<Self> {
        let timestamp = DateTime::from_timestamp(bar.start, 0)
            .ok_or_else(|| invalid("invalid single-clock timestamp"))?;
        let local = (i64::from(bar.ny_close_second) - (bar.end - bar.start)).rem_euclid(86_400);
        let local_time = format!("{:02}:{:02}:{:02}", local / 3600, local / 60 % 60, local % 60);
        Ok(Self {
            symbol, timeframe, local_time,
            timestamp: timestamp.to_rfc3339_opts(SecondsFormat::Secs, true),
            signal_timestamp: timestamp.to_rfc3339_opts(SecondsFormat::Secs, false),
        })
    }
}

pub enum SignalTraceTask<'a> {
    Backtest { run_id: &'a str },
    Simulation { input_start: Option<i64> },
}

#[derive(Clone, Copy)]
enum FillModel {
    NextOpen,
    BarClose,
}

#[derive(Clone, Copy)]
pub(super) struct Execution {
    initial_cash: f64,
    slippage_ticks: f64,
    quantity: f64,
    round_trip_fee: f64,
    max_holding_bars: u64,
    fill: FillModel,
}

impl Default for Execution {
    fn default() -> Self {
        Self {
            initial_cash: 100_000.0, slippage_ticks: 1.0, quantity: 1.0,
            round_trip_fee: super::ledger::FEE_PER_SIDE * 2.0, max_holding_bars: 0, fill: FillModel::NextOpen,
        }
    }
}

pub fn run(fixture: &Path, workflow: &Path, output: &Path, mode: Option<SignalTraceTask<'_>>) -> Result<()> {
    execute(fixture, workflow, output, mode, None)
}

pub fn run_studio(fixture: &Path, workflow: &Path, plan: &Path, output: &Path, report_only: bool) -> Result<()> {
    let started = Instant::now();
    let plan = report::Plan::load(plan)?;
    execute(fixture, workflow, output, Some(plan.mode()), Some((&plan, report_only, started)))
}

pub(super) struct Program<'a> {
    symbol: &'a str,
    pub(super) timeframe: &'a str,
    width: i64,
    features: Features,
    machines: Vec<Machines>,
    names: Vec<String>,
    rules: DecisionRules,
    lifecycle: bool,
}

pub(super) fn timeframe_width(timeframe: &str) -> Option<i64> {
    match timeframe {
        "1m" => Some(60),
        "5m" => Some(300),
        "15m" => Some(900),
        _ => None,
    }
}

pub(super) fn compile(workflow: &Value) -> Result<Program<'_>> {
    let graph = WorkflowGraph::compile(workflow)?;
    let config = |id: &str, kind: &str| -> Result<&Value> {
        let definition = graph.node(id);
        if graph.node_type(id) != kind || definition["enabled"] != true {
            return Err(invalid(format!("expected enabled single-clock node {kind}")));
        }
        Ok(&definition["config"])
    };
    let input = |id: &str, port, path| -> Result<&str> {
        let edge = graph.sole_edge(id, port, path)?;
        if !edge["toInputAlias"].is_null() {
            return Err(invalid("unexpected single-clock input alias"));
        }
        graph.single_input(id, port)
    };
    let output = graph.output();
    let output_config = config(output, "execution.trade_signal_batch")?;
    let decision = input(output, "decision", "$")?;
    let decision_config = config(decision, "decision.signal_rule_engine")?;
    let decision_alias = graph.sole_edge(decision, "features", "$")?["toInputAlias"].as_str();
    let mut upstream = graph.single_input(decision, "features")?;
    let mut machine_configs = Vec::new();
    while graph.node_type(upstream) == "feature.state_machine" {
        machine_configs.push(config(upstream, "feature.state_machine")?);
        upstream = input(upstream, "features", "$")?;
    }
    let feature_config = config(upstream, "feature.indicator_pack")?;
    let source_node = input(upstream, "bars", "$.data.bars")?;
    let source_config = config(source_node, "source.market_bars")?;
    let node_count = 4 + machine_configs.len();
    if workflow["nodes"].as_array().map(Vec::len) != Some(node_count)
        || workflow["edges"].as_array().map(Vec::len) != Some(node_count - 1)
        || workflow["workflowConfig"]["evaluationMode"] != "vectorized"
        || workflow["executionProfile"]["timezone"] != "America/New_York"
        || output_config.as_object().is_none_or(|config| !config.is_empty())
    {
        return Err(invalid("unsupported single-clock historical workflow topology"));
    }

    let source = source_config.as_object()
        .ok_or_else(|| invalid("missing single-clock source"))?;
    let symbol = source.get("symbol").and_then(Value::as_str)
        .ok_or_else(|| invalid("missing single-clock symbol"))?;
    let timeframe = source.get("timeframe").and_then(Value::as_str)
        .ok_or_else(|| invalid("missing single-clock timeframe"))?;
    let width = timeframe_width(timeframe).ok_or_else(|| invalid("unsupported single-clock recorded timeframe"))?;
    if source.keys().any(|key| !matches!(key.as_str(), "symbol" | "timeframe" | "lookbackBars")) {
        return Err(invalid("unsupported single-clock source configuration"));
    }
    let features = Features::compile(feature_config, width)?;
    let mut names = features.names.clone();
    let mut machines = Vec::with_capacity(machine_configs.len());
    for machine_config in machine_configs.into_iter().rev() {
        let machine = Machines::compile(machine_config, &names)?;
        names.extend(machine.export_names().map(str::to_owned));
        machines.push(machine);
    }
    let rules = DecisionRules::compile(decision_config, &names, decision_alias)?;
    let lifecycle = symbol == "MNQ"
        && workflow["tradePlan"].as_object().is_none_or(|plan| plan.is_empty())
        && workflow["runtimeSpecs"].as_object().is_some_and(|specs| {
            specs.keys().all(|key| matches!(key.as_str(), "riskSpec" | "eeSpec"))
        });
    Ok(Program { symbol, timeframe, width, features, machines, names, rules, lifecycle })
}

fn execute(
    fixture: &Path, workflow: &Path, output: &Path, mode: Option<SignalTraceTask<'_>>,
    report: Option<(&report::Plan, bool, Instant)>,
) -> Result<()> {
    let workflow: Value = serde_json::from_slice(&fs::read(workflow)?)?;
    let manifest_bytes = fs::read(fixture.join("manifest.json"))?;
    let manifest: Manifest = serde_json::from_slice(&manifest_bytes)?;
    if manifest.schema != "ati-recorded-mtf-replay.v1" {
        return Err(invalid("unexpected single-clock recorded manifest version"));
    }
    let program = compile(&workflow)?;
    if program.symbol != manifest.symbol {
        return Err(invalid("single-clock source differs from recorded market data"));
    }
    let fingerprint = manifest.sources.get(program.timeframe)
        .ok_or_else(|| invalid("independent recorded timeframe is missing"))?;
    let width = program.width;
    let (score_start, input_end) = report.map_or(Ok((manifest.score_start, fingerprint.end_exclusive - width)), |(plan, _, _)| {
        plan.check_timeframe(program.timeframe)?;
        plan.window(&manifest, &workflow)
    })?;
    let bars = read(&fixture.join(format!("{}.arrow", program.timeframe)), fingerprint, width, input_end + width)?;
    let digest = format!("{:x}", Sha256::digest(manifest_bytes));
    if let Some((plan, report_only, started)) = report {
        let ledger = program.ledger(&workflow, score_start, plan.mode(), plan.execution, plan.risk_enabled())?;
        let capture = report::Capture::new(output, plan, score_start, input_end, report_only)?;
        let input = program.replay_report(&workflow, bars.into_iter().map(Ok), ledger, capture, plan, score_start, digest)?;
        return studio::build(input, output, plan.task()?, report_only, started, true);
    }
    let lower = match mode {
        Some(SignalTraceTask::Simulation { input_start }) => input_start,
        _ => None,
    };
    let mut ledger = mode.map(|task| program.ledger(&workflow, score_start, task, Execution::default(), true)).transpose()?;
    let mut writer = BufWriter::new(File::options().write(true).create_new(true).open(output)?);
    let bars: Vec<_> = bars.into_iter().filter(|bar| lower.is_none_or(|start| bar.start >= start)).collect();
    let count = bars.len();
    let Program { symbol, timeframe, mut features, mut machines, names, rules, .. } = program;
    for (index, bar) in bars.into_iter().enumerate() {
        let clock = Clock::new(bar, symbol, timeframe)?;
        let mut row = features.step(bar, &clock, index)?;
        let mut transitions = Vec::new();
        for machine in &mut machines {
            transitions.extend(machine.step(&mut row, symbol, &clock.timestamp, index, true)?);
        }
        let signals = rules.signals(&row, &clock, bar.close, index);
        let values: BTreeMap<_, _> = names.iter().zip(&row).skip(RAW_FIELDS.len()).collect();
        let mut receipt = serde_json::json!({
            "timestamp": clock.timestamp, "time": clock.local_time, "barIndex": index,
            "features": values, "transitions": transitions, "signals": signals,
        });
        if let Some(ledger) = &mut ledger {
            let lifecycle = ledger.step(bar, signals, index + 1 == count)?;
            receipt["events"] = serde_json::json!(lifecycle.events);
            receipt["trades"] = serde_json::json!(lifecycle.trades);
            if let Some(observations) = lifecycle.observations {
                receipt["accountObservations"] = serde_json::to_value(observations)?;
            }
            if let Some(days) = lifecycle.days {
                receipt["dataDayEquity"] = serde_json::json!(days.rows);
                receipt["dataDayEquityContract"] = days.contract;
            }
        }
        json_line(&mut writer, receipt)?;
    }
    writer.flush()?;
    Ok(())
}

impl Program<'_> {
    pub(super) fn portfolio_signals(
        mut self, bars: &[Bar], start: i64, mut emit: impl FnMut(Bar, usize, &str, f64) -> Result<()>,
    ) -> Result<()> {
        for (index, &bar) in bars.iter().enumerate() {
            let clock = Clock::new(bar, self.symbol, self.timeframe)?;
            let mut row = self.features.step(bar, &clock, index)?;
            for machine in &mut self.machines {
                machine.step(&mut row, self.symbol, &clock.timestamp, index, false)?;
            }
            if bar.start >= start {
                for (occurrence, signal) in self.rules.signals(&row, &clock, bar.close, index).iter().enumerate() {
                    emit(bar, occurrence, signal.action, signal.entry_price)?;
                }
            }
        }
        Ok(())
    }

    pub(super) fn source(&self) -> (&str, &str) {
        (self.symbol, self.timeframe)
    }

    pub(super) fn ledger<'a>(
        &self, workflow: &Value, score_start: i64, task: SignalTraceTask<'a>, execution: Execution,
        risk_enabled: bool,
    ) -> Result<lifecycle::Ledger<'a>> {
        if !self.lifecycle {
            return Err(invalid("single-clock lifecycle requires an MNQ workflow"));
        }
        let run_id = match task {
            SignalTraceTask::Backtest { run_id } => Some(run_id),
            SignalTraceTask::Simulation { input_start } => {
                if input_start.is_some_and(|start| start > score_start) {
                    return Err(invalid("simulation input starts after its scoring window"));
                }
                None
            }
        };
        lifecycle::Ledger::compile(workflow, score_start, run_id, execution, risk_enabled)
    }

    #[allow(clippy::too_many_arguments)]
    pub(super) fn replay_report<'a>(
        mut self, workflow: &Value, bars: impl Iterator<Item = Result<Bar>>,
        mut ledger: lifecycle::Ledger<'a>, mut capture: report::Capture<'_>,
        plan: &'a report::Plan, score_start: i64, digest: String,
    ) -> Result<ReportInput> {
        ledger.execution = Some(super::ledger::ReportExecution::new(plan.execution.initial_cash));
        ledger.report_risk = plan.risk_spec.as_ref();
        let mut bars = bars.filter(|row| row.as_ref().map_or(true, |bar| {
            plan.input_start.is_none_or(|lower| bar.start >= lower)
        })).enumerate().peekable();
        let mut scored = 0;
        while let Some((index, bar)) = bars.next() {
            let bar = bar?;
            let clock = Clock::new(bar, self.symbol, self.timeframe)?;
            let mut row = self.features.step(bar, &clock, index)?;
            for machine in &mut self.machines {
                machine.step(&mut row, self.symbol, &clock.timestamp, index, false)?;
            }
            if bar.start < score_start {
                ledger.step(bar, Vec::new(), false)?;
                continue;
            }
            let signals = self.rules.signals(&row, &clock, bar.close, index);
            let step = ledger.step(bar, signals, bars.peek().is_none())?;
            capture.observe(bar, scored, step)?;
            scored += 1;
        }
        let execution = ledger.execution.ok_or_else(|| invalid("missing Studio execution facts"))?;
        capture.finish(execution, workflow.clone(), digest)
    }
}
