//! Versioned prepared Study execution. Raw bar streams follow the plan in
//! independent 15m, 5m, 1m order. Each series ends with a zero-row frame.

use std::{
    fs,
    io::{self, BufReader, Read, Write},
    path::Path,
    time::Instant,
};

use chrono::DateTime;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{Bar, CLOSED, Display, EXPLICIT_END, Momentum, ReportSpec, record_features, replay_bars, studio, trend_features};
use crate::{Result, invalid, plan::Task};

const MAX_PLAN_BYTES: usize = 512 * 1024;
pub(super) const MAX_BATCH: usize = 8192;
const MAX_ROWS: usize = 2_000_000;
const BAR_BYTES: usize = 53;
const GRAPH: &str = "2b3742018f5858adb67ce430c709b9d8a902720dde20a48daa9d34d7f5932ebc";
const PRESENTATION_FIELDS: &[&str] = &[
    "workflowId", "name", "category", "description", "tags", "status", "rate",
    "layout", "uiLayout", "origin", "metadata",
];

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Plan {
    schema_version: String,
    kind: String,
    run_id: String,
    start: i64,
    end: i64,
    workflow: Value,
    request: Value,
    request_identity: Option<Value>,
    report_only: bool,
    chart: Option<Chart>,
    backtest_metadata: Option<Value>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Chart {
    points: usize,
    window_ends: Vec<i64>,
    estimated_bars: Option<usize>,
}

fn indicator_period(graph: &mut Value, node: &str, id: &str, key: &str) -> Result<u32> {
    let nodes = graph["nodes"].as_array_mut().ok_or_else(|| invalid("RUST_STUDIO_GRAPH_UNSUPPORTED"))?;
    let entry = nodes.iter_mut().find(|value| value["nodeId"] == node)
        .and_then(|value| value["config"]["computations"].as_array_mut())
        .and_then(|entries| entries.iter_mut().find(|value| value["id"] == id))
        .ok_or_else(|| invalid("RUST_STUDIO_GRAPH_UNSUPPORTED"))?;
    let period = entry.get_mut("parameters").and_then(|parameters| parameters.get_mut(key))
        .ok_or_else(|| invalid("RUST_STUDIO_GRAPH_UNSUPPORTED"))?;
    let value = period.as_u64().filter(|value| (1..=4096).contains(value))
        .ok_or_else(|| invalid("RUST_STUDIO_INDICATOR_PERIOD_UNSUPPORTED"))?;
    *period = json!(0);
    Ok(value as u32)
}

fn compile(workflow: &Value) -> Result<Momentum> {
    if workflow["metadata"].as_object().is_some_and(|metadata| {
        metadata.keys().any(|key| !matches!(key.as_str(), "researchDefinition" | "auditProvenance"))
    }) {
        return Err(invalid("RUST_STUDIO_GRAPH_METADATA_UNSUPPORTED"));
    }
    let mut graph = workflow.clone();
    let object = graph.as_object_mut().ok_or_else(|| invalid("RUST_STUDIO_GRAPH_UNSUPPORTED"))?;
    for key in PRESENTATION_FIELDS {
        object.remove(*key);
    }
    let ema = indicator_period(&mut graph, "trend_features", "ema", "length")?;
    let rsi = indicator_period(&mut graph, "signal_features", "rsi", "length")?;
    let fast = indicator_period(&mut graph, "signal_features", "macd", "fastLength")?;
    let slow = indicator_period(&mut graph, "signal_features", "macd", "slowLength")?;
    let smoothing = indicator_period(&mut graph, "signal_features", "macd", "signalLength")?;
    let nodes = graph["nodes"].as_array_mut().expect("validated nodes");
    for node in nodes {
        let object = node.as_object_mut().ok_or_else(|| invalid("RUST_STUDIO_GRAPH_UNSUPPORTED"))?;
        object.remove("title");
        object.remove("description");
    }
    if fast >= slow || format!("{:x}", Sha256::digest(graph.to_string())) != GRAPH {
        return Err(invalid("RUST_STUDIO_GRAPH_UNSUPPORTED"));
    }
    Ok(Momentum { ema, macd: [fast, slow, smoothing], rsi })
}

fn strip_nulls(value: &mut Value) {
    match value {
        Value::Object(object) => {
            object.retain(|_, value| !value.is_null());
            object.values_mut().for_each(strip_nulls);
        }
        Value::Array(array) => array.iter_mut().for_each(strip_nulls),
        _ => (),
    }
}

fn check_request(plan: &Plan, task: Task) -> Result<(f64, f64)> {
    if plan.schema_version != "ati-studio-historical-plan.v1"
        || plan.run_id.is_empty()
        || plan.run_id.len() > 128
        || !plan.run_id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
        || plan.end <= plan.start
        || [plan.start, plan.end].iter().any(|&t| DateTime::from_timestamp(t, 0).is_none())
        || plan.request["workflowId"].as_str().is_none_or(str::is_empty)
        || plan.request["workflowId"] != plan.workflow["workflowId"]
    {
        return Err(invalid("RUST_STUDIO_PLAN_INVALID"));
    }
    for (field, epoch) in [("startTime", plan.start), ("endTime", plan.end)] {
        if plan.request[field].as_str().and_then(|value| DateTime::parse_from_rfc3339(value).ok())
            .is_none_or(|value| value.timestamp() != epoch || value.timestamp_subsec_nanos() != 0)
        {
            return Err(invalid("RUST_STUDIO_PLAN_WINDOW_MISMATCH"));
        }
    }
    let cash = plan.request["execution"]["initialCash"].as_f64()
        .filter(|cash| cash.is_finite() && *cash > 0.0)
        .ok_or_else(|| invalid("RUST_STUDIO_CASH_INVALID"))?;
    let ticks = plan.request["execution"]["slippageModel"]["ticks"].as_f64()
        .filter(|ticks| matches!(*ticks, 0.0 | 1.0 | 2.0))
        .ok_or_else(|| invalid("RUST_STUDIO_SLIPPAGE_UNSUPPORTED"))?;
    let (defaults, post) = match task {
        Task::Backtest => (include_str!("studio/contracts/backtest-request.json"), "monteCarlo"),
        Task::Simulation => (include_str!("studio/contracts/simulation-request.json"), "monteCarloStress"),
    };
    let mut defaults: Value = serde_json::from_str(defaults)?;
    let mut actual = plan.request.clone();
    if actual["postRunAnalyses"][post]["enabled"] != false {
        return Err(invalid("RUST_STUDIO_POST_RUN_ANALYSIS_UNSUPPORTED"));
    }
    for value in [&mut defaults, &mut actual] {
        if let Some(context) = value.get_mut("workerContext").and_then(Value::as_object_mut) {
            for key in ["__cloudTenantId__", "cloudTenantId", "tenantId", "__cloudUserId__", "cloudUserId", "userId"] {
                context.remove(key);
            }
        }
        if value["marketDataAdjustmentView"] == "raw" {
            value["marketDataAdjustmentView"] = Value::Null;
        }
        let obj = value.as_object_mut().ok_or_else(|| invalid("RUST_STUDIO_PLAN_INVALID"))?;
        for key in ["workflowId", "workflowVersion", "workflowSnapshot", "name", "tags",
            "startTime", "endTime", "marketDataSnapshotLocator", "marketDataSourceBindings",
            "postRunAnalyses", "specHash"]
        {
            obj.remove(key);
        }
        value["execution"]["initialCash"] = json!(cash);
        value["execution"]["slippageModel"]["ticks"] = json!(ticks);
        if value["execution"]["commissionModel"] == "IBKR_DEFAULT" {
            value["execution"]["commissionModel"] = json!("ibkr");
        }
        if value["risk"]["mode"] == "disabled" && value["risk"]["enabled"] == false && value["risk"]["spec"].is_null() {
            value["risk"]["mode"] = json!("strategy_spec");
            value["risk"]["enabled"] = json!(true);
        }
        if matches!(task, Task::Simulation) && value["execution"]["flattenAtEnd"].is_null() {
            value["execution"]["flattenAtEnd"] = json!(true);
        }
        if value["template"]["parameterSweep"] == json!({}) {
            value["template"]["parameterSweep"] = json!({"enabled":false});
        }
        strip_nulls(value);
    }
    if actual != defaults {
        let keys = actual.as_object().expect("validated request").keys()
            .chain(defaults.as_object().expect("frozen request").keys())
            .filter(|key| actual.get(*key) != defaults.get(*key))
            .collect::<std::collections::BTreeSet<_>>();
        return Err(invalid(format!("RUST_STUDIO_REQUEST_UNSUPPORTED: {keys:?}")));
    }
    Ok((cash, ticks))
}

fn length(input: &mut impl Read) -> Result<usize> {
    let mut bytes = [0; 4];
    input.read_exact(&mut bytes)?;
    Ok(u32::from_le_bytes(bytes) as usize)
}

struct Bars<'a, R> {
    source: &'a mut R,
    step: i64,
    upper: i64,
    previous: Option<i64>,
    count: usize,
    batch: Vec<u8>,
    index: usize,
    complete: bool,
}

