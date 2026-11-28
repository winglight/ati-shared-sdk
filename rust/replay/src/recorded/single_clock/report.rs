use std::{
    collections::BTreeMap, fs::File, io::{BufWriter, Write}, path::Path,
};

use chrono::DateTime;
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::{Result, invalid, json_line, plan::Task};

use super::{
    Execution, Manifest, SignalTraceTask, lifecycle::Events,
    super::{
        Bar, Display, ReportInput, ReportReplay, ReportSpec,
        account::{AccountReceipt, utc_clock},
        ledger::{ReportExecution, ReportFacts},
        studio::{SignalSummary, SingleClockReport, Source, trace},
    },
};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct Plan {
    schema: String,
    kind: String,
    run_id: String,
    pub(super) input_start: Option<i64>,
    pub(super) request: Value,
    request_identity: Option<Value>,
    pub(super) risk_spec: Option<Value>,
    chart: Option<Chart>,
    #[serde(skip)]
    backtest_metadata: Option<Value>,
    #[serde(skip)]
    pub(in crate::recorded) execution: Execution,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(in crate::recorded) struct Chart {
    pub(in crate::recorded) points: usize,
    pub(in crate::recorded) window_ends: Vec<i64>,
    pub(in crate::recorded) estimated_bars: usize,
}

impl Plan {
    pub(super) fn load(path: &Path) -> Result<Self> {
        let plan: Self = serde_json::from_slice(&std::fs::read(path)?)?;
        plan.validate(false)
    }

    pub(in crate::recorded) fn prepared(
        kind: String, run_id: String, request: Value, request_identity: Option<Value>,
        risk_spec: Option<Value>, chart: Option<Chart>, backtest_metadata: Option<Value>,
    ) -> Result<Self> {
        Self {
            schema: "ati-local-single-clock-studio.v1".into(), kind, run_id, input_start: None,
            request, request_identity, risk_spec, chart, backtest_metadata, execution: Execution::default(),
        }.validate(true)
    }

    fn validate(mut self, prepared: bool) -> Result<Self> {
        let plan = &self;
        let task = plan.task()?;
        let request = &plan.request;
        let simulation = matches!(task, Task::Simulation);
        let execution = &request["execution"];
        let fill = &execution["fillModel"];
        let analyses = &request["postRunAnalyses"];
        let initial_cash = execution["initialCash"].as_f64()
            .filter(|cash| cash.is_finite() && *cash > 0.0).ok_or_else(|| invalid("RUST_STUDIO_CASH_INVALID"))?;
        let slippage = &execution["slippageModel"];
        let slippage_ticks = slippage["ticks"].as_f64().filter(|ticks| matches!(*ticks, 0.0 | 1.0 | 2.0))
            .filter(|_| slippage["type"] == "fixed_ticks" && slippage["tickSize"] == 0.25)
            .ok_or_else(|| invalid("RUST_STUDIO_SLIPPAGE_UNSUPPORTED"))?;
        if plan.schema != "ati-local-single-clock-studio.v1" || plan.run_id.is_empty()
            || request["symbols"] != json!(["MNQ"]) || request["timeframe"] != "5m"
            || request["timeframes"] != json!(["5m"]) || execution["defaultQuantity"] != 1.0
            || execution["flattenAtEnd"] != true
            || execution["feeProfileId"] != "fee_profile.ibkr_default.v2"
            || execution["commissionModel"] != "ibkr"
            || !(execution["currency"].is_null() || execution["currency"] == "USD")
            || !(request["marketDataAdjustmentView"].is_null() || request["marketDataAdjustmentView"] == "raw")
            || request["taskTemplateId"] != "run_template.default"
            || request["overrideTaskTemplateSpecs"] == true
            || request["refreshResearchSourceCoverage"] == true
            || !request["unifiedRuntimeShadow"].is_null()
            || request["workerContext"].as_object().is_some_and(|context| {
                context.keys().any(|key| key.starts_with("__cloudResearch"))
            })
            || execution.as_object().is_none_or(|object| object.keys().any(|key| !matches!(key.as_str(),
                "initialCash" | "defaultQuantity" | "currency" | "commissionModel" | "feeProfileId" |
                "slippageModel" | "fillModel" | "allowPyramiding" | "flattenAtEnd" | "maxHoldingBars" |
                "slippageTicks" | "commissionMultiplier"
            ) && !execution[key].is_null()))
            || execution["allowPyramiding"] == true
            || execution["maxHoldingBars"].as_i64().is_some_and(|value| value != 0)
        {
            return Err(invalid("unsupported single-clock Studio request"));
        }
        if simulation {
            if fill != "next_bar_open" || (!prepared && plan.input_start.is_none()) || plan.chart.is_some()
                || plan.backtest_metadata.is_some()
                || plan.risk_spec.as_ref().is_none_or(|spec| spec["schemaVersion"] != "strategy-risk-runtime.v3")
                || request["template"]["templateId"] != "deployment_readiness"
                || request["template"]["templateIds"] != json!(["deployment_readiness"])
                || request["template"]["stages"] != json!([])
                || !request["template"]["profileId"].is_null()
                || request["template"]["parameterSweep"]["enabled"] == true
                || request["candidateLedgerCapture"]["enabled"] == true
                || request["optimizationObjective"] != "balanced_activity"
                || execution["slippageTicks"] != json!([0.0, 1.0, 2.0])
                || execution["commissionMultiplier"] != 1.0
                || analyses["monteCarloStress"]["enabled"] != false
                || !request["accountRiskSpec"].is_null()
            {
                return Err(invalid("unsupported single-clock Studio simulation configuration"));
            }
        } else if fill != &json!({"type":"next_bar_open"}) || plan.input_start.is_some()
            || !request["risk"]["spec"].is_null()
            || !matches!((request["risk"]["mode"].as_str(), request["risk"]["enabled"].as_bool()),
                (Some("disabled"), Some(false)) | (Some("strategy_spec"), Some(true)))
            || plan.risk_spec.as_ref().is_some_and(|spec| spec["schemaVersion"] != "strategy-risk-runtime.v3")
            || (prepared && plan.risk_enabled() != plan.risk_spec.is_some())
            || analyses["monteCarlo"]["enabled"] != false
            || request["exitEngine"]["source"] != "spec"
            || request["exitEngine"]["evaluationFrequency"] != "on_bar_close"
            || ["overrideId", "scenarioType", "scenarioParams", "compiledSpec"].iter()
                .any(|&key| !request["exitEngine"][key].is_null())
            || request["parameters"]["nodeOverrides"] != json!({})
            || request["parameters"]["workflowVariables"] != json!({})
            || request["parameters"]["strategyInputs"] != json!({})
        {
            return Err(invalid("unsupported single-clock Studio backtest configuration"));
        }
        self.execution = Execution { initial_cash, slippage_ticks };
        Ok(self)
    }

    pub(in crate::recorded) fn task(&self) -> Result<Task> {
        Task::parse(&self.kind)
    }

    pub(in crate::recorded) fn risk_enabled(&self) -> bool {
        self.kind == "simulation" || self.request["risk"]["enabled"] == true
    }

    pub(in crate::recorded) fn mode(&self) -> SignalTraceTask<'_> {
        if self.kind == "simulation" {
            SignalTraceTask::Simulation { input_start: self.input_start }
        } else {
            SignalTraceTask::Backtest { run_id: &self.run_id }
        }
    }

    fn epoch(&self, field: &str) -> Result<i64> {
        let value = self.request[field].as_str().ok_or_else(|| invalid(format!("missing Studio {field}")))?;
        Ok(DateTime::parse_from_rfc3339(value)?.timestamp())
    }

    pub(super) fn window(&self, manifest: &Manifest, workflow: &Value) -> Result<(i64, i64)> {
        let start = self.epoch("startTime")?;
        let end = self.epoch("endTime")?;
        if start < manifest.score_start || end <= start || end >= manifest.end_exclusive
            || self.request["workflowId"] != workflow["workflowId"]
            || self.request["workflowSnapshot"]["workflowId"] != workflow["workflowId"]
        {
            return Err(invalid("single-clock Studio request does not bind the fixture window"));
        }
        Ok((start, end))
    }
}

