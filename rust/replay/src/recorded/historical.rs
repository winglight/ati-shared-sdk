//! Versioned prepared Study execution. Only the independent series named by
//! the readiness receipt follow the plan. A zero-row frame terminates each series.

use std::{
    collections::BTreeMap,
    fs,
    io::{self, BufReader, BufWriter, Read, Write},
    path::Path,
    sync::Arc,
    time::Instant,
};

use chrono::{DateTime, Utc};
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{Bar, CLOSED, CLOSED_PLAIN, CLOSED_SNAKE_CASE, Display, EXPLICIT_END, ExitPlan, Momentum, PREPARED_SOURCE, ReportSpec, SIGNAL_INPUTS, SignalConditions, record_features, replay_bars, single_clock, studio, trend_features, valid_market_price};
use crate::{Result, formula::ScalarFormula, invalid, plan::Task, workflow::WorkflowGraph};

pub const PLAN_VERSION: &str = "ati-studio-historical-plan.v2";
// Match the SDK transport cap, including per-bar context publication receipts.
const MAX_PLAN_BYTES: usize = 16 * 1024 * 1024;
pub(super) const MAX_BATCH: usize = 8192;
pub(super) const MAX_ROWS: usize = 3_000_000;
pub(super) const BAR_BYTES: usize = 53;
const GRAPH: &str = "82317208905ea353bf111bced44ff2e40c0221feb62ccc8a5e0e7224c1e714c0";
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
    execution_start: Option<i64>,
    end: i64,
    workflow: Value,
    request: Value,
    request_identity: Option<Value>,
    report_only: bool,
    chart: Option<Chart>,
    backtest_metadata: Option<Value>,
    risk_spec: Option<Value>,
    account_configuration: Option<Value>,
    instrument: Option<single_clock::report::Instrument>,
    inline_stress: Option<crate::simulation_stress::Config>,
    simulation_order_reference: Option<studio::simulation::OrderReference>,
    simulation_execution_calibration: Option<studio::asset_execution::Calibration>,
    candidate_workflow_hash: Option<String>,
    candidate_source_identity: Option<Value>,
    inline_backtest_analysis: Option<crate::backtest_analysis::InlineConfig>,
    fixed_risk_calendar: Option<single_clock::session::FixedCalendar>,
    entry_day_calendars: Option<single_clock::entry_budget::DayCalendars>,
    market_close_clocks: Option<single_clock::market_close::Rules>,
    cash_session_closes: Option<Vec<i64>>,
    cash_feature_calendar: Option<Vec<(i64,i64)>>,
    daily_clock_owner: Option<single_clock::daily_clock::Owner>,
    observed_bar_day_policy_hash: Option<String>,
    source_execution_receipt: Option<single_clock::source_pine::HistoryReceipt>,
    certified_source_calendar_hash: Option<String>,
    uploaded_bars_receipt: Option<UploadReceipt>,
    #[cfg_attr(not(feature = "studio-script"), allow(dead_code))]
    coded_indicator_metadata: Option<Value>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct UploadReceipt {
    bytes: u64,
    sha256: String,
}