impl<'a, R: Read> Bars<'a, R> {
    fn new(source: &'a mut R, step: i64, upper: i64) -> Self {
        Self { source, step, upper, previous: None, count: 0, batch: Vec::new(), index: 0, complete: false }
    }

    fn read(&mut self) -> Result<Option<Bar>> {
        if self.index == self.batch.len() {
            let rows = length(self.source)?;
            if rows == 0 {
                if self.count == 0 {
                    return Err(invalid("RUST_STUDIO_EMPTY_SOURCE"));
                }
                return Ok(None);
            }
            if rows > MAX_BATCH || self.count + rows > MAX_ROWS {
                return Err(invalid("RUST_STUDIO_SOURCE_LIMIT"));
            }
            self.batch.resize(rows * BAR_BYTES, 0);
            self.source.read_exact(&mut self.batch)?;
            self.index = 0;
        }
        let bytes = &self.batch[self.index..self.index + BAR_BYTES];
        self.index += BAR_BYTES;
        let time = i64::from_le_bytes(bytes[..8].try_into()?);
        let clock = i32::from_le_bytes(bytes[8..12].try_into()?);
        let [open, high, low, close, volume] = std::array::from_fn(|index| {
            let start = 12 + index * 8;
            f64::from_le_bytes(bytes[start..start + 8].try_into().expect("bar value"))
        });
        let source_flags = bytes[52];
        let end = time.checked_add(self.step).ok_or_else(|| invalid("RUST_STUDIO_BAR_INVALID"))?;
        if time % self.step != 0
            || self.previous.is_some_and(|previous| previous >= time)
            || time > self.upper
            || DateTime::from_timestamp(time, 0).is_none()
            || !(0..86_400).contains(&clock)
            || clock % 60 != 0
            || source_flags & !(EXPLICIT_END | CLOSED) != 0
            || !volume.is_finite()
            || volume < 0.0
            || low > open.min(close)
            || high < open.max(close)
            || [open, high, low, close].iter().any(|price| {
                !price.is_finite() || *price <= 0.0 || price % 0.25 != 0.0
            })
        {
            return Err(invalid("RUST_STUDIO_BAR_INVALID"));
        }
        self.previous = Some(time);
        self.count += 1;
        Ok(Some(Bar { end, open, high, low, close, ny_close_second: clock, volume, source_flags }))
    }
}