pub(in crate::recorded) struct Capture<'a> {
    plan: &'a Plan,
    start: i64,
    end: i64,
    stride: usize,
    display: Option<Display>,
    sources: BTreeMap<i64, Source>,
    trades: Vec<Value>,
    signals: SignalSummary,
    trace: Trace,
    stream: Option<BufWriter<File>>,
    account: Option<AccountReceipt>,
}

impl<'a> Capture<'a> {
    pub(in crate::recorded) fn new(
        output: &Path, plan: &'a Plan, start: i64, end: i64, report_only: bool,
    ) -> Result<Self> {
        let (display, stride) = if let Some(chart) = &plan.chart {
            if !(100..=50_000).contains(&chart.points) || chart.estimated_bars == 0
                || chart.window_ends.len() > chart.points / 2
                || chart.window_ends.windows(2).any(|window| window[0] >= window[1])
                || chart.window_ends.last().is_some_and(|last| *last != end)
            {
                return Err(invalid("unsupported single-clock Studio chart plan"));
            }
            (Some(Display::new(chart.points, chart.window_ends.clone())), chart.estimated_bars.div_ceil(chart.points))
        } else {
            (None, 1)
        };
        std::fs::create_dir(output)?;
        let stream = (!report_only).then(|| File::create_new(output.join("events.jsonl")).map(BufWriter::new)).transpose()?;
        Ok(Self {
            plan, start, end, stride, display, stream,
            sources: BTreeMap::new(), trades: Vec::new(), signals: SignalSummary::default(),
            trace: Trace::default(), account: None,
        })
    }

