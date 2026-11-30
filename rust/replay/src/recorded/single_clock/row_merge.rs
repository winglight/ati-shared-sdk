use std::collections::{BTreeMap, BTreeSet};

use serde::Deserialize;
use serde_json::Value;

use crate::{Result, invalid, workflow::WorkflowGraph};

use super::{Bar, Clock, Features, RAW_FIELDS, ScalarValue, asof, field_slot};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Config {
    version: String,
    primary_input_alias: String,
    join_keys: Option<Vec<String>>,
    collision_policy: Option<String>,
    missing_row_policy: Option<String>,
    inputs: Vec<Input>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Input {
    input_alias: String,
    select: Vec<Field>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Field {
    field: String,
    #[serde(rename = "as")]
    alias: Option<String>,
}

struct Branch<'a> {
    symbol: &'a str,
    timeframe: &'a str,
    pack: (&'a str, &'a Value),
    transforms: Vec<(&'a str, &'a Value)>,
}

pub(super) struct Plan<'a> {
    config: Config,
    branches: BTreeMap<String, Branch<'a>>,
}

pub(super) struct Merge {
    branches: Vec<(Features, Vec<Features>)>,
    slots: Vec<(usize, usize)>,
}

impl<'a> Plan<'a> {
    pub(super) fn compile(graph: &WorkflowGraph<'a>, node: &'a str) -> Result<(&'a str, Self, BTreeSet<&'a str>)> {
        let config: Config = serde_json::from_value(graph.node(node)["config"].clone())?;
        if config.version != "row_merge.v1" || config.join_keys.as_ref().is_some_and(|keys|keys != &["symbol", "timestamp"])
            || config.collision_policy.as_deref().is_some_and(|policy|policy != "error")
            || config.missing_row_policy.as_deref().is_some_and(|policy|policy != "error")
            || config.inputs.len() < 2 || config.inputs.len() != graph.incoming(node).len() {
            return Err(invalid("unsupported exact feature row merge"));
        }
        let mut primary = None;
        let mut branches = BTreeMap::new();
        let mut auxiliary_nodes = BTreeSet::new();
        for input in &config.inputs {
            let alias = input.input_alias.trim();
            let mut edges = graph.incoming(node).iter().filter(|edge|edge["toInputAlias"] == alias);
            let edge = edges.next().filter(|edge|edges.next().is_none() && edge["toInputKey"] == "features"
                && edge["fromPath"] == "$" && edge["when"].is_null() && edge["toInputHandle"].is_null())
                .ok_or_else(||invalid("invalid row merge alias binding"))?;
            let mut from = edge["fromNodeId"].as_str().expect("validated workflow source");
            if alias == config.primary_input_alias.trim() {
                if primary.replace(from).is_some() { return Err(invalid("duplicate row merge primary input")); }
                continue;
            }
            let mut transforms = Vec::new();
            while graph.node_type(from) == "feature.computation_transform" {
                let step = graph.node(from);
                if step["enabled"] != true { return Err(invalid("disabled row merge transform")); }
                auxiliary_nodes.insert(from);
                transforms.push((from, &step["config"]));
                let edge = graph.sole_edge(from,"features","$")?;
                if !edge["toInputAlias"].is_null() { return Err(invalid("unexpected row merge transform alias")); }
                from = edge["fromNodeId"].as_str().expect("validated workflow source");
            }
            let pack = graph.node(from);
            if graph.node_type(from) != "feature.indicator_pack" || pack["enabled"] != true {
                return Err(invalid("row merge requires a native feature branch"));
            }
            auxiliary_nodes.insert(from);
            let edge = graph.sole_edge(from,"bars","$.data.bars")?;
            let source = edge["fromNodeId"].as_str().expect("validated workflow source");
            if graph.node_type(source) != "source.market_bars" || graph.node(source)["enabled"] != true
                || !graph.incoming(source).is_empty() || !edge["toInputAlias"].is_null() {
                return Err(invalid("row merge requires an independent native source reference"));
            }
            auxiliary_nodes.insert(source);
            let (symbol,timeframe) = asof::source_identity(&graph.node(source)["config"])?;
            if branches.insert(alias.to_owned(),Branch {symbol,timeframe,pack:(from, &pack["config"]),transforms}).is_some() {
                return Err(invalid("duplicate row merge alias"));
            }
        }
        Ok((primary.ok_or_else(||invalid("missing primary row merge role"))?,Self {config,branches},auxiliary_nodes))
    }

