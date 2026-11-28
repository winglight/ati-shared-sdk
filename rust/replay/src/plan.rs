use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use crate::{Result, invalid};

pub const TICK_SIZE: f64 = 0.25;
pub const POINT_VALUE: f64 = 2.0;

#[derive(Clone, Copy, Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Task {
    Backtest,
    Simulation,
}

impl Task {
    pub fn parse(name: &str) -> Result<Self> {
        match name {
            "backtest" => Ok(Self::Backtest),
            "simulation" => Ok(Self::Simulation),
            _ => Err(invalid("expected backtest or simulation")),
        }
    }
}

#[derive(Clone, Copy, Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FillModel {
    NextBarOpen,
    BarClose,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Manifest {
    schema: String,
    source: String,
    pub bars_sha256: String,
    pub row_count: usize,
    pub batch_size: usize,
    pub start: i64,
    pub end_exclusive: i64,
    pub bar_seconds: i64,
    workflow: Workflow,
    requests: Requests,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Requests {
    backtest: Execution,
    simulation: Execution,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Execution {
    initial_cash: f64,
    default_quantity: u32,
    commission_model: String,
    commission_multiplier: Option<f64>,
    fill_model: FillForm,
    slippage_model: Slippage,
    flatten_at_end: bool,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum FillForm {
    Named(FillModel),
    Object(FillSpec),
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct FillSpec {
    #[serde(rename = "type")]
    model: FillModel,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Slippage {
    #[serde(rename = "type")]
    kind: String,
    ticks: f64,
    tick_size: f64,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Workflow {
    schema_version: String,
    workflow_id: String,
    name: String,
    execution_profile: Value,
    workflow_config: Value,
    output_contract: Value,
    runtime_specs: RuntimeSpecs,
    nodes: Vec<Node>,
    edges: Vec<Edge>,
    output_node_id: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct RuntimeSpecs {
    risk_spec: Value,
    ee_spec: ExitSpec,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ExitSpec {
    schema_version: String,
    rules: Vec<ExitRule>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ExitRule {
    rule_id: String,
    layer: String,
    semantic: String,
    enabled: bool,
    trigger_params: Value,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Node {
    node_id: String,
    title: String,
    #[serde(rename = "type")]
    kind: String,
    config: Value,
}

#[derive(Deserialize, PartialEq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Edge {
    from_node_id: String,
    to_node_id: String,
    to_input_key: String,
    from_path: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct SignalConfig {
    version: String,
    direction: String,
    combine: String,
    entry_rules: Vec<EntryRule>,
    exit_rules: Vec<Value>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct EntryRule {
    id: String,
    left: Value,
    operator: String,
    right: Constant,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Constant {
    #[serde(rename = "type")]
    kind: String,
    value: f64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct FixedStop {
    mode: String,
    value: f64,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct HoldingStop {
    max_holding_bars: u32,
}

pub struct Plan {
    pub threshold: f64,
    pub stop_points: f64,
    pub max_holding_bars: u32,
    pub holding_rule_id: String,
    pub initial_cash: f64,
    pub quantity: u32,
    pub fee_per_contract: f64,
    pub fee_multiplier: f64,
    pub slippage: f64,
    pub fill: FillModel,
}

impl Manifest {
    pub fn compile(&self, task: Task) -> Result<Plan> {
        let duration = i64::try_from(self.row_count)
            .ok()
            .and_then(|rows| rows.checked_mul(self.bar_seconds));
        if self.schema != "ati-replay-fixture.v1"
            || self.source != "SYNTHETIC_TEST_ONLY"
            || self.row_count == 0
            || !(1..=8192).contains(&self.batch_size)
            || self.bar_seconds != 300
            || duration.and_then(|span| self.start.checked_add(span)) != Some(self.end_exclusive)
        {
            return Err(invalid("unsupported fixture, clock or window"));
        }
        let (threshold, stop, hold, holding_rule_id) = self.workflow.compile()?;
        let execution = match task {
            Task::Backtest => &self.requests.backtest,
            Task::Simulation => &self.requests.simulation,
        };
        let (fill, fee_multiplier) =
            match (task, &execution.fill_model, execution.commission_multiplier) {
                (Task::Backtest, FillForm::Object(fill), None) => (fill.model, 1.0),
                (Task::Simulation, FillForm::Named(fill), multiplier) => {
                    (*fill, multiplier.unwrap_or(1.0))
                }
                _ => return Err(invalid("execution settings do not match the task type")),
            };
        let fee_per_contract = execution
            .commission_model
            .strip_prefix("fixed:")
            .ok_or_else(|| invalid("only explicit fixed per-contract commission is supported"))?
            .parse::<f64>()?;
        let slippage = &execution.slippage_model;
        if execution.initial_cash <= 0.0
            || execution.default_quantity == 0
            || !execution.flatten_at_end
            || slippage.kind != "fixed_ticks"
            || slippage.tick_size != TICK_SIZE
            || slippage.ticks < 0.0
            || slippage.ticks.fract() != 0.0
            || fee_per_contract < 0.0
            || !fee_per_contract.is_finite()
            || !(1.0..=10.0).contains(&fee_multiplier)
        {
            return Err(invalid(
                "unsupported cash, quantity, commission or slippage settings",
            ));
        }
        Ok(Plan {
            threshold,
            stop_points: stop,
            max_holding_bars: hold,
            holding_rule_id,
            initial_cash: execution.initial_cash,
            quantity: execution.default_quantity,
            fee_per_contract,
            fee_multiplier,
            slippage: slippage.ticks * TICK_SIZE,
            fill,
        })
    }
}

impl Workflow {
    fn compile(&self) -> Result<(f64, f64, u32, String)> {
        if self.schema_version != "strategy-studio-workflow.v3"
            || self.workflow_id.is_empty()
            || self.name.is_empty()
            || self.execution_profile
                != json!({
                    "mode": "backtest", "symbol": "MNQ", "timeframe": "5m", "timezone": "UTC",
                })
            || self.workflow_config != json!({"evaluationMode": "vectorized", "stateful": false})
            || self.output_contract != json!({"type": "trade_signal_batch", "publishable": false})
        {
            return Err(invalid("unsupported workflow envelope"));
        }
        let [source, feature, decision, output] = self.nodes.as_slice() else {
            return Err(invalid(
                "expected source, feature, decision and output nodes",
            ));
        };
        let expected = [
            (source, "source.market_bars"),
            (feature, "feature.indicator_pack"),
            (decision, "decision.signal_rule_engine"),
            (output, "execution.trade_signal_batch"),
        ];
        let ids = expected.map(|(node, _)| node.node_id.as_str());
        for (index, (node, kind)) in expected.iter().enumerate() {
            if node.node_id.is_empty()
                || node.title.is_empty()
                || &node.kind != kind
                || ids[..index].contains(&ids[index])
            {
                return Err(invalid(format!("unsupported node at {}", node.node_id)));
            }
        }
        let edge = |from: &Node, to: &Node, key: &str, path: &str| Edge {
            from_node_id: from.node_id.clone(),
            to_node_id: to.node_id.clone(),
            to_input_key: key.into(),
            from_path: path.into(),
        };
        if self.edges
            != [
                edge(source, feature, "bars", "$.data.bars"),
                edge(feature, decision, "features", "$"),
                edge(decision, output, "decision", "$"),
            ]
            || self.output_node_id != output.node_id
            || output.config != json!({})
            || source.config != json!({"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 1})
        {
            return Err(invalid("unsupported source, output or edge configuration"));
        }
        if feature.config
            != json!({
                "version": "indicator_pack.v3",
                "computations": [{
                    "id": "body", "condition": {"type": "always"}, "kind": "formula",
                    "implementation": {"name": "feature_formula", "version": "2.0.0"},
                    "inputs": {
                        "close": {"ref": "bar.close", "type": "series"},
                        "open": {"ref": "bar.open", "type": "series"},
                    },
                    "outputs": {"value": "body"},
                    "parameters": {"expression": "input.close - input.open", "language": "feature_formula.v2"},
                }],
            })
        {
            return Err(invalid(format!(
                "unsupported feature at {}",
                feature.node_id
            )));
        }
        let config: SignalConfig = serde_json::from_value(decision.config.clone())?;
        let [entry] = config.entry_rules.as_slice() else {
            return Err(invalid("expected one entry rule"));
        };
        if config.version != "signal_rule_engine.dsl.v1"
            || config.direction != "long_only"
            || config.combine != "all"
            || !config.exit_rules.is_empty()
            || entry.id.is_empty()
            || entry.left != json!({"type": "feature", "ref": "body"})
            || entry.operator != "gt"
            || entry.right.kind != "constant"
        {
            return Err(invalid(format!("unsupported rule at {}", decision.node_id)));
        }
        let (stop, hold, rule_id) = self.runtime_specs.compile()?;
        Ok((entry.right.value, stop, hold, rule_id))
    }
}

impl RuntimeSpecs {
    fn compile(&self) -> Result<(f64, u32, String)> {
        if self.risk_spec != json!({"schemaVersion": "strategy-risk-overlay.v3", "rules": []})
            || self.ee_spec.schema_version != "strategy-exit-lifecycle.v3"
        {
            return Err(invalid("unsupported Risk or Exit Engine contract"));
        }
        let [fixed, holding] = self.ee_spec.rules.as_slice() else {
            return Err(invalid("expected fixed price stop and holding limit"));
        };
        if [fixed, holding]
            .iter()
            .any(|rule| !rule.enabled || rule.layer != "risk" || rule.rule_id.is_empty())
            || fixed.rule_id == holding.rule_id
            || fixed.semantic != "hard_stop.fixed_points"
            || holding.semantic != "time_stop.max_holding"
        {
            return Err(invalid("unsupported Exit Engine rule or ordering"));
        }
        let stop: FixedStop = serde_json::from_value(fixed.trigger_params.clone())?;
        let hold: HoldingStop = serde_json::from_value(holding.trigger_params.clone())?;
        if stop.mode != "fixed_points"
            || stop.value <= 0.0
            || stop.value % TICK_SIZE != 0.0
            || hold.max_holding_bars == 0
        {
            return Err(invalid(
                "expected on-grid positive stop and positive holding bars",
            ));
        }
        Ok((stop.value, hold.max_holding_bars, holding.rule_id.clone()))
    }
}