impl<R: Read> Iterator for Bars<'_, R> {
    type Item = Result<Bar>;

    fn next(&mut self) -> Option<Self::Item> {
        if self.complete {
            return None;
        }
        match self.read() {
            Ok(Some(bar)) => Some(Ok(bar)),
            Ok(None) => {
                self.complete = true;
                None
            }
            Err(error) => {
                self.complete = true;
                Some(Err(error))
            }
        }
    }
}

pub fn run(output: &Path, source: impl Read) -> Result<()> {
    let clock = Instant::now();
    let mut source = BufReader::new(source);
    let plan_size = length(&mut source)?;
    if !(1..=MAX_PLAN_BYTES).contains(&plan_size) {
        return Err(invalid("RUST_STUDIO_PLAN_SIZE_INVALID"));
    }
    let mut bytes = vec![0; plan_size];
    source.read_exact(&mut bytes)?;
    let plan: Plan = serde_json::from_slice(&bytes)?;
    let task = Task::parse(&plan.kind)?;
    let (cash, slippage_ticks) = check_request(&plan, task)?;
    if plan.backtest_metadata.is_some() && !matches!(task, Task::Backtest) {
        return Err(invalid("RUST_STUDIO_BACKTEST_METADATA_INVALID"));
    }
    let params = compile(&plan.workflow)?;
    let (stride, display) = match plan.chart {
        Some(chart) if matches!(task, Task::Backtest)
            && (100..=50_000).contains(&chart.points)
            && chart.window_ends.len() <= chart.points / 2
            && chart.window_ends.windows(2).all(|dates| dates[0] < dates[1])
            && chart.window_ends.last().is_none_or(|&end| end == plan.end)
            && chart.estimated_bars.is_none_or(|count| count > 0) =>
        {
            (
                chart.estimated_bars.map(|count| count.div_ceil(chart.points)),
                Some(Display::new(chart.points, chart.window_ends)),
            )
        }
        None => (None, None),
        _ => return Err(invalid("RUST_STUDIO_CHART_PLAN_INVALID")),
    };
    let mut ready = io::stdout().lock();
    ready.write_all(b"READY\n")?;
    ready.flush()?;
    drop(ready);
    let trend = trend_features(Bars::new(&mut source, 900, plan.end), params.ema)?;
    fs::create_dir(output)?;
    let evidence = output.join("rust-features");
    fs::create_dir(&evidence)?;
    let signals = record_features(&evidence, Bars::new(&mut source, 300, plan.end), &trend, params, !plan.report_only)?;
    let input = replay_bars(
        &evidence,
        ReportSpec {
            start: plan.start, end: plan.end, run_id: plan.run_id, initial_cash: cash, slippage_ticks,
            request: Some(plan.request), request_identity: plan.request_identity,
            backtest_metadata: plan.backtest_metadata, record_account: matches!(task, Task::Simulation),
            manifest_digest: format!("{:x}", Sha256::digest(bytes)), workflow: plan.workflow,
        },
        Bars::new(&mut source, 60, plan.end),
        &signals, None, stride, true, display,
    )?;
    if source.read(&mut [0])? != 0 {
        return Err(invalid("RUST_STUDIO_TRAILING_INPUT"));
    }
    studio::build(input, output, task, plan.report_only, clock)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn frame(bytes: &mut Vec<u8>, time: i64) {
        bytes.extend_from_slice(&1u32.to_le_bytes());
        bytes.extend_from_slice(&time.to_le_bytes());
        bytes.extend_from_slice(&34_500i32.to_le_bytes());
        for value in [100.0f64, 101.0, 99.0, 100.25, 20.0] {
            bytes.extend_from_slice(&value.to_le_bytes());
        }
        bytes.push(EXPLICIT_END | CLOSED);
    }

    #[test]
    fn series_requires_its_end_marker_after_last_valid_batch() {
        let mut wire = Vec::new();
        frame(&mut wire, 60);
        let mut input = wire.as_slice();
        let mut bars = Bars::new(&mut input, 60, 900);
        assert_eq!(bars.next().unwrap().unwrap().end, 120);
        assert!(bars.next().unwrap().is_err());
        assert!(bars.next().is_none());
    }

    #[test]
    fn series_rejects_a_duplicate_label_across_batches() {
        let mut wire = Vec::new();
        frame(&mut wire, 60);
        frame(&mut wire, 60);
        wire.extend_from_slice(&0u32.to_le_bytes());
        let mut input = wire.as_slice();
        let error = Bars::new(&mut input, 60, 900)
            .collect::<Result<Vec<_>>>()
            .unwrap_err();
        assert_eq!(error.to_string(), "RUST_STUDIO_BAR_INVALID");
    }
}