    pub(super) fn observe(&mut self, bar: Bar, index: usize, step: Events) -> Result<()> {
        if let Some(display) = &mut self.display {
            display.observe(index, bar, step.filled)?;
        }
        let (mut buys, mut sells, mut exits) = (0, 0, 0);
        for row in step.events {
            if row[0] == "SIGNAL" {
                match row[3].as_str() {
                    Some("BUY") => buys += 1,
                    Some("SELL") => sells += 1,
                    _ => exits += 1,
                }
            }
            self.trace.event(&self.plan.run_id, bar.end, &row)?;
            if let Some(stream) = &mut self.stream {
                json_line(stream, row)?;
            }
        }
        if buys + sells + exits > 0 {
            self.signals.bars += 1;
            self.signals.first.get_or_insert(bar.start);
            self.signals.last = Some(bar.start);
            self.signals.buys += buys;
            self.signals.sells += sells;
            self.signals.exits += exits;
        }
        for source in step.sources {
            if self.sources.insert(bar.start, source).is_some() {
                return Err(invalid("duplicate Studio entry intent on the primary clock"));
            }
        }
        self.trades.extend(step.trades);
        if step.observations.is_some() {
            self.account = step.observations;
        }
        Ok(())
    }

    pub(super) fn finish(
        mut self, mut execution: ReportExecution, workflow: Value, manifest_digest: String,
    ) -> Result<ReportInput> {
        if let Some(display) = &mut self.display {
            display.flush_window();
            let last = execution.extrema.len();
            let mut index = 0;
            execution.extrema.retain(|_| {
                index += 1;
                (index - 1) % self.stride == 0 || index == last
            });
        }
        if let Some(mut stream) = self.stream.take() {
            stream.flush()?;
        }
        if execution.bars == 0 || execution.entries.len() != self.trades.len() {
            return Err(invalid("incomplete single-clock Studio report facts"));
        }
        if self.account.is_some() && self.signals.buys + self.signals.sells != self.sources.len() {
            return Err(invalid("single-clock simulation has unsupported entry opportunity dispositions"));
        }
        let (trace, source_digest) = self.trace.finish(&self.plan.run_id, execution.bars);
        Ok(ReportInput {
            spec: ReportSpec {
                start: self.start, end: self.end, primary_bar_seconds: 300, run_id: self.plan.run_id.clone(),
                initial_cash: self.plan.execution.initial_cash, slippage_ticks: self.plan.execution.slippage_ticks,
                request: Some(self.plan.request.clone()),
                request_identity: self.plan.request_identity.clone(), backtest_metadata: self.plan.backtest_metadata.clone(),
                record_account: false, manifest_digest, workflow,
            },
            facts: ReportFacts { schema: "ati-local-single-clock-studio.v1", execution, account: self.account },
            display: self.display,
            replay: ReportReplay::SingleClock(SingleClockReport {
                sources: self.sources, trades: self.trades, trace, signals: self.signals,
                source_digest, risk_spec: self.plan.risk_spec.clone(),
            }),
        })
    }
}