    pub(super) fn project(mut self, base: &[String], clock: (&str, &str), width: i64) -> Result<(Vec<String>, Merge)> {
        let mut names: Vec<_> = RAW_FIELDS.iter().map(|name|(*name).to_owned()).collect();
        let mut slots: Vec<_> = (0..names.len()).map(|slot|(0,slot)).collect();
        let mut branches = Vec::new();
        let mut projected = BTreeSet::from(["symbol".to_owned(),"timestamp".to_owned()]);
        for input in self.config.inputs {
            let mut selected = BTreeSet::new();
            let index;
            let mut branch_names = Vec::new();
            if input.input_alias.trim() == self.config.primary_input_alias.trim() {
                index = 0;
            } else {
                let branch = self.branches.remove(input.input_alias.trim()).ok_or_else(||invalid("missing row merge branch"))?;
                if (branch.symbol,branch.timeframe) != clock { return Err(invalid("feature row merge requires the same source clock")); }
                let pack = Features::compile(branch.pack.1,width)?.for_node(branch.pack.0);
                branch_names = pack.names.clone();
                let mut steps = Vec::new();
                for (id, config) in branch.transforms.into_iter().rev() {
                    let step = Features::compile_computations(config,width,branch_names,true)?.for_node(id);
                    branch_names = step.names.clone();
                    steps.push(step);
                }
                branches.push((pack,steps));
                index = branches.len();
            }
            if input.select.is_empty() { return Err(invalid("empty row merge projection")); }
            let upstream = if index == 0 {base} else {&branch_names};
            let upstream: Vec<_> = upstream.iter().map(String::as_str).collect();
            for field in &input.select {
                let source = field.field.trim();
                let name = field.alias.as_deref().unwrap_or(source).trim();
                if source.is_empty() || name.is_empty() || !selected.insert(source) || !projected.insert(name.to_owned()) {
                    return Err(invalid("duplicate or empty row merge field"));
                }
                let slot = field_slot(&upstream,source)?;
                if RAW_FIELDS.contains(&name) {
                    if index != 0 || name != source { return Err(invalid("row merge cannot replace a raw execution column")); }
                    continue;
                }
                names.push(name.to_owned());
                slots.push((index,slot));
            }
        }
        if ["open", "high", "low", "close", "volume"].iter().any(|field| !projected.contains(*field)) {
            return Err(invalid("native exact row merge requires the projected primary market columns"));
        }
        Ok((names,Merge {branches,slots}))
    }
}

impl Merge {
    pub(super) fn directional_kernels<'a>(&'a mut self, kernels: &mut Vec<&'a mut super::technical::DirectionalMovement>) {
        for (pack, transforms) in &mut self.branches {
            kernels.extend(pack.directional_kernels());
            for transform in transforms {
                kernels.extend(transform.directional_kernels());
            }
        }
    }

    pub(super) fn emit_computations(&self, capture: &mut super::report::Capture<'_>) -> Result<()> {
        for (pack, transforms) in &self.branches {
            pack.emit_computations(capture)?;
            for transform in transforms {
                transform.emit_computations(capture)?;
            }
        }
        Ok(())
    }

    pub(super) fn bind_cash(&mut self, calendar: Option<&super::cash_features::Calendar>) -> Result<()> {
        for (pack,transforms) in &mut self.branches {
            pack.bind_cash(calendar)?;
            for transform in transforms {
                transform.bind_cash(calendar)?;
            }
        }
        Ok(())
    }

    pub(super) fn step(&mut self, primary: Vec<ScalarValue>, bar: Bar, clock: &Clock<'_>, index: usize) -> Result<Vec<ScalarValue>> {
        let mut rows = Vec::with_capacity(self.branches.len() + 1);
        rows.push(primary);
        for (pack,transforms) in &mut self.branches {
            let mut row = pack.step(bar,clock,index)?;
            for transform in transforms { row = transform.compute(bar,row)?; }
            rows.push(row);
        }
        Ok(self.slots.iter().map(|&(frame,slot)|rows[frame][slot].clone()).collect())
    }
}