impl UploadReceipt {
    fn restore(self, source: &mut impl Read, request: &mut Value) -> Result<()> {
        let mut body = Vec::new();
        source.take(self.bytes).read_to_end(&mut body)?;
        if body.len() as u64 != self.bytes || format!("{:x}", Sha256::digest(&body)) != self.sha256 {
            return Err(invalid("RUST_STUDIO_UPLOADED_BARS_RECEIPT_MISMATCH"));
        }
        let rows: Vec<Value> = serde_json::from_slice(&body)?;
        if rows.iter().any(|row| !row.is_object()) {
            return Err(invalid("RUST_STUDIO_UPLOADED_BARS_INVALID"));
        }
        request["dataSource"]["bars"] = Value::Array(rows);
        Ok(())
    }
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

fn compile_market_momentum_nodes(workflow: &Value) -> Result<Value> {
    let graph = WorkflowGraph::compile(workflow)?;
    let mut roles = BTreeMap::new();
    roles.insert("output", graph.output());
    for (parent, port, role, kind) in [
        ("output", "decision", "decision", "decision.signal_rule_engine"),
        ("decision", "features", "consume", "feature.state_machine"),
        ("consume", "features", "signal_asof", "feature.asof_join"),
        ("signal_asof", "primary", "main_features", "feature.indicator_pack"),
        ("signal_asof", "contextFeatures", "signal_conditions", "feature.computation_transform"),
        ("signal_conditions", "features", "trend_asof", "feature.asof_join"),
        ("trend_asof", "primary", "pivot_select", "feature.state_machine"),
        ("trend_asof", "contextFeatures", "trend_features", "feature.indicator_pack"),
        ("pivot_select", "features", "signal_features", "feature.indicator_pack"),
        ("main_features", "bars", "source_main", "source.market_bars"),
        ("signal_features", "bars", "source_signal", "source.market_bars"),
        ("trend_features", "bars", "source_trend", "source.market_bars"),
    ] {
        let node = graph.single_input(roles[parent], port)?;
        if graph.node_type(node) != kind {
            return Err(invalid(format!("RUST_STUDIO_NODE_UNSUPPORTED: {node} ({kind} required here)")));
        }
        roles.insert(role, node);
    }
    if graph.node_type(graph.output()) != "execution.trade_signal_batch" {
        return Err(invalid("RUST_STUDIO_SIGNAL_OUTPUT_UNSUPPORTED"));
    }
    let aliases: BTreeMap<_, _> = roles.into_iter().map(|(role, id)| (id, role)).collect();
    let resolve = |id: &mut Value| -> Result<()> {
        let role = id.as_str().and_then(|id| aliases.get(id))
            .ok_or_else(|| invalid("RUST_STUDIO_GRAPH_UNSUPPORTED"))?;
        *id = json!(role);
        Ok(())
    };
    let mut canonical = workflow.clone();
    let nodes = canonical["nodes"].as_array_mut().expect("validated workflow nodes");
    if nodes.len() != aliases.len() || aliases.len() != 13 {
        return Err(invalid("RUST_STUDIO_GRAPH_UNSUPPORTED"));
    }
    for node in &mut *nodes {
        resolve(&mut node["nodeId"])?;
    }
    nodes.sort_by(|left, right| left["nodeId"].as_str().cmp(&right["nodeId"].as_str()));
    let edges = canonical["edges"].as_array_mut().expect("validated workflow edges");
    for edge in &mut *edges {
        resolve(&mut edge["fromNodeId"])?;
        resolve(&mut edge["toNodeId"])?;
    }
    edges.sort_by_cached_key(Value::to_string);
    resolve(&mut canonical["outputNodeId"])?;
    for (group, field) in [
        ("dataSubscriptionSpec", "subscriptions"),
        ("executionProfile", "subscriptionTargets"),
    ] {
        if let Some(items) = canonical[group][field].as_array_mut() {
            for item in items {
                if let Some(source) = item.get_mut("metadata").and_then(|metadata| metadata.get_mut("source")) {
                    resolve(source)?;
                }
            }
        }
    }
    Ok(canonical)
}

struct MarketMomentumPlan {
    indicators: Momentum,
    conditions: SignalConditions,
    exits: ExitPlan,
}

fn compile_signal_condition(graph: &mut Value, id: &str) -> Result<ScalarFormula> {
    let nodes = graph["nodes"].as_array_mut().expect("validated nodes");
    let condition = nodes.iter_mut().find(|node| node["nodeId"] == "signal_conditions")
        .and_then(|node| node["config"]["computations"].as_array_mut())
        .and_then(|computations| computations.iter_mut().find(|formula| formula["id"] == id))
        .and_then(|formula| formula["parameters"].get_mut("expression"))
        .ok_or_else(|| invalid("RUST_STUDIO_SIGNAL_FORMULA_MISSING"))?;
    let formula = ScalarFormula::compile(
        condition.as_str().ok_or_else(|| invalid("RUST_STUDIO_SIGNAL_FORMULA_INVALID"))?,
        &SIGNAL_INPUTS,
    )?;
    if !formula.supports_bounded_transform() {
        return Err(invalid("historical signal formula requires an unsupported bounded transform"));
    }
    // Only crossing and trend slots are boolean inputs in this feature contract.
    if !formula.returns_boolean(&[1, 4]) {
        return Err(invalid("historical entry formula must return a boolean"));
    }
    *condition = json!("");
    Ok(formula)
}

fn exit_parameter(graph: &mut Value, semantic: &str, field: &str) -> Result<f64> {
    let parameter = graph["runtimeSpecs"]["eeSpec"]["rules"].as_array_mut()
        .and_then(|rules| rules.iter_mut().find(|rule| rule["semantic"] == semantic))
        .and_then(|rule| rule["triggerParams"].get_mut(field))
        .ok_or_else(|| invalid("RUST_STUDIO_EXIT_PARAM_MISSING"))?;
    let value = parameter.as_f64().filter(|value| value.is_finite() && *value > 0.0)
        .ok_or_else(|| invalid("RUST_STUDIO_EXIT_PARAM_INVALID"))?;
    *parameter = json!(0);
    Ok(value)
}

fn compile(workflow: &Value) -> Result<MarketMomentumPlan> {
    if workflow["metadata"].as_object().is_some_and(|metadata| {
        metadata.keys().any(|key| !matches!(key.as_str(), "researchDefinition" | "auditProvenance"))
    }) {
        return Err(invalid("RUST_STUDIO_GRAPH_METADATA_UNSUPPORTED"));
    }
    let mut graph = compile_market_momentum_nodes(workflow)?;
    let object = graph.as_object_mut().ok_or_else(|| invalid("RUST_STUDIO_GRAPH_UNSUPPORTED"))?;
    for key in PRESENTATION_FIELDS {
        object.remove(*key);
    }
    let ema = indicator_period(&mut graph, "trend_features", "ema", "length")?;
    let rsi = indicator_period(&mut graph, "signal_features", "rsi", "length")?;
    let fast = indicator_period(&mut graph, "signal_features", "macd", "fastLength")?;
    let slow = indicator_period(&mut graph, "signal_features", "macd", "slowLength")?;
    let smoothing = indicator_period(&mut graph, "signal_features", "macd", "signalLength")?;
    let conditions = SignalConditions {
        long: compile_signal_condition(&mut graph, "long_condition")?,
        short: compile_signal_condition(&mut graph, "short_condition")?,
    };
    let exits = ExitPlan {
        reference_offset_ticks: exit_parameter(&mut graph, "hard_stop.reference_price", "offsetTicks")?,
        reward_risk: exit_parameter(&mut graph, "take_profit.rr", "rr")?,
    };
    if exits.reference_offset_ticks.fract() != 0.0 {
        return Err(invalid("historical reference stop offset must be an integer tick count"));
    }
    let nodes = graph["nodes"].as_array_mut().expect("validated nodes");
    for node in nodes {
        let object = node.as_object_mut().ok_or_else(|| invalid("RUST_STUDIO_GRAPH_UNSUPPORTED"))?;
        object.remove("title");
        object.remove("description");
    }
    if fast >= slow || format!("{:x}", Sha256::digest(graph.to_string())) != GRAPH {
        return Err(invalid("RUST_STUDIO_GRAPH_UNSUPPORTED"));
    }
    Ok(MarketMomentumPlan {
        indicators: Momentum { ema, macd: [fast, slow, smoothing], rsi }, conditions, exits,
    })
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

pub(super) fn research_window(request: &Value) -> Result<Option<(DateTime<Utc>, DateTime<Utc>)>> {
    let Some(window) = request["execution"].get("researchDataWindow") else { return Ok(None) };
    let parse = |value: &Value| value.as_str().and_then(|clock| DateTime::parse_from_rfc3339(clock).ok())
        .map(|clock| clock.to_utc()).ok_or_else(|| invalid("research_data_window_invalid"));
    if window.as_object().is_none_or(|fields| fields.len() != 2) {
        return Err(invalid("research_data_window_invalid"));
    }
    let (start, end) = (parse(&window["startTime"])?, parse(&window["endTime"])?);
    if start >= end { return Err(invalid("research_data_window_invalid")); }
    if parse(&request["startTime"])? < start || parse(&request["endTime"])? > end {
        return Err(invalid("research_data_window_violation"));
    }
    Ok(Some((start, end)))
}

const RESEARCH_COVERAGE_FIELDS: &[&str] = &["researchBarCoveragePolicy", "researchSourceBarCoverage",
    "researchDatasetRoles", "researchContextHistoryRequirements", "researchContextSourceWindows",
    "researchContextReadWindows", "researchContextEvaluationStartTime"];

fn check_research_coverage(request: &Value, admission: bool) -> Result<()> {
    let execution = &request["execution"];
    let coverage = &execution["researchBarCoveragePolicy"];
    let refresh = request["refreshResearchSourceCoverage"] == true;
    if coverage.is_null() {
        if refresh || RESEARCH_COVERAGE_FIELDS[1..].iter().any(|field| !execution[*field].is_null()) {
            return Err(invalid("research context requires bar coverage evidence"));
        }
        return Ok(());
    }
    let exact_policy = json!({"schemaVersion":"research-bar-coverage-policy.v1",
        "maxMissingBarRatio":0.005, "denominator":"expected_session_bars", "missingBarAction":"skip"});
    if coverage != &exact_policy {
        return Err(invalid("unsupported research bar coverage policy"));
    }
    if execution["researchSourceBarCoverage"].as_array().is_none_or(Vec::is_empty)
        || !admission && (refresh || request["marketDataSnapshotLocator"].as_str().is_none_or(str::is_empty))
    {
        return Err(invalid("research source bar coverage requires valid prepared references"));
    }
    Ok(())
}

fn verify_window_epoch(request: &Value, field: &str, projected: i64, lower_bound: bool) -> Result<()> {
    let matching = request[field].as_str().and_then(|value| DateTime::parse_from_rfc3339(value).ok())
        .is_some_and(|value| {
            value.timestamp() + i64::from(lower_bound && value.timestamp_subsec_nanos() != 0)
                == projected
        });
    if matching {
        Ok(())
    } else {
        Err(invalid("RUST_STUDIO_PLAN_WINDOW_MISMATCH"))
    }
}

fn check_envelope(plan: &Plan, admission: bool) -> Result<()> {
    if plan.schema_version != PLAN_VERSION
        || plan.run_id.is_empty()
        || plan.run_id.len() > 128
        || !plan.run_id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
        || plan.end <= plan.start
        || plan.execution_start.is_some_and(|start| start < plan.start || start > plan.end)
        || [plan.start, plan.end].iter().any(|&t| DateTime::from_timestamp(t, 0).is_none())
        || plan.request["workflowId"].as_str().is_none_or(str::is_empty)
        || plan.request["workflowId"] != plan.workflow["workflowId"]
    {
        return Err(invalid("RUST_STUDIO_PLAN_INVALID"));
    }
    studio::shadow::validate_supported(&plan.request, &plan.workflow, plan.kind == "simulation")?;
    verify_window_epoch(&plan.request, "startTime", plan.start, true)?;
    verify_window_epoch(&plan.request, "endTime", plan.end, false)?;
    let research_window = research_window(&plan.request)?;
    check_research_coverage(&plan.request, admission)?;
    let uploaded = plan.request["dataSource"]["type"] == "uploaded_dataset";
    if uploaded && (plan.kind != "backtest" || plan.request["dataSource"]["bars"] != json!([])
        || !plan.request["execution"]["sourceExecutionContract"].is_null()
        || research_window.is_some()
        || plan.daily_clock_owner.is_some() || plan.observed_bar_day_policy_hash.is_some())
        || plan.uploaded_bars_receipt.as_ref().is_some_and(|receipt|
            !uploaded || receipt.bytes < 2 || receipt.sha256.len() != 64
                || !receipt.sha256.bytes().all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase())) {
        return Err(invalid("RUST_STUDIO_UPLOADED_BARS_INVALID"));
    }
    if plan.simulation_execution_calibration.as_ref()
        .is_some_and(|profile| plan.kind != "simulation" || !profile.valid())
    {
        return Err(invalid("RUST_STUDIO_SIMULATION_EXECUTION_CALIBRATION_INVALID"));
    }
    if plan.simulation_order_reference.as_ref().is_some_and(|reference| plan.kind != "simulation" || !reference.valid()) {
        return Err(invalid("RUST_STUDIO_SIMULATION_ORDER_REFERENCE_INVALID"));
    }
    Ok(())
}

fn check_request(plan: &Plan, task: Task) -> Result<(f64, f64)> {
    if matches!(task, Task::Backtest) {
        let strategy_inputs = &plan.request["parameters"]["strategyInputs"];
        if !strategy_inputs.is_object() {
            return Err(invalid("RUST_STUDIO_STRATEGY_INPUTS_INVALID"));
        }
        single_clock::validate_strategy_inputs(&plan.workflow, strategy_inputs)?;
    }
    if plan.risk_spec.as_ref().is_some_and(|risk| {
        risk["schemaVersion"] != "strategy-risk-runtime.v3"
            || risk["rules"].as_object().is_none_or(|groups| {
                groups.values().any(|rules| rules.as_array().is_none_or(|rules| !rules.is_empty()))
            })
    }) {
        return Err(invalid("RUST_STUDIO_UNEXPECTED_RISK_PLAN"));
    }
    let cash = plan.request["execution"]["initialCash"].as_f64()
        .filter(|cash| cash.is_finite() && *cash > 0.0)
        .ok_or_else(|| invalid("RUST_STUDIO_CASH_INVALID"))?;
    let ticks = plan.request["execution"]["slippageModel"]["ticks"].as_f64()
        .filter(|ticks| matches!(*ticks, 0.0 | 1.0 | 2.0))
        .ok_or_else(|| invalid("RUST_STUDIO_SLIPPAGE_UNSUPPORTED"))?;
    let defaults = match task {
        Task::Backtest => include_str!("studio/contracts/backtest-request.json"),
        Task::Simulation => include_str!("studio/contracts/simulation-request.json"),
    };
    let mut defaults: Value = serde_json::from_str(defaults)?;
    let mut actual = plan.request.clone();
    let frozen_coverage = !actual["execution"]["researchBarCoveragePolicy"].is_null();
    for value in [&mut defaults, &mut actual] {
        if matches!(task, Task::Backtest) {
            value["parameters"]["strategyInputs"] = json!({});
        }
        if let Some(context) = value.get_mut("workerContext").and_then(Value::as_object_mut) {
            for key in [
                "__cloudTenantId__", "cloudTenantId", "tenantId", "__cloudUserId__", "cloudUserId", "userId",
                "__cloudRoles__", "__cloudIsAdmin__", "__cloudCreditReferenceId__",
                "__cloudCreditReason__", "__cloudCreditAmount__", "__cloudAsyncMaxConcurrentJobs__",
                "__cloudAsyncPriority__", "__cloudBatchBacktestEnabled__", "__cloudUserLanguage__",
                "__cloudExecutionResolution__",
            ] {
                context.remove(key);
            }
            if frozen_coverage {
                context.retain(|key, _| !key.starts_with("__cloudResearch"));
            }
        }
        if frozen_coverage {
            if let Some(execution) = value["execution"].as_object_mut() {
                for field in RESEARCH_COVERAGE_FIELDS { execution.remove(*field); }
            }
            value.as_object_mut().expect("validated Studio request").remove("refreshResearchSourceCoverage");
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

pub(super) struct Bars<'a, R> {
    source: &'a mut R,
    step: i64,
    upper: i64,
    previous: Option<i64>,
    count: usize,
    identity: Option<String>,
    batch: Vec<u8>,
    index: usize,
    complete: bool,
    preserve_close_aliases: bool,
    tick_size: f64,
    owned_daily:bool,
    expected_open:Option<i64>,
    preserve_chart_fields: bool,
}

pub(super) const CHART_FIELDS: u16 = 64;
pub(super) const MAX_CHART_FIELDS_BYTES: usize = 32_768;

pub(super) struct Frame {
    pub(super) bar:Bar,
    pub(super) daily:Option<single_clock::daily_clock::Row>,
    pub(super) daily_evidence: Option<Box<single_clock::daily_clock::Evidence>>,
    pub(super) chart_fields: Option<Box<serde_json::Map<String, Value>>>,
}

impl From<Bar> for Frame {
    fn from(bar:Bar)->Self { Self {bar,daily:None,daily_evidence:None,chart_fields:None} }
}

impl Frame {
    pub(super) fn average_volume(&self) -> Option<f64> {
        self.chart_fields.as_ref().and_then(|fields| fields.get("averageVolume"))
            .and_then(single_clock::lifecycle::numeric).filter(|volume| *volume > 0.0)
    }
}

impl<'a, R: Read> Bars<'a, R> {
    fn new(source: &'a mut R, step: i64, upper: i64) -> Self {
        Self {
            source, step, upper, previous: None, count: 0, identity: None, batch: Vec::new(), index: 0,
            complete: false, preserve_close_aliases: false, tick_size: 0.25,owned_daily:false,expected_open:None,
            preserve_chart_fields: false,
        }
    }

    pub(super) fn instrument(source: &'a mut R, step: i64, upper: i64, tick_size: f64) -> Self {
        Self { tick_size, preserve_close_aliases: true, ..Self::new(source, step, upper) }
    }

    pub(super) fn with_chart_fields(mut self) -> Self {
        self.preserve_chart_fields = true;
        self
    }

    pub(super) fn context(source: &'a mut R, step: i64, upper: i64) -> Self {
        Self { tick_size: 0.0, preserve_close_aliases: true, ..Self::new(source, step, upper) }
    }

    pub(super) fn with_identity(mut self, (symbol, timeframe): (&str, &str)) -> Self {
        self.identity = Some(format!("{symbol}/{timeframe}"));
        self
    }

    fn owned_daily(source:&'a mut R,upper:i64,tick_size:f64)->Self {
        Self {owned_daily:true,..Self::instrument(source,86_400,upper,tick_size)}
    }

    fn read(&mut self) -> Result<Option<Frame>> {
        let item_bytes = BAR_BYTES + if self.owned_daily { single_clock::daily_clock::WIRE_BYTES } else { 0 };
        if self.index == self.batch.len() {
            let rows = length(self.source)?;
            if rows == 0 {
                if self.count == 0 {
                    return Err(invalid("RUST_STUDIO_EMPTY_SOURCE"));
                }
                return Ok(None);
            }
            if rows > MAX_BATCH {
                return Err(invalid("RUST_STUDIO_SOURCE_LIMIT"));
            }
            let observed = self.count + rows;
            if observed > MAX_ROWS {
                let fallback = format!("{}s", self.step);
                let source = self.identity.as_deref().unwrap_or(&fallback);
                return Err(invalid(format!(
                    "RUST_STUDIO_SOURCE_LIMIT: source={source}, rowsAtLeast={observed}, limit={MAX_ROWS}"
                )));
            }
            self.batch.resize(rows * item_bytes, 0);
            self.source.read_exact(&mut self.batch)?;
            self.index = 0;
        }
        let bytes = &self.batch[self.index..self.index + item_bytes];
        self.index += item_bytes;
        let time = i64::from_le_bytes(bytes[..8].try_into()?);
        let clock = i32::from_le_bytes(bytes[8..12].try_into()?);
        let [open, high, low, close, volume] = std::array::from_fn(|index| {
            let start = 12 + index * 8;
            f64::from_le_bytes(bytes[start..start + 8].try_into().expect("bar value"))
        });
        let mut source_flags = u16::from(bytes[52]);
        let mut allowed_flags = EXPLICIT_END | CLOSED;
        if self.preserve_close_aliases {
            allowed_flags |= CLOSED_SNAKE_CASE | CLOSED_PLAIN | super::COLUMNAR_SOURCE | super::DATABENTO_TRADE_BARS;
        }
        if self.preserve_chart_fields {
            allowed_flags |= CHART_FIELDS;
        }
        // Bit 16 on the wire is reserved for the pinned Chicago daily context.
        // It cannot turn a regular daily label or a primary bar into a shorter bar.
        let daily_context = source_flags & 16 != 0 && self.preserve_close_aliases
            && self.identity.as_deref() == Some("MNQ/1d") && self.step == 86_400 && source_flags & CLOSED != 0;
        let end = if daily_context {
            source_flags &= !16;
            let day = DateTime::from_timestamp(time, 0).ok_or_else(||invalid("invalid daily label"))?.date_naive();
            day.and_hms_opt(17,0,0).and_then(|close|close.and_local_timezone(chrono_tz::America::Chicago).single())
                .ok_or_else(||invalid("invalid Chicago daily boundary"))?.timestamp()
        } else { time.checked_add(self.step).ok_or_else(|| invalid("RUST_STUDIO_BAR_INVALID"))? };
        if time % self.step != 0
            || self.previous.is_some_and(|previous| previous >= time)
            || time > self.upper
            || DateTime::from_timestamp(time, 0).is_none()
            || !(0..86_400).contains(&clock)
            || i64::from(clock).rem_euclid(60) != end.rem_euclid(60)
            || source_flags & !allowed_flags != 0
            || !volume.is_finite()
            || volume < 0.0
            || low > open.min(close)
            || high < open.max(close)
            || [open, high, low, close].into_iter().any(|price| !price.is_finite() || price <= 0.0
                || self.tick_size > 0.0 && !valid_market_price(price, self.tick_size))
        {
            return Err(invalid("RUST_STUDIO_BAR_INVALID"));
        }
        if self.preserve_close_aliases {
            source_flags |= PREPARED_SOURCE;
        }
        let (daily, daily_evidence) = if self.owned_daily {
            let row = single_clock::daily_clock::Row::decode(time,&bytes[BAR_BYTES..])?;
            if self.previous.is_some() && self.expected_open != Some(row.open) {
                return Err(invalid("daily_clock_next_session_missing"));
            }
            self.expected_open = row.expected;
            let size = length(self.source)?;
            if !(1..=single_clock::daily_clock::MAX_EVIDENCE_BYTES).contains(&size) {
                return Err(invalid("daily_clock_report_receipt_size_invalid"));
            }
            let mut extension = vec![0; size];
            self.source.read_exact(&mut extension)?;
            let evidence = serde_json::from_slice(&extension)?;
            row.validate_evidence(time, &evidence)?;
            (Some(row), Some(Box::new(evidence)))
        } else { (None, None) };
        let chart_fields = if source_flags & CHART_FIELDS != 0 {
            source_flags &= !CHART_FIELDS;
            let size = length(self.source)?;
            if !(1..=MAX_CHART_FIELDS_BYTES).contains(&size) {
                return Err(invalid("RUST_STUDIO_CHART_FIELDS_TOO_LARGE"));
            }
            let mut extension = vec![0; size];
            self.source.read_exact(&mut extension)?;
            Some(Box::new(serde_json::from_slice(&extension)?))
        } else { None };
        self.previous = Some(time);
        self.count += 1;
        Ok(Some(Frame {bar:Bar { start: time, end, open, high, low, close, ny_close_second: clock, volume, source_flags },
            daily,daily_evidence,chart_fields}))
    }
}

impl<R: Read> Bars<'_,R> {
    pub(super) fn next_frame(&mut self) -> Option<Result<Frame>> {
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

impl<R: Read> Iterator for Bars<'_, R> {
    type Item = Result<Bar>;
    fn next(&mut self) -> Option<Self::Item> {
        self.next_frame().map(|frame|frame.map(|frame|frame.bar))
    }
}

pub(super) fn read_plan<T: DeserializeOwned>(source: &mut impl Read) -> Result<(T, String)> {
    let plan_size = length(source)?;
    if !(1..=MAX_PLAN_BYTES).contains(&plan_size) {
        return Err(invalid("RUST_STUDIO_PLAN_SIZE_INVALID"));
    }
    let mut bytes = vec![0; plan_size];
    source.read_exact(&mut bytes)?;
    let plan = serde_json::from_slice(&bytes)?;
    Ok((plan, format!("{:x}", Sha256::digest(bytes))))
}

fn single_clock_width(request: &Value) -> Option<i64> {
    let timeframe = request["timeframe"].as_str()?;
    if request["timeframes"] != json!([timeframe]) {
        return None;
    }
    single_clock::timeframe_width(timeframe)
}

fn native_workflow_width(plan: &Plan) -> Result<Option<i64>> {
    if plan.workflow["workflowConfig"]["conditionalRoutingEnabled"] == true {
        return Ok(plan.request["timeframe"].as_str().and_then(single_clock::timeframe_width));
    }
    if let Some(width) = single_clock_width(&plan.request) {
        return Ok(Some(width));
    }
    match single_clock::compile_for_request(&plan.workflow, &plan.request, plan.kind == "simulation") {
        Ok(program) => Ok(program.requires_context().then(|| single_clock::timeframe_width(program.timeframe)).flatten()),
        Err(_) if compile_market_momentum_nodes(&plan.workflow).is_ok() => Ok(None),
        Err(error) => Err(error),
    }
}

fn source_execution(plan: &Plan, admission: bool) -> Result<Option<single_clock::source_pine::Contract>> {
    let execution = &plan.request["execution"];
    if execution["sourceExecutionContract"].is_null() {
        if plan.source_execution_receipt.is_some() || ["sourceExecutionHistoryBinding", "sourceExecutionFeeOverride",
            "sourceScoringContract", "sourceSelectionBinding"].iter().any(|&key| !execution[key].is_null())
        {
            return Err(invalid("source_execution_history_without_contract"));
        }
        return Ok(None);
    }
    if single_clock_width(&plan.request).is_none() || plan.daily_clock_owner.is_some() {
        return Err(invalid("source_execution_requires_single_instrument_historical_clock"));
    }
    single_clock::validate_strategy_inputs(&plan.workflow, &plan.request["parameters"]["strategyInputs"])?;
    single_clock::source_pine::Contract::validate(&plan.request, &plan.workflow, plan.source_execution_receipt.as_ref(),
        plan.certified_source_calendar_hash.as_deref(),
        plan.risk_spec.as_ref(), admission).map(Some)
}

#[cfg(unix)]
pub(crate) fn source_order(mut source: impl Read) -> Result<Vec<(String, String)>> {
    let (mut plan, _) = read_plan::<Plan>(&mut source)?;
    check_envelope(&plan, false)?;
    take_replay_configuration(&mut plan, ModelReplay::Task, false)?;
    if source_execution(&plan, false)?.is_some() {
        let symbol = plan.request["symbols"][0].as_str().expect("validated source symbol");
        let timeframe = plan.request["timeframe"].as_str().expect("validated source timeframe");
        return Ok(vec![(symbol.to_owned(), timeframe.to_owned())]);
    }
    if native_workflow_width(&plan)?.is_some() {
        let program = single_clock::compile_for_request(&plan.workflow, &plan.request, plan.kind == "simulation")?;
        let primary = program.source();
        let contexts = program.context_sources();
        let include_primary = !contexts.contains(&primary);
        Ok(contexts.into_iter().chain(include_primary.then_some(primary))
            .map(|(symbol, frame)| (symbol.to_owned(), frame.to_owned())).collect())
    } else {
        check_request(&plan, Task::parse(&plan.kind)?)?;
        compile(&plan.workflow)?;
        Ok(["15m", "5m", "1m"].into_iter().map(|frame| ("MNQ".to_owned(), frame.to_owned())).collect())
    }
}

pub fn check(source: impl Read) -> Result<()> {
    check_task(source, ModelReplay::Task)
}

pub(crate) fn check_local_model(source: impl Read) -> Result<()> {
    check_task(source, ModelReplay::Execution)
}

pub(crate) fn check_local_candidate_report(source: impl Read) -> Result<()> {
    check_task(source, ModelReplay::CandidateReport)
}

fn has_frozen_model_overlay(request: &Value) -> bool {
    ["mlDecisionOverlay", "mlSignalScoreOverlay", "mlTargetPositionOverlay"]
        .iter().any(|field| !request[*field].is_null())
}

fn check_task(mut source: impl Read, mode: ModelReplay) -> Result<()> {
    let (mut plan, _) = read_plan::<Plan>(&mut source)?;
    check_envelope(&plan, true)?;
    let configuration = take_replay_configuration(&mut plan, mode, true)?;
    let task = Task::parse(&plan.kind)?;
    if let Some(owner) = source_execution(&plan, true)? {
        let start = plan.start;
        let width = single_clock_width(&plan.request).expect("validated source timeframe");
        let (_, _, _, workflow, terms) = prepare_single_clock(plan, width, true, Some(&owner))?;
        return owner.check(&workflow, start, &terms);
    }
    if let Some(width) = native_workflow_width(&plan)? {
        #[cfg(feature = "studio-script")]
        let coded_indicator_metadata = plan.coded_indicator_metadata.take();
        let (start, _, _, workflow, plan) = prepare_single_clock(plan, width, true, None)?;
        let mut program = single_clock::compile_for_request(&workflow, &plan.request, matches!(task, Task::Simulation))?;
        #[cfg(feature = "studio-script")]
        program.bind_coded_indicator_metadata(coded_indicator_metadata)?;
        plan.check_source(program.source())?;
        program.bind_cash(&plan)?;
        program.ledger(&workflow, start, plan.mode(), plan.execution, plan.risk_enabled(),
            task_exit_rules(&plan.request, &workflow)?.as_ref())?.bind_policy(&plan)?;
    } else {
        if configuration.original_request.is_some() {
            return Err(invalid("model replay and candidate capture require a native historical workflow"));
        }
        check_request(&plan, task)?;
        compile(&plan.workflow)?;
    }
    Ok(())
}

fn prepare_single_clock(plan: Plan, width: i64, admission: bool, source: Option<&single_clock::source_pine::Contract>)
    -> Result<(i64, i64, bool, Value, single_clock::report::Plan)> {
    let execution_start = plan.execution_start.unwrap_or(plan.start);
    let chart = plan.chart.map(|chart| single_clock::report::Chart {
        points: chart.points, window_ends: chart.window_ends,
        estimated_bars: chart.estimated_bars.unwrap_or_else(|| ((plan.end - execution_start + width - 1) / width + 1) as usize),
    });
    let report = single_clock::report::Plan::prepared(
        plan.kind, plan.run_id, plan.request, plan.request_identity, plan.risk_spec, chart, plan.backtest_metadata, plan.instrument,
        plan.account_configuration, plan.fixed_risk_calendar, plan.entry_day_calendars, plan.market_close_clocks,
        plan.cash_session_closes, plan.cash_feature_calendar, plan.daily_clock_owner, plan.observed_bar_day_policy_hash, admission,
        source,
    )?;
    Ok((execution_start, plan.end, plan.report_only, plan.workflow, report))
}

pub(super) fn task_exit_rules(request: &Value, workflow: &Value) -> Result<Option<Value>> {
    let exit = &request["exitEngine"];
    let compiled = &exit["compiledSpec"];
    let lifecycle = |rules: Vec<Value>| json!({"schemaVersion":"strategy-exit-lifecycle.v3","rules":rules});
    if exit["source"] == "strategy_signal" {
        let enabled_exit = |rules: &Value| rules.as_array().into_iter().flatten().any(|rule| rule["enabled"] != false);
        let reachable = workflow["nodes"].as_array().into_iter().flatten()
            .filter(|node| node["enabled"] != false)
            .any(|node| {
                if cfg!(feature = "studio-script") && node["type"] == "decision.coded_signal" {
                    // Script output actions are determined at replay time.
                    // The compiled historical graph already binds this producer.
                    return true;
                }
                if node["type"] != "decision.signal_rule_engine" { return false; }
                let config = &node["config"];
                enabled_exit(&config["exitRules"]) || config["featureSets"].as_array().into_iter().flatten()
                    .any(|group| enabled_exit(&group["exitRules"]))
            });
        if !reachable { return Err(invalid("strategy signal exit requires a reachable exit rule")); }
        return Ok(Some(lifecycle(vec![json!({
            "ruleId":"reverse_signal.reduce_then_close","semantic":"reverse_signal.reduce_then_close",
            "layer":"state","enabled":true,
            "triggerParams":{"mode":"close_immediately","policy":"close_only","ownershipScope":"any_route"},
        })])));
    }
    if compiled.is_null() { return Ok(None); }
    let strategy = &compiled["strategyEESpec"];
    let supported = compiled["schemaVersion"] == "ee.v2" && compiled["enabled"] == true
        && compiled["mode"] == "strategy_first" && compiled["accountEESpec"].is_null()
        && strategy["scope"] == "strategy_position" && strategy["target"]["symbols"] == request["symbols"]
        && strategy["target"]["positionScope"] == "strategy_symbol_position"
        && strategy["runtime"] == json!({"evaluationFrequency":"on_bar_close","timeframe":request["timeframe"],
            "priceSource":"close","allowIntrabarRiskExit":true,"allowIntrabarProfitUpdate":false})
        && strategy["arbitration"] == json!({"decisionPolicy":"highest_priority",
            "profitLayerMayOnlyTightenRisk":true,"oneCloseActionPerEvaluation":true});
    if !supported { return Err(invalid("unsupported frozen task exit lifecycle")); }
    let mut rules = Vec::new();
    for layer in ["risk", "profit", "state"] {
        let items = strategy["layers"][layer].as_array().ok_or_else(||invalid("missing frozen exit layer"))?;
        for rule in items {
            if rule["enabled"] == false { continue; }
            let id = rule["ruleId"].as_str().ok_or_else(||invalid("missing frozen exit rule identity"))?;
            let mut params = rule["params"].as_object().cloned().ok_or_else(||invalid("invalid frozen exit parameters"))?;
            let defaults = match (layer,id,rule["type"].as_str()) {
                ("risk", "hard_stop.fixed_points" | "hard_stop.atr_multiple", Some("hardStop")) =>
                    json!({"orderType":"stop_market","triggerMode":"realtime_price"}),
                ("profit", "take_profit.rr", Some("takeProfit")) =>
                    json!({"action":"exit_position","orderType":"limit","triggerMode":"realtime_price"}),
                ("profit", "trailing_stop.atr", Some("trailingStop")) =>
                    json!({"monotonic":true,"triggerMode":"bar_close_confirmed","monitorTimeframe":request["timeframe"]}),
                ("state", "reverse_signal.reduce_then_close", Some("reverseSignal")) => json!({}),
                _ => return Err(invalid("unsupported rule in frozen task exit lifecycle")),
            };
            for (key, expected) in defaults.as_object().expect("known exit defaults") {
                if params.remove(key).as_ref() != Some(expected) {
                    return Err(invalid("unsupported order or price mode in frozen task exit rule"));
                }
            }
            rules.push(json!({"ruleId":id,"semantic":id,"layer":layer,"enabled":true,"triggerParams":params}));
        }
    }
    Ok(Some(lifecycle(rules)))
}

pub(super) fn ready(receipt: &[u8]) -> Result<()> {
    let mut output = io::stdout().lock();
    output.write_all(receipt)?;
    output.flush()?;
    Ok(())
}

pub fn run(output: &Path, source: impl Read) -> Result<()> {
    run_with_trace_limit(output, source, studio::trace::DEFAULT_LIMIT)
}

pub(super) fn run_with_trace_limit(output: &Path, source: impl Read, trace_limit: usize) -> Result<()> {
    run_task(output, source, trace_limit, ModelReplay::Task)
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum ModelReplay {
    Task,
    Projection,
    Execution,
    Counterfactual,
    CandidateReport,
}

pub(crate) fn run_local_ml_replay(output: &Path, source: impl Read, candidate_execution: bool) -> Result<()> {
    let mode = if candidate_execution { ModelReplay::Execution } else { ModelReplay::Projection };
    run_task(output, source, studio::trace::DEFAULT_LIMIT, mode)
}

pub(crate) fn run_local_candidate_ledger(output: &Path, source: impl Read) -> Result<()> {
    run_task(output, source, studio::trace::DEFAULT_LIMIT, ModelReplay::Counterfactual)
}

pub(crate) fn run_local_candidate_report(output: &Path, source: impl Read) -> Result<()> {
    run_task(output, source, studio::trace::DEFAULT_LIMIT, ModelReplay::CandidateReport)
}

struct ReplayConfiguration {
    mode: ModelReplay,
    original_request: Option<Value>,
    candidate_context: Option<(String, Option<Value>)>,
    overlay: Option<Value>,
}

fn take_replay_configuration(plan: &mut Plan, mode: ModelReplay, admission: bool) -> Result<ReplayConfiguration> {
    let has_overlay = has_frozen_model_overlay(&plan.request);
    let mode = match mode {
        ModelReplay::Task if plan.request["candidateLedgerCapture"]["enabled"] == true => ModelReplay::CandidateReport,
        ModelReplay::Task if has_overlay => ModelReplay::Execution,
        other => other,
    };
    let original_request = (mode != ModelReplay::Task).then(|| plan.request.clone());
    if original_request.is_some() && !plan.request["execution"]["sourceExecutionContract"].is_null() {
        return Err(invalid("model replay and candidate capture require a native historical workflow"));
    }
    let candidate_context = if matches!(mode, ModelReplay::Counterfactual | ModelReplay::CandidateReport) {
        Some(take_candidate_capture(plan, admission)?)
    } else {
        if plan.candidate_workflow_hash.is_some() || plan.candidate_source_identity.is_some() {
            return Err(invalid("candidate context requires candidate capture"));
        }
        None
    };
    let overlay = if matches!(mode, ModelReplay::Projection | ModelReplay::Execution)
        || mode == ModelReplay::CandidateReport && has_overlay {
        Some(take_local_overlay(plan)?)
    } else {
        None
    };
    Ok(ReplayConfiguration { mode, original_request, candidate_context, overlay })
}

fn take_candidate_capture(plan: &mut Plan, admission: bool) -> Result<(String, Option<Value>)> {
    let hash = plan.candidate_workflow_hash.take().filter(|hash| hash.len() == 64
        && hash.bytes().all(|byte| byte.is_ascii_hexdigit() && !byte.is_ascii_uppercase()))
        .ok_or_else(|| invalid("candidate counterfactual requires its frozen workflow identity"))?;
    let source_identity = plan.candidate_source_identity.take();
    let capture = &plan.request["candidateLedgerCapture"];
    let has_binding = plan.request["marketDataSourceBindings"].as_object().is_some_and(|bindings| !bindings.is_empty());
    if plan.kind != "simulation" || capture["enabled"] != true || !matches!(capture["clockProfile"].as_str(),
        Some("PRIMARY_BAR" | "RTH_1M_TO_5M_V1"))
        || plan.daily_clock_owner.is_some() || plan.request["workflowVersion"].is_null()
        || has_binding != source_identity.is_some() && !(admission && plan.request["marketDataSnapshotLocator"].is_null())
        || source_identity.as_ref().is_some_and(|identity| identity["endExclusive"] != true)
    {
        return Err(invalid("unsupported isolated candidate clock or task"));
    }
    check_rth_candidate_binding(&plan.request)?;
    plan.request["candidateLedgerCapture"]["enabled"] = json!(false);
    Ok((hash, source_identity))
}

fn check_rth_candidate_binding(request: &Value) -> Result<()> {
    if request["candidateLedgerCapture"]["clockProfile"] != "RTH_1M_TO_5M_V1" {
        return Ok(());
    }
    if request["timeframe"] != "1m" {
        return Err(invalid("candidate_clock_profile_timeframe_mismatch"));
    }
    let symbol = request["symbols"][0].as_str().ok_or_else(|| invalid("candidate_clock_requires_bound_source"))?;
    let binding = &request["marketDataSourceBindings"][format!("{symbol}|1m")];
    if binding["sourceVersionId"].as_str().is_none_or(str::is_empty) {
        return Err(invalid("candidate_clock_requires_bound_source"));
    }
    Ok(())
}

fn take_local_overlay(plan: &mut Plan) -> Result<Value> {
    if plan.kind != "simulation" || plan.daily_clock_owner.is_some() {
        return Err(invalid("ml_local_replay_configuration_invalid"));
    }
    let score = plan.request["mlSignalScoreOverlay"].take();
    let target = plan.request["mlTargetPositionOverlay"].take();
    let candidate = plan.request["mlDecisionOverlay"].take();
    if candidate.is_object() {
        check_rth_candidate_binding(&plan.request)?;
    }
    match (score, target, candidate) {
        (Value::Null, Value::Object(target), Value::Null) => Ok(Value::Object(target)),
        (Value::Object(score), Value::Null, Value::Null) => Ok(Value::Object(score)),
        (Value::Null, Value::Null, Value::Object(candidate)) => Ok(Value::Object(candidate)),
        _ => Err(invalid("ml_local_replay_overlay_required")),
    }
}

fn bind_independent_sources(
    program: &mut single_clock::Program<'_>, plan: &single_clock::report::Plan, end: i64, source: &mut impl Read,
) -> Result<Option<Vec<Frame>>> {
    let primary = program.source();
    let mut buffered_primary = None;
    if program.requires_context() {
        let contexts = program.context_sources();
        let matching_source = (primary.0, "1m");
        if plan.minute_matching && !contexts.contains(&matching_source) {
            return Err(invalid("minute_matching_bound_1m_source_required"));
        }
        let mut series: Vec<_> = contexts.iter().copied().collect();
        if !contexts.contains(&primary) { series.push(primary); }
        let catalog = serde_json::to_string(&series)?;
        ready(format!("READY SOURCES {catalog}\n").as_bytes())?;
        for (symbol, frame) in contexts {
            let context_width = single_clock::timeframe_width(frame).expect("validated ASOF timeframe");
            if (symbol, frame) == primary {
                let mut input = if plan.daily_clock_owner.is_some() {
                    Bars::owned_daily(&mut *source, end, plan.market_bar_price_tick())
                } else {
                    Bars::instrument(&mut *source, context_width, end, plan.market_bar_price_tick())
                }.with_identity(primary).with_chart_fields();
                let frames = std::iter::from_fn(|| input.next_frame()).collect::<Result<Vec<_>>>()?;
                let rows = frames.iter().map(|frame| frame.bar).collect::<Arc<[_]>>();
                program.bind_context((symbol, frame), &rows);
                buffered_primary = Some(frames);
            } else {
                let key = (symbol, frame);
                let matching = plan.minute_matching && key == matching_source;
                // The prepared source transport still owns the frozen read fence.
                let upper = if matching { end.div_euclid(300) * 300 + 240 } else { program.context_end(key, end) };
                let rows = Bars::context(&mut *source, context_width, upper)
                    .with_identity(key).collect::<Result<Arc<[_]>>>()?;
                if matching { program.bind_matching_minutes(&rows); }
                program.bind_context(key, &rows);
            }
        }
    } else {
        ready(format!("READY {}\n", program.timeframe).as_bytes())?;
    }
    Ok(buffered_primary)
}

fn model_primary_frames(
    buffered: Option<Vec<Frame>>, source: &mut impl Read, primary: (&str, &str), width: i64, end: i64, tick: f64,
) -> Result<Vec<Frame>> {
    let frames = if let Some(frames) = buffered {
        frames
    } else {
        let mut bars = Bars::instrument(&mut *source, width, end, tick).with_identity(primary).with_chart_fields();
        std::iter::from_fn(|| bars.next_frame()).collect::<Result<_>>()?
    };
    if source.read(&mut [0])? != 0 { return Err(invalid("RUST_STUDIO_TRAILING_INPUT")); }
    Ok(frames)
}

fn run_task(output: &Path, source: impl Read, trace_limit: usize, mode: ModelReplay) -> Result<()> {
    let clock = Instant::now();
    let mut source = BufReader::new(source);
    let (mut plan, plan_digest) = read_plan::<Plan>(&mut source)?;
    check_envelope(&plan, false)?;
    let ReplayConfiguration { mode, original_request: report_request, candidate_context, overlay } =
        take_replay_configuration(&mut plan, mode, false)?;
    let counterfactual = candidate_context.is_some();
    let capture_model_candidates = mode == ModelReplay::CandidateReport && overlay.is_some();
    let model_replay = overlay.is_some();
    let simulation_order_reference = plan.simulation_order_reference.take();
    let simulation_execution_calibration = plan.simulation_execution_calibration.take();
    let task = Task::parse(&plan.kind)?;
    let inline_stress = plan.inline_stress.take();
    let inline_backtest_analysis = plan.inline_backtest_analysis.take();
    let upload = plan.uploaded_bars_receipt.take();
    if (plan.request["dataSource"]["type"] == "uploaded_dataset") != upload.is_some() {
        return Err(invalid("RUST_STUDIO_UPLOADED_BARS_RECEIPT_MISMATCH"));
    }
    if inline_stress.is_some() && (!matches!(task,Task::Simulation) || plan.request["postRunAnalyses"]["monteCarloStress"]["enabled"]!=true) {
        return Err(invalid("inline stress is not enabled for the historical task"));
    }
    if inline_backtest_analysis.is_some() && (!matches!(task, Task::Backtest)
        || plan.request["postRunAnalyses"]["monteCarlo"]["enabled"] != true) {
        return Err(invalid("inline backtest analysis is not enabled for the historical task"));
    }
    if let Some(owner) = source_execution(&plan, false)? {
        let start = plan.start;
        let width = single_clock_width(&plan.request).expect("validated source timeframe");
        let (_, end, report_only, workflow, terms) = prepare_single_clock(plan, width, false, Some(&owner))?;
        let symbol = terms.request["symbols"][0].as_str().expect("validated source symbol");
        let timeframe = terms.request["timeframe"].as_str().expect("validated source timeframe");
        let capture = single_clock::report::Capture::new(output, &terms, start, end, report_only, trace_limit)?;
        ready(format!("READY {timeframe}\n").as_bytes())?;
        let bars = Bars::instrument(&mut source, width, end, terms.market_bar_price_tick()).with_identity((symbol, timeframe));
        let mut input = owner.replay(workflow, bars, &terms, capture, start, plan_digest)?;
        input.spec.simulation_order_reference = simulation_order_reference;
        input.spec.simulation_execution_calibration = simulation_execution_calibration;
        if source.read(&mut [0])? != 0 { return Err(invalid("RUST_STUDIO_TRAILING_INPUT")); }
        return studio::build(input, output, task, report_only, clock, false, inline_stress, inline_backtest_analysis);
    }
    if let Some(width) = native_workflow_width(&plan)? {
        #[cfg(feature = "studio-script")]
        let coded_indicator_metadata = plan.coded_indicator_metadata.take();
        let (start, end, report_only, workflow, plan) = prepare_single_clock(plan, width, false, None)?;
        let mut program = single_clock::compile_for_request(&workflow, &plan.request, matches!(task, Task::Simulation))?;
        #[cfg(feature = "studio-script")]
        program.bind_coded_indicator_metadata(coded_indicator_metadata)?;
        plan.check_source(program.source())?;
        let mut ledger = program.ledger(&workflow, start, plan.mode(), plan.execution, plan.risk_enabled(),
            task_exit_rules(&plan.request, &workflow)?.as_ref())?;
        let capture = single_clock::report::Capture::new(output, &plan, start, end, report_only, trace_limit)?;
        let primary = program.source();
        let buffered_primary = bind_independent_sources(&mut program, &plan, end, &mut source)?;
        let empty_simulation_shadow = matches!(task, Task::Simulation) && !plan.request["unifiedRuntimeShadow"].is_null();
        if counterfactual || overlay.is_some() || empty_simulation_shadow {
            let frames = model_primary_frames(buffered_primary, &mut source, primary, width, end, plan.market_bar_price_tick())?;
            let rows: Vec<_> = frames.iter().map(|frame| frame.bar).collect();
            let mut projection = if let Some(overlay) = overlay {
                if overlay["schemaVersion"].as_str().is_some_and(|schema| schema.starts_with("ml-candidate-decision-overlay.")) {
                    let projection = program.candidate_projection(&rows, start, &mut ledger, overlay, &plan.request)?;
                    if !report_only || mode == ModelReplay::Projection {
                        studio::write_json(output, "candidate-projection.json", &projection)?;
                    }
                    if mode == ModelReplay::Projection { return Ok(()); }
                    ledger = program.ledger(&workflow, start, plan.mode(), plan.execution, plan.risk_enabled(),
                        task_exit_rules(&plan.request, &workflow)?.as_ref())?;
                    projection
                } else {
                    let split = rows.partition_point(|bar| bar.start < start);
                    super::ml_projection::project_market_bars(overlay, primary.0, &rows[split..])?
                }
            } else if empty_simulation_shadow {
                json!({"signals":[]})
            } else {
                let (hash, source_identity) = candidate_context.as_ref().expect("validated candidate context");
                let (outcomes, signals) = single_clock::counterfactual::replay(&mut program, &workflow, &plan, (&rows, &frames), start,
                    task_exit_rules(&plan.request, &workflow)?.as_ref(), hash, source_identity.as_ref())?;
                studio::write_json(output, "candidate-ledger.json", &outcomes)?;
                if mode == ModelReplay::Counterfactual { return Ok(()); }
                json!({"signals":signals})
            };
            let Some(Value::Array(signals)) = projection.get_mut("signals").map(Value::take) else {
                return Err(invalid("ml_projected_signals_invalid"));
            };
            if capture_model_candidates {
                let (hash, identity) = candidate_context.as_ref().expect("validated candidate context");
                let outcomes = single_clock::counterfactual::capture(&program, &workflow, &plan, (&rows, &frames), start,
                    task_exit_rules(&plan.request, &workflow)?.as_ref(), (hash, identity.as_ref()), &signals, None)?;
                studio::write_json(output, "candidate-ledger.json", &outcomes)?;
            }
            let mut signals = super::ml_projection::ProjectedSignals::new(signals)?;
            let mut input = program.replay_report(&workflow, frames.into_iter().map(Ok), ledger, capture,
                &plan, start, plan_digest, Some(&mut signals))?;
            let execution_risks = std::mem::take(&mut signals.execution_risks);
            let (signal_events, risk_events, exit_events) = signals.finish()?;
            let super::ReportReplay::SingleClock(facts) = &input.replay else {
                return Err(invalid("ml_local_replay_report_missing"));
            };
            let orders = super::ml_projection::estimate_orders(
                &risk_events, &plan.request, &input.spec.run_id, start, end, simulation_execution_calibration.as_ref())?;
            let final_orders = if counterfactual && !capture_model_candidates {
                Some(super::ml_projection::retain_final_orders(&orders, &execution_risks, start, end)?)
            } else { None };
            let diagnostic_risks = if final_orders.is_some() { &execution_risks } else { &risk_events };
            let diagnostics = super::ml_projection::diagnostics(
                &signal_events, diagnostic_risks, &exit_events, final_orders.as_ref().unwrap_or(&orders),
                &projection["metrics"], &plan.request,
                end - start, simulation_order_reference.as_ref());
            if !report_only {
                let path = output.join("ml-execution-evidence.json");
                let mut receipt = BufWriter::new(fs::File::create_new(path)?);
                serde_json::to_writer(&mut receipt, &json!({
                    "schemaVersion":"local-frozen-ml-execution-evidence.v1",
                    "projection":projection["metrics"],"signalEvents":signal_events,"riskEvents":risk_events,"orders":orders,
                    "exitEvents":exit_events,"diagnostics":diagnostics,"executionTrace":facts.trace,"tradeList":facts.trades,
                }))?;
                receipt.flush()?;
            }
            if source.read(&mut [0])? != 0 {
                return Err(invalid("RUST_STUDIO_TRAILING_INPUT"));
            }
            if let Some(request) = report_request {
                input.spec.request = Some(request);
            }
            let (orders, risk_events, pre_execution) = if let Some(final_orders) = final_orders {
                (final_orders, execution_risks.clone(), Some((risk_events, orders)))
            } else { (orders, risk_events, None) };
            input.spec.model_report = Some(studio::ModelReport {
                diagnostics, orders, bars:rows, risk_events, signal_events, exit_events, execution_risks, pre_execution,
            });
            input.spec.simulation_order_reference = simulation_order_reference;
            input.spec.simulation_execution_calibration = simulation_execution_calibration;
            return studio::build(input, output, task, report_only, clock, false, inline_stress, None);
        }
        let mut input = if let Some(rows) = buffered_primary {
            program.replay_report(&workflow, rows.into_iter().map(Ok), ledger, capture, &plan, start, plan_digest, None)?
        } else if plan.daily_clock_owner.is_some() {
            let mut bars = Bars::owned_daily(&mut source,end,plan.market_bar_price_tick()).with_identity(primary).with_chart_fields();
            program.replay_report(&workflow, std::iter::from_fn(||bars.next_frame()), ledger, capture, &plan, start, plan_digest, None)?
        } else {
            let mut bars = Bars::instrument(&mut source, width, end, plan.market_bar_price_tick()).with_identity(primary).with_chart_fields();
            program.replay_report(&workflow, std::iter::from_fn(||bars.next_frame()), ledger, capture, &plan, start, plan_digest, None)?
        };
        input.spec.simulation_order_reference = simulation_order_reference;
        input.spec.simulation_execution_calibration = simulation_execution_calibration;
        if let Some(receipt) = upload {
            let request = input.spec.request.as_mut().ok_or_else(|| invalid("missing uploaded backtest request"))?;
            receipt.restore(&mut source, request)?;
        }
        if source.read(&mut [0])? != 0 {
            return Err(invalid("RUST_STUDIO_TRAILING_INPUT"));
        }
        // The worker transport owns the report readback after successful exit.
        return studio::build(input, output, task, report_only, clock, false, inline_stress, inline_backtest_analysis);
    }
    if counterfactual || model_replay {
        return Err(invalid("local model evidence requires a native historical workflow"));
    }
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
    ready(b"READY\n")?;
    let trend = trend_features(Bars::new(&mut source, 900, plan.end).with_identity(("MNQ", "15m")), params.indicators.ema)?;
    fs::create_dir(output)?;
    let evidence = output.join("rust-features");
    fs::create_dir(&evidence)?;
    let signals = record_features(
        &evidence, Bars::new(&mut source, 300, plan.end).with_identity(("MNQ", "5m")), &trend,
        params.indicators, Some(&params.conditions), !plan.report_only,
    )?;
    let input = replay_bars(
        &evidence,
        ReportSpec {
            start: plan.execution_start.unwrap_or(plan.start), end: plan.end, primary_bar_seconds: 60, run_id: plan.run_id,
            initial_cash: cash, slippage_ticks,
            quantity: 1.0, round_trip_fee: super::ledger::FEE_PER_SIDE * 2.0, stock_fees: None, crypto_market: None,
            point_value: crate::plan::POINT_VALUE, tick_size: crate::plan::TICK_SIZE,
            request: Some(plan.request), request_identity: plan.request_identity,
            backtest_metadata: plan.backtest_metadata, simulation_order_reference, simulation_execution_calibration,
            model_report: None, record_account: matches!(task, Task::Simulation),
            trace_limit,
            manifest_digest: plan_digest, workflow: plan.workflow,
        },
        Bars::new(&mut source, 60, plan.end).with_identity(("MNQ", "1m")),
        &signals, None, stride, true, display, params.exits,
    )?;
    if source.read(&mut [0])? != 0 {
        return Err(invalid("RUST_STUDIO_TRAILING_INPUT"));
    }
    studio::build(input, output, task, plan.report_only, clock, false, inline_stress, inline_backtest_analysis)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn projected_seconds_stay_inside_the_original_legacy_window() {
        let request = json!({"startTime":"2025-12-31T00:00:00.000001-05:00",
            "endTime":"2025-12-31T23:59:59.999999-05:00"});
        let start = DateTime::parse_from_rfc3339(request["startTime"].as_str().unwrap()).unwrap().timestamp();
        let end = DateTime::parse_from_rfc3339(request["endTime"].as_str().unwrap()).unwrap().timestamp();
        assert!(verify_window_epoch(&request, "startTime", start + 1, true).is_ok());
        assert!(verify_window_epoch(&request, "endTime", end, false).is_ok());
        assert!(verify_window_epoch(&request, "startTime", start, true).is_err());
        assert!(verify_window_epoch(&request, "endTime", end + 1, false).is_err());
    }

    #[test]
    fn prepared_futures_audit_retains_source_and_cost_stress_metadata() {
        let mut request: Value = serde_json::from_str(include_str!("studio/contracts/backtest-request.json")).unwrap();
        request["timeframe"] = json!("5m");
        request["timeframes"] = json!(["5m"]);
        request["risk"]["enabled"] = json!(false);
        request["risk"]["mode"] = json!("disabled");
        request["marketDataAdjustmentView"] = json!("qfq_split");
        request["execution"]["executionContractHash"] = json!("a".repeat(64));
        request["execution"]["executionProfileId"] = json!("execution_profile.default.v1");
        request["execution"]["fillProfileId"] = json!("fill_profile.next_bar_open.v1");
        let prepare = |request: &Value| {
            let plan: Plan = serde_json::from_value(json!({"schemaVersion": PLAN_VERSION,
                "kind": "backtest", "runId": "admission", "start": 0, "end": 300,
                "workflow": {}, "request": request, "reportOnly": false})).unwrap();
            prepare_single_clock(plan, 300, true, None).map(|(_, _, _, _, report)| report)
        };
        assert_eq!(prepare(&request).expect("baseline preparation").request, request);
        request["execution"]["costStressProfileName"] = json!("base");
        assert_eq!(prepare(&request).expect("cost-stress preparation").request, request);

        request["execution"]["unexpectedFillOverride"] = json!(true);
        assert!(prepare(&request).is_err());
        request["execution"].as_object_mut().unwrap().remove("unexpectedFillOverride");
        request["execution"]["costStressProfileName"] = json!({"ticks": 0});
        assert!(prepare(&request).is_err());
    }

    #[test]
    fn source_prefix_evaluation_window_matches_only_the_authorized_score() {
        // Synthetic DEVELOPMENT request projected by the original Audit source-prefix contract.
        let request: Value = serde_json::from_str(include_str!("studio/contracts/source-prefix-request.json")).unwrap();
        let source = &request["execution"]["sourceExecutionContract"];
        let hash = &request["execution"]["sourceExecutionHistoryBinding"]["contractHash"];
        let workflow = json!({"workflowId":request["workflowId"], "metadata":{
            "sourceExecutionContract":source, "sourceExecutionContractHash":hash},
            "runtimeSpecs":{"eeSpec":{"rules":[{
                "ruleId":"source-pine-atr-bracket", "layer":"state", "enabled":true,
                "semantic":"source_execution.pine_atr_bracket.v1", "triggerParams":{
                    "schemaVersion":source["schemaVersion"], "sourceHash":source["sourceHash"],
                    "sourceCodeHash":source["sourceCodeHash"], "contractHash":hash,
                    "instrumentId":source["instrumentId"]}
            }]}}});
        let admit = |request: &Value| {
            let epoch = |field: &str| DateTime::parse_from_rfc3339(request[field].as_str().unwrap()).unwrap().timestamp();
            let data = serde_json::to_vec(&json!({"schemaVersion":PLAN_VERSION, "kind":"backtest",
                "runId":"admission", "start":epoch("startTime"), "end":epoch("endTime"),
                "request":request, "workflow":workflow, "reportOnly":false})).unwrap();
            let mut packet = (data.len() as u32).to_le_bytes().to_vec();
            packet.extend(data);
            check(&packet[..])
        };
        admit(&request).expect("replay starts at origin and scoring starts later");
        let mut offset = request.clone();
        offset["execution"]["researchEvaluationWindow"]["startTime"] = json!("2020-02-01T10:30:00-05:00");
        admit(&offset).expect("equivalent instant");
        let mut absent = request.clone();
        absent["execution"].as_object_mut().unwrap().remove("researchEvaluationWindow");
        admit(&absent).expect("optional evaluation window");
        for (path, value) in [
            ("/execution/researchEvaluationWindow/startTime", request["startTime"].clone()),
            ("/execution/researchEvaluationWindow/startTime", json!("2020-02-01T15:30:00.001Z")),
            ("/execution/researchEvaluationWindow/endTime", json!("2020-02-02T15:59:59Z")),
            ("/execution/researchEvaluationWindow/stageKey", json!("R08")),
            ("/startTime", json!("2020-01-02T15:29:59Z")),
            ("/endTime", json!("2020-02-02T15:59:59Z")),
            ("/execution/sourceScoringContract/authorizedReadEndExclusive", json!("2020-02-02T15:59:59Z")),
            ("/execution/sourceScoringContract/historyBindingHash", json!("0".repeat(64))),
            ("/execution/sourceScoringContract/scope", json!("HOLDOUT")),
            ("/execution/sourceExecutionContract", Value::Null),
            ("/execution/sourceScoringContract", Value::Null),
        ] {
            let mut altered = request.clone();
            *altered.pointer_mut(path).unwrap() = value;
            assert!(admit(&altered).is_err(), "{path}");
        }
    }

    #[test]
    fn accepts_legacy_market_metadata_only_on_its_original_replay_contract() {
        let mut request: Value = serde_json::from_str(include_str!("studio/contracts/backtest-request.json")).unwrap();
        request["timeframe"] = json!("1m");
        request["timeframes"] = json!(["1m"]);
        request["risk"]["enabled"] = json!(false);
        request["risk"]["mode"] = json!("disabled");
        request["dataSource"] = json!({"type":"market_data_service"});
        request["startTime"] = json!("2025-01-01T00:00:00Z");
        request["endTime"] = json!("2025-01-02T00:00:00Z");
        request["execution"]["accountProfileRef"] = request["taskTemplateId"].clone();
        request["execution"]["legacyCatalogSourcePin"] =
            json!({"schemaVersion":"original-audit-legacy-catalog-source-pin.v1"});
        request["execution"]["sourceIdentityPolicy"] =
            json!({"schemaVersion":"original-audit-source-policy.v1","mode":"CURRENT_READABLE_SOURCE_V1"});
        request["execution"]["researchEvaluationWindow"] = json!({"stageKey":"R05",
            "startTime":"2024-12-31T19:00:00-05:00","endTime":"2025-01-02T00:00:00Z"});
        let prepare = |request: &Value| {
            let plan: Plan = serde_json::from_value(json!({"schemaVersion": PLAN_VERSION,
                "kind": "backtest", "runId": "admission", "start": 1735689600, "end": 1735776000,
                "workflow": {}, "request": request, "reportOnly": false})).unwrap();
            prepare_single_clock(plan, 60, true, None).map(|(_, _, _, _, report)| report)
        };
        assert_eq!(prepare(&request).expect("legacy metadata").request, request);
        let mut invalid = request.clone();
        invalid["execution"]["accountProfileRef"] = json!("unrelated-template");
        assert!(prepare(&invalid).is_err());
        let mut invalid = request.clone();
        invalid["execution"]["researchEvaluationWindow"]["startTime"] = json!("2025-01-01T01:00:00Z");
        assert!(prepare(&invalid).is_err());
        request["execution"]["researchEvaluationWindow"]["endTime"] = json!("2025-01-01T23:59:00Z");
        assert!(prepare(&request).is_err());
    }

    #[test]
    fn prepared_futures_simulation_retains_the_frozen_market_adjustment_view() {
        let mut request: Value = serde_json::from_str(include_str!("studio/contracts/simulation-request.json")).unwrap();
        request["timeframe"] = json!("5m");
        request["timeframes"] = json!(["5m"]);
        let prepare = |request: &Value, admission| {
            let plan: Plan = serde_json::from_value(json!({"schemaVersion": PLAN_VERSION,
                "kind": "simulation", "runId": "audit-r10-parity", "start": 0, "end": 300,
                "workflow": {}, "request": request, "reportOnly": false,
                "riskSpec": {"schemaVersion":"strategy-risk-runtime.v3", "enabled":false}})).unwrap();
            prepare_single_clock(plan, 300, admission, None).map(|(_, _, _, _, report)| report)
        };

        assert!(prepare(&request, true).is_ok());
        request["marketDataAdjustmentView"] = json!("qfq_split");
        assert_eq!(prepare(&request, true).expect("simulation admission").request, request);
        assert_eq!(prepare(&request, false).expect("prepared replay").request, request);

        request["dataSource"] = json!({"type":"uploaded_dataset"});
        assert!(prepare(&request, true).is_err());
        request.as_object_mut().unwrap().remove("dataSource");
        request["marketDataAdjustmentView"] = json!("adjusted");
        assert!(prepare(&request, true).is_err());
    }

    #[test]
    fn native_crypto_backtest_and_simulation_keep_weekend_and_exact_partial_lots() {
        const START: i64 = 1741392000; // Saturday, UTC
        const WIDTH: i64 = 21_600;
        const QUANTITY: &str = "0.01234567";
        let market = json!({
            "schemaVersion":"crypto-market.v1","marketDataInstrumentId":"crypto_spot.BTC-USDC",
            "nativeInstrumentId":"BTC-USDC","quantityUnit":"BASE","fixedQuantity":QUANTITY,
            "instrument":{"schemaVersion":"instrument.v1","instrumentId":"crypto-spot:BTC-USDC:OKX",
                "assetClass":"CRYPTO_SPOT","venue":"OKX","displaySymbol":"BTC/USDC","baseCurrency":"BTC",
                "quoteCurrency":"USDC","settlementCurrency":"USDC","contractMultiplier":"1","tickSize":"0.1",
                "quantityStep":"0.00000001","minimumQuantity":"0.00001","minimumNotional":"5",
                "tradingCalendarId":"CRYPTO_24X7","valuationPolicyId":"spot.cash.v1","metadataVersion":1}
        });
        let workflow = json!({
            "workflowId":"crypto-smoke","name":"Crypto spot smoke","outputNodeId":"output",
            "executionProfile":{"symbol":"BTC-USDC","timeframe":"6h","timezone":"UTC","mode":"research"},
            "workflowConfig":{"evaluationMode":"vectorized"},"metadata":{"cryptoMarket":market},
            "runtimeSpecs":{"riskSpec":{"schemaVersion":"strategy-risk-overlay.v3","enabled":false,"rules":{}},
                "eeSpec":{"schemaVersion":"strategy-exit-lifecycle.v3","rules":[
                    {"ruleId":"stop","enabled":true,"layer":"risk","semantic":"hard_stop.fixed_points",
                     "triggerParams":{"mode":"fixed_points","value":100}},
                    {"ruleId":"partial","enabled":true,"layer":"profit","semantic":"partial_take_profit.rr_ladder",
                     "triggerParams":{"levels":[{"atRR":1,"closePercent":0.5}]}}
                ]}},
            "nodes":[
                {"nodeId":"bars","type":"source.market_bars","enabled":true,"config":{"symbol":"BTC-USDC","timeframe":"6h"}},
                {"nodeId":"features","type":"feature.indicator_pack","enabled":true,"config":{"version":"indicator_pack.v2","derivedFeatures":{}}},
                {"nodeId":"decision","type":"decision.signal_rule_engine","enabled":true,
                 "config":{"version":"signal_rule_engine.dsl.v3","anchorInput":"features","direction":"long_only",
                    "featureSets":[{"inputAlias":"features","entryCombine":"all","exitCombine":"any",
                      "entryRules":[{"id":"entry","operator":"gt","left":{"type":"feature","ref":"close"},
                          "right":{"type":"constant","value":1}}],"exitRules":[]}]}},
                {"nodeId":"output","type":"execution.trade_signal_batch","enabled":true,"config":{}}
            ],
            "edges":[
                {"fromNodeId":"bars","toNodeId":"features","toInputKey":"bars","fromPath":"$.data.bars"},
                {"fromNodeId":"features","toNodeId":"decision","toInputKey":"features","toInputAlias":"features","fromPath":"$"},
                {"fromNodeId":"decision","toNodeId":"output","toInputKey":"decision","fromPath":"$"}
            ]
        });
        let root = std::env::temp_dir().join(format!("ati-crypto-replay-{}", std::process::id()));
        std::fs::create_dir(&root).unwrap();
        struct Temp(std::path::PathBuf);
        impl Drop for Temp { fn drop(&mut self) { let _ = std::fs::remove_dir_all(&self.0); } }
        let _cleanup = Temp(root.clone());
        for (perpetual, short) in [(false, false), (true, false), (true, true)] {
            let mut market = market.clone();
            let mut workflow = workflow.clone();
            let mut leverage_evidence = Value::Null;
            let asset = if perpetual { "CRYPTO_PERPETUAL" } else { "CRYPTO_SPOT" };
            let quantity = if perpetual { "1.23" } else { QUANTITY };
            let multiplier = if perpetual { 0.01 } else { 1.0 };
            if perpetual {
                market["marketDataInstrumentId"] = json!("crypto_future.BTC-USDC");
                market["nativeInstrumentId"] = json!("BTC-USDC-SWAP");
                market["quantityUnit"] = json!("CONTRACTS");
                market["fixedQuantity"] = json!("1.23");
                let instrument = &mut market["instrument"];
                instrument["assetClass"] = json!(asset);
                instrument["instrumentId"] = json!("crypto-perpetual:BTC-USDC:USDC:OKX");
                instrument["perpetualContractKind"] = json!("LINEAR");
                instrument["quantityStep"] = json!("0.01");
                instrument["minimumQuantity"] = json!("0.01");
                instrument["contractMultiplier"] = json!("0.01");
                workflow["metadata"]["cryptoMarket"] = market.clone();
                workflow["universeSpec"]["instrumentType"] = json!("crypto_future");
                let marks = (-1..9).map(|index| json!({
                    "startTime":crate::recorded::account::utc_clock(START + index * WIDTH),
                    "markLow":"59000","markHigh":"62000","markClose":"60500","indexClose":"60500","confirmed":true,
                })).collect::<Vec<_>>();
                leverage_evidence = json!({
                    "schemaVersion":"crypto-perpetual-replay.v1","nativeInstrumentId":"BTC-USDC-SWAP",
                    "settlementCurrency":"USDC","startTime":crate::recorded::account::utc_clock(START - WIDTH),
                    "endTimeExclusive":crate::recorded::account::utc_clock(START + 9 * WIDTH),
                    "marginModel":"isolated_linear","leverageDecimal":"3","maintenanceMarginRateDecimal":"0.01",
                    "markSourceVersionId":"test-marks","indexSourceVersionId":"test-index",
                    "fundingSourceVersionId":"test-funding","marginTierSourceVersionId":"test-tier","fundingCoverageComplete":true,
                    "markBars":marks,"funding":[{
                        "eventTime":crate::recorded::account::utc_clock(START + 2 * WIDTH),
                        "availableAt":crate::recorded::account::utc_clock(START + 2 * WIDTH + 60),
                        "settlementMarkPrice":"60200","realizedRate":"0.0001",
                    }],
                });
            }
            if short {
                workflow["nodes"][2]["config"]["direction"] = json!("short_only");
            }
            for (kind, base) in [("backtest", include_str!("studio/contracts/backtest-request.json")),
                                 ("simulation", include_str!("studio/contracts/simulation-request.json"))] {
                let mut request: Value = serde_json::from_str(base).unwrap();
                request["workflowId"] = json!("crypto-smoke");
                request["symbols"] = json!(["BTC-USDC"]);
                request["timeframes"] = json!(["6h"]);
                request["timeframe"] = json!("6h");
                request["marketDataAdjustmentView"] = json!("raw");
                request["startTime"] = json!("2025-03-08T00:00:00Z");
                request["endTime"] = json!("2025-03-09T18:00:00Z");
                request["postRunAnalyses"] = json!({});
                if kind == "backtest" {
                    request["risk"]["enabled"] = json!(false);
                    request["risk"]["mode"] = json!("disabled");
                }
                let execution = &mut request["execution"];
                execution["currency"] = json!("USDC");
                execution["cryptoMarket"] = market.clone();
                execution["defaultQuantity"] = json!(quantity.parse::<f64>().unwrap());
                execution["researchQuantity"] = json!({"mode":"FIXED","fixed":quantity});
                execution["marketSession"] = json!("CRYPTO_24X7");
                execution["feeProfileId"] = json!(if perpetual {"fee_profile.crypto_perpetual_usdc_dev_25bp.v1"}
                    else {"fee_profile.crypto_spot_usdc_dev_25bp.v1"});
                if perpetual { execution["cryptoPerpetualReplay"] = leverage_evidence.clone(); }
                execution["slippageModel"] = json!({"type":"fixed_ticks","ticks":0,"tickSize":0.1});
                let packet = serde_json::to_vec(&json!({
                    "schemaVersion":PLAN_VERSION,"kind":kind,"runId":format!("crypto-{kind}"),"workflow":workflow,"request":request,
                    "start":START,"end":START+7*WIDTH,"reportOnly":true,
                    "instrument":{"symbol":"BTC-USDC","assetClass":asset,"pointValue":multiplier,"tickSize":0.1,"feePerFill":0.0},
                    "riskSpec":if kind == "simulation" { json!({"schemaVersion":"strategy-risk-runtime.v3","enabled":false,"rules":{}}) }
                        else { Value::Null },
                })).unwrap();
                let mut input = (packet.len() as u32).to_le_bytes().to_vec();
                input.extend(packet);
                input.extend(8u32.to_le_bytes());
                for i in 0..8i64 {
                    let at = START + i * WIDTH;
                    let price = 60_000.0 + (i as f64 * if short {-100.0} else {100.0});
                    input.extend(at.to_le_bytes());
                    input.extend(((at + WIDTH).rem_euclid(86_400) as i32).to_le_bytes());
                    for value in [price, price + 10.0, price - 10.0, price, 100.0] {
                        input.extend(value.to_le_bytes());
                    }
                    input.push((EXPLICIT_END | CLOSED) as u8);
                }
                input.extend(0u32.to_le_bytes());
                let output = root.join(format!("{asset}-{kind}-{short}"));
                run(&output, &input[..]).unwrap();
                let report: Value = serde_json::from_slice(&std::fs::read(output.join("studio-report.json")).unwrap()).unwrap();
                let trades = report["tradeList"].as_array().unwrap();
                assert_eq!(trades.len(), 2);
                assert_eq!(trades[0]["side"], if short {"SHORT"} else {"LONG"});
                assert_eq!(trades[0]["entryTime"], "2025-03-08T06:00:00Z");
                assert_eq!(trades[0]["quantityDecimal"], if perpetual {"0.61"} else {"0.00617283"});
                assert_eq!(trades[1]["quantityDecimal"], if perpetual {"0.62"} else {"0.00617284"});
                assert_eq!(trades[1]["remainingQuantityDecimal"], "0");
                if perpetual {
                    let funding = |index: usize| trades[index]["fundingAmountDecimal"].as_str().unwrap().parse::<f64>().unwrap();
                    let sign = if short {1.0} else {-1.0};
                    assert!((funding(0) - sign * 0.036722).abs() < 1e-12);
                    assert!((funding(1) - sign * 0.037324).abs() < 1e-12);
                }
                assert!(trades.iter().all(|trade| trade["commissionDecimal"].is_string()));
                assert_eq!(report["dataDayEquityContract"]["timezone"], "UTC");
            }
        }
    }

    #[test]
    fn frozen_research_window_checks_evaluation_times_in_utc() {
        let mut request = json!({"startTime":"2026-01-05T14:30:00Z", "endTime":"2026-01-05T21:00:00Z",
            "execution":{"researchDataWindow":{"startTime":"2026-01-05T09:25:00-05:00", "endTime":"2026-01-05T16:00:00-05:00"}}});
        assert!(research_window(&request).unwrap().is_some());
        request["endTime"] = json!("2026-01-05T21:00:00.000001Z");
        assert_eq!(research_window(&request).unwrap_err().to_string(), "research_data_window_violation");
    }

    #[test]
    fn restores_only_the_uploaded_rows_authenticated_by_the_plan() {
        let body = br#"[{"close":101,"volume":null}]"#;
        let receipt = || UploadReceipt {
            bytes: body.len() as u64,
            sha256: format!("{:x}", Sha256::digest(body)),
        };
        let mut request = json!({"dataSource":{"type":"uploaded_dataset","datasetId":"test"}});
        let tampered = br#"[{"close":102,"volume":null}]"#;
        let error = receipt().restore(&mut tampered.as_slice(), &mut request).unwrap_err();
        assert_eq!(error.to_string(), "RUST_STUDIO_UPLOADED_BARS_RECEIPT_MISMATCH");
        assert!(request["dataSource"].get("bars").is_none());
        receipt().restore(&mut body.as_slice(), &mut request).unwrap();
        assert_eq!(request["dataSource"]["bars"], json!([{"close":101,"volume":null}]));
        assert_eq!(request["dataSource"]["datasetId"], "test");
    }

    #[test]
    fn plan_reader_accepts_large_proofs_and_rejects_oversized_headers() {
        let clock = json!({"timestamp":"2025-01-02T14:00:00Z","availableAt":"2025-01-02T15:00:00Z"});
        let proof = json!({"contextProof":{"observations":vec![clock; 9000]}});
        let data = serde_json::to_vec(&proof).unwrap();
        assert!(data.len() > 512 * 1024);
        let mut packet = (data.len() as u32).to_le_bytes().to_vec();
        packet.extend_from_slice(&data);
        let (decoded, digest) = read_plan::<Value>(&mut packet.as_slice()).unwrap();
        assert_eq!(decoded, proof);
        assert_eq!(digest, format!("{:x}", Sha256::digest(data)));
        let oversized = ((MAX_PLAN_BYTES + 1) as u32).to_le_bytes();
        assert_eq!(read_plan::<Value>(&mut oversized.as_slice()).unwrap_err().to_string(), "RUST_STUDIO_PLAN_SIZE_INVALID");
    }

    fn frame(bytes: &mut Vec<u8>, time: i64) {
        bytes.extend_from_slice(&1u32.to_le_bytes());
        bar_bytes(bytes, time);
    }

    fn bar_bytes(bytes: &mut Vec<u8>, time: i64) {
        bytes.extend_from_slice(&time.to_le_bytes());
        bytes.extend_from_slice(&34_500i32.to_le_bytes());
        for value in [100.0f64, 101.0, 99.0, 100.25, 20.0] {
            bytes.extend_from_slice(&value.to_le_bytes());
        }
        bytes.push((EXPLICIT_END | CLOSED) as u8);
    }

    #[test]
    fn minute_context_preserves_all_rows_to_its_three_million_limit() {
        struct MinuteWire {
            next: usize,
            count: usize,
            batch: std::io::Cursor<Vec<u8>>,
        }

        impl Read for MinuteWire {
            fn read(&mut self, out: &mut [u8]) -> std::io::Result<usize> {
                if self.batch.position() as usize == self.batch.get_ref().len() {
                    let count = (self.count - self.next).min(MAX_BATCH);
                    self.batch.set_position(0);
                    let bytes = self.batch.get_mut();
                    bytes.clear();
                    bytes.extend_from_slice(&(count as u32).to_le_bytes());
                    for index in self.next..self.next + count {
                        bar_bytes(bytes, index as i64 * 60);
                    }
                    self.next += count;
                }
                self.batch.read(out)
            }
        }

        let wire = |count| MinuteWire { next: 0, count, batch: std::io::Cursor::new(Vec::new()) };
        let upper = 3_000_001 * 60;
        let mut accepted = wire(3_000_000);
        let rows = Bars::context(&mut accepted, 60, upper).with_identity(("MNQ", "1m"))
            .collect::<Result<Arc<[_]>>>().unwrap();
        assert_eq!(rows.len(), 3_000_000);
        assert_eq!(rows[2_125_959].start, 2_125_959 * 60);
        assert_eq!(rows.last().unwrap().end, 3_000_000 * 60);
        drop(rows);

        let mut excess = wire(3_000_001);
        let error = Bars::context(&mut excess, 60, upper).with_identity(("MNQ", "1m"))
            .find_map(Result::err).unwrap();
        assert_eq!(error.to_string(),
            "RUST_STUDIO_SOURCE_LIMIT: source=MNQ/1m, rowsAtLeast=3000001, limit=3000000");

        let header = ((MAX_BATCH + 1) as u32).to_le_bytes();
        let mut oversized_batch = header.as_slice();
        let error = Bars::context(&mut oversized_batch, 60, upper)
            .find_map(Result::err).unwrap();
        assert_eq!(error.to_string(), "RUST_STUDIO_SOURCE_LIMIT");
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
    fn subcent_market_bar_prices_are_preserved_without_skipping_ohlc_validation() {
        let wire = |close: f64| {
            let mut bytes = Vec::new();
            frame(&mut bytes, 60);
            let close_offset = 4 + 12 + 3 * 8;
            bytes[close_offset..close_offset + 8].copy_from_slice(&close.to_le_bytes());
            bytes.extend_from_slice(&0u32.to_le_bytes());
            bytes
        };
        let observed = wire(100.1315);
        let mut stream = observed.as_slice();
        let bars = Bars::instrument(&mut stream, 60, 900, 0.0).collect::<Result<Vec<_>>>().unwrap();
        assert_eq!(bars[0].close, 100.1315);
        let mut stream = observed.as_slice();
        assert!(Bars::instrument(&mut stream, 60, 900, 0.25).next().unwrap().is_err());
        let invalid = wire(101.0015);
        let mut stream = invalid.as_slice();
        assert!(Bars::instrument(&mut stream, 60, 900, 0.0).next().unwrap().is_err());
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