const TRACE_LIMIT: usize = 5000;

#[derive(Default)]
struct Trace {
    events: Vec<Value>,
    counts: BTreeMap<String, usize>,
    digest: Sha256,
    source_digest: Sha256,
    canonical_event: Vec<u8>,
    sequence: usize,
}

impl Trace {
    fn event(&mut self, run_id: &str, close: i64, row: &Value) -> Result<()> {
        let kind = row[0].as_str().ok_or_else(|| invalid("missing lifecycle event kind"))?;
        let at = utc_clock(row[1].as_i64().ok_or_else(|| invalid("missing lifecycle event clock"))?);
        let source = row.as_array().and_then(|values| values.last()).and_then(Value::as_str)
            .ok_or_else(|| invalid("missing lifecycle source key"))?;
        let mut facts = match kind {
            "SIGNAL" => {
                self.source_digest.update(source.as_bytes());
                json!({"barIndex":row[2],"action":row[3],"symbol":row[4]})
            }
            "OPPORTUNITY" => json!({"positionOpen":row[2],"pendingEntry":row[3],"pendingExit":row[4],"accountAllowed":row[5]}),
            "RISK" if row[2] == false => json!({"allowed":false,"ruleId":row[3],"decision":row[4]}),
            "RISK" => json!({"allowed":row[2]}),
            "ORDER" => json!({"state":row[2],"quantity":1.0,"orderId":row[4]}),
            "FILL" => json!({"price":row[2],"quantity":1.0,"orderId":row[4]}),
            "ORDER_TERMINAL" => json!({"lifecycleState":row[2],"appliedEntry":row[3],"reason":row[4],"orderId":row[5]}),
            "EE_DECISION" => json!({"action":row[2],"ruleId":row[3]}),
            "EE" | "EXIT" => json!({
                "reason":row[2],"ruleId":row[3],"price":row[4],"grossPnl":row[5],"commission":row[6],
                "netPnl":row[7],"orderId":row[8],"tradeId":row[9],"quantity":1.0,
            }),
            _ => return Err(invalid("unsupported Studio lifecycle event")),
        };
        let time = if matches!(kind, "SIGNAL" | "OPPORTUNITY" | "RISK" | "ORDER") {
            facts["sourceTimestamp"] = json!(at);
            utc_clock(close)
        } else {
            at
        };
        self.sequence += 1;
        *self.counts.entry(kind.to_owned()).or_default() += 1;
        let event = json!({
            "sequence":self.sequence,"kind":kind,"runId":run_id,"eventTime":time,"sourceSignalKey":source,"facts":facts,
        });
        self.canonical_event.clear();
        serde_json::to_writer(&mut self.canonical_event, &event)?;
        self.canonical_event.push(b'\n');
        self.digest.update(&self.canonical_event);
        if self.events.len() < TRACE_LIMIT {
            self.events.push(event);
        }
        Ok(())
    }

    fn finish(self, run_id: &str, bars: usize) -> (Value, String) {
        let mut trace = json!({
            "schemaVersion":"native-execution-trace.v1","runId":run_id,"coverage":"ACTUAL_SHARED_KERNEL_OBSERVATIONS",
            "observedBars":bars,"sourceWindowCompleteness":"OWNED_BY_HISTORICAL_DATA_ADMISSION","finalChunkObserved":true,
            "eventCount":self.sequence,"counts":self.counts,"computationMetrics":trace::computation(),
            "eventStreamHash":format!("{:x}",self.digest.finalize()),"limit":TRACE_LIMIT,
            "truncated":self.sequence>TRACE_LIMIT,
        });
        trace["events"] = Value::Array(self.events);
        (trace, format!("{:x}", self.source_digest.finalize()))
    }
}
