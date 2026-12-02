use std::collections::{BTreeMap, BTreeSet, VecDeque};

use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::{Result, formula::Scalar, invalid, workflow::WorkflowGraph};

use super::{
    Bar, Clock, ScalarValue, decision::{DecisionRules, Signal}, feedback::Observation,
    field_slot, lifecycle::PositionSnapshot, machine::Machines, report::Capture,
};

#[derive(Clone)]
pub(super) struct Ownership {
    pub(super) key: String,
    pub(super) episode: String,
}

pub(super) struct Position {
    pub(super) side: super::super::Side,
    pub(super) owner: Option<Ownership>,
}

pub(super) struct Definition<'a> {
    pub(super) anchor: &'a str,
    pub(super) nodes: Vec<&'a str>,
    pub(super) edges: usize,
    branches: Vec<BranchDefinition<'a>>,
}

struct BranchDefinition<'a> {
    key: &'a str,
    node: &'a str,
    config: &'a Value,
    condition: &'a Value,
    priority: i64,
    machine: Option<(&'a str, &'a Value)>,
}

fn node_has(graph: &WorkflowGraph<'_>, node: &str, kind: &str, version: &str) -> bool {
    graph.node_type(node) == kind && graph.node(node)["enabled"] == true
        && graph.node(node)["config"]["version"] == version
}

impl<'a> Definition<'a> {
    pub(super) fn discover(graph: &WorkflowGraph<'a>, gate: &'a str, symbol: &str) -> Result<Self> {
        let merge = graph.single_input(gate, "decision")?;
        let position = graph.single_input(gate, "position")?;
        let router = graph.single_input(gate, "routeContext")?;
        let anchor = graph.single_input(router, "context")?;
        if !node_has(graph, gate, "control.position_ownership_gate", "position_ownership_gate.v1")
            || !node_has(graph, merge, "decision.route_merge", "route_merge.v1")
            || !node_has(graph, router, "control.conditional_router", "conditional_router.v1")
            || graph.node_type(position) != "source.position_context"
            || graph.node(position)["enabled"] != true
            || graph.node(position)["config"]["symbol"] != symbol
            || !graph.incoming(position).is_empty()
            || graph.single_input(router, "position")? != position
            || graph.single_input(merge, "routeContext")? != router
            || graph.incoming(gate).len() != 3 || graph.incoming(router).len() != 2
        {
            return Err(invalid("invalid routed historical decision ownership wiring"));
        }
        let ordinary = graph.incoming(gate).iter().chain(graph.incoming(router)).chain(graph.incoming(merge));
        if ordinary.clone().any(|edge| edge["fromPath"] != "$" || !edge["when"].is_null()
            || !edge["toInputHandle"].is_null())
        {
            return Err(invalid("invalid routed historical decision input"));
        }
        let config = &graph.node(router)["config"];
        if config["selectionMode"] != "single_select"
            || config["positionRouting"]["ownership"] != "entry_fill_route"
            || config["positionRouting"]["whileOpen"].as_str().unwrap_or("pin_owner") != "pin_owner"
        {
            return Err(invalid("unsupported historical position routing policy"));
        }
        let default = config["defaultRouteKey"].as_str().unwrap_or("NO_ROUTE");
        let mut branch_nodes = BTreeMap::new();
        for edge in graph.incoming(merge).iter().filter(|edge| edge["toInputKey"] == "decisions") {
            let key = edge["toInputAlias"].as_str().ok_or_else(|| invalid("historical route requires a decision alias"))?;
            let node = edge["fromNodeId"].as_str().expect("validated branch edge");
            if graph.node_type(node) != "decision.signal_rule_engine" || graph.node(node)["enabled"] != true
                || branch_nodes.insert(key, node).is_some()
            {
                return Err(invalid("invalid historical routed branch"));
            }
        }
        if graph.incoming(merge).len() != branch_nodes.len() + 1 {
            return Err(invalid("unexpected historical route merge input"));
        }
        let mut nodes = vec![gate, merge, position, router];
        let mut edges = ordinary.count();
        let mut branches = Vec::new();
        let mut seen = BTreeSet::new();
        for route in config["routes"].as_array().ok_or_else(|| invalid("historical router has no route definitions"))? {
            let key = route["routeKey"].as_str().filter(|key| !key.is_empty() && *key != default)
                .ok_or_else(|| invalid("invalid historical route key"))?;
            if !seen.insert(key) { return Err(invalid("duplicate historical route key")); }
            let node = branch_nodes.remove(key).ok_or_else(|| invalid("historical route is missing its declared branch"))?;
            let [edge] = graph.incoming(node) else { return Err(invalid("historical branch requires its selected feature frame")); };
            let source = edge["fromNodeId"].as_str().expect("validated route branch edge");
            let (machine, edge) = if graph.node_type(source) == "feature.state_machine" {
                if !node_has(graph,source,"feature.state_machine","feature_state_machine.v1")
                    || edge["toInputKey"] != "features" || edge["fromPath"] != "$"
                    || !edge["when"].is_null() || !edge["toInputHandle"].is_null()
                {
                    return Err(invalid("invalid historical routed state machine edge"));
                }
                let [machine_edge] = graph.incoming(source) else { return Err(invalid("historical routed state machine requires one route context")); };
                nodes.push(source);
                edges += 1;
                (Some((source,&graph.node(source)["config"])), *machine_edge)
            } else { (None,*edge) };
            if edge["fromNodeId"] != router || edge["toInputKey"] != "features" || edge["fromPath"] != "$.data.context"
                || edge["when"]["path"] != "$.data.effectiveRouteKey" || edge["when"]["operator"] != "equals"
                || edge["when"]["value"] != key || !edge["toInputHandle"].is_null()
            {
                return Err(invalid("historical branch must consume only its selected route context"));
            }
            nodes.push(node);
            edges += 1;
            if route["enabled"] != false {
                branches.push(BranchDefinition {key,node,config:&graph.node(node)["config"],condition:&route["when"],
                    priority:route["priority"].as_i64().unwrap_or(0),machine});
            }
        }
        if branches.is_empty() || !branch_nodes.is_empty() {
            return Err(invalid("historical router has unbound or inactive route definitions"));
        }
        branches.sort_by_key(|branch| std::cmp::Reverse(branch.priority));
        Ok(Self { anchor, nodes, edges, branches })
    }

    pub(super) fn bind(self, fields: &[String], runtime: &Value, workflow: &str) -> Result<Router<'a>> {
        let slots = fields.iter().map(String::as_str).collect::<Vec<_>>();
        let branches = self.branches.into_iter().map(|branch| {
            let mut names = fields.to_vec();
            let machine = branch.machine.map(|(node,config)| -> Result<_> {
                let machine = Machines::compile(node,config,&names)?;
                names.extend(machine.context_fields().map(str::to_owned));
                let first_export = names.len();
                names.extend(machine.export_names().map(str::to_owned));
                let observation = Observation::new(node,first_export,&names);
                Ok(BranchMachine { machine,observation,processed:0,current:None,history:VecDeque::new() })
            }).transpose()?;
            let layouts = BTreeMap::from([("features".to_owned(), names)]);
            Ok(Branch { key:branch.key.to_owned(), node:branch.node.to_owned(),
                condition:Condition::compile(branch.condition,&slots)?,
                decisions:DecisionRules::compile(branch.config,&layouts,true,false,runtime)?,machine })
        }).collect::<Result<_>>()?;
        Ok(Router {branches,workflow:workflow.to_owned(),active:None})
    }
}

enum Condition {
    All(Vec<Self>),
    Any(Vec<Self>),
    Not(Box<Self>),
    Compare {actual:usize, test:Comparison, expected:Expected},
}

enum Expected { Field(usize), Literal(Value) }

enum Comparison { Exists, Equal, NotEqual, In, Greater, GreaterEqual, Less, LessEqual }

fn number(value: Scalar<'_>) -> Option<f64> {
    match value {
        Scalar::Number(value) => Some(value),
        Scalar::Bool(value) => Some(f64::from(u8::from(value))),
        Scalar::Text(value) => value.trim().parse().ok(),
        _ => None,
    }
}

fn equal(left: Scalar<'_>, right: Scalar<'_>) -> bool {
    match (left, right) {
        (Scalar::Number(number), Scalar::Bool(flag)) | (Scalar::Bool(flag), Scalar::Number(number)) => {
            number == f64::from(u8::from(flag))
        }
        _ => left == right,
    }
}

fn literal(value: &Value) -> Scalar<'_> {
    match value {
        Value::Number(value) => value.as_f64().map_or(Scalar::Null,Scalar::Number),
        Value::Bool(value) => Scalar::Bool(*value),
        Value::String(value) => Scalar::Text(value),
        _ => Scalar::Null,
    }
}

impl Condition {
    fn compile(config: &Value, fields: &[&str]) -> Result<Self> {
        for (name, combine) in [("all",Self::All as fn(Vec<Self>)->Self),("any",Self::Any)] {
            if let Some(children) = config.get(name) {
                let children = children.as_array().filter(|children| !children.is_empty())
                    .ok_or_else(|| invalid("historical route condition requires a nonempty clause list"))?;
                return Ok(combine(children.iter().map(|child| Self::compile(child,fields)).collect::<Result<_>>()?));
            }
        }
        if let Some(child) = config.get("not") {
            return Ok(Self::Not(Box::new(Self::compile(child,fields)?)));
        }
        let slot = |path: &Value| path.as_str().and_then(|path| path.strip_prefix("$.data.latest."))
            .ok_or_else(|| invalid("historical route condition requires a latest feature path"))
            .and_then(|name| field_slot(fields,name));
        let test = match config["operator"].as_str().unwrap_or("equals") {
            "exists" => Comparison::Exists,
            "equals" => Comparison::Equal,
            "not_equals" => Comparison::NotEqual,
            "in" => Comparison::In,
            "gt" => Comparison::Greater,
            "gte" => Comparison::GreaterEqual,
            "lt" => Comparison::Less,
            "lte" => Comparison::LessEqual,
            _ => return Err(invalid("unsupported historical route comparison")),
        };
        let expected = if config["valuePath"].is_null() { Expected::Literal(config["value"].clone()) }
            else { Expected::Field(slot(&config["valuePath"])?) };
        Ok(Self::Compare {actual:slot(&config["path"])?, test, expected})
    }

    fn matches(&self, row: &[ScalarValue]) -> bool {
        match self {
            Self::All(items) => items.iter().all(|item| item.matches(row)),
            Self::Any(items) => items.iter().any(|item| item.matches(row)),
            Self::Not(item) => !item.matches(row),
            Self::Compare {actual,test,expected} => {
                let value = row[*actual].as_scalar();
                if matches!(test,Comparison::In) {
                    return match expected {
                        Expected::Field(slot) => match row[*slot].as_scalar() {
                            Scalar::TextList(items) => items.iter().any(|item| equal(value,Scalar::Text(item))),
                            _ => false,
                        },
                        Expected::Literal(target) => target.as_array().is_some_and(|items|
                            items.iter().filter(|item| !item.is_array() && !item.is_object()).any(|item| equal(value,literal(item)))),
                    };
                }
                if matches!(test,Comparison::Exists) { return !matches!(value,Scalar::Null); }
                let target = match expected {
                    Expected::Field(slot) => row[*slot].as_scalar(),
                    Expected::Literal(target) => {
                        if target.is_array() || target.is_object() { return matches!(test,Comparison::NotEqual); }
                        literal(target)
                    }
                };
                match test {
                    Comparison::Equal => equal(value,target),
                    Comparison::NotEqual => !equal(value,target),
                    operation => number(value).zip(number(target)).is_some_and(|(actual,expected)| match operation {
                        Comparison::Greater => actual > expected, Comparison::GreaterEqual => actual >= expected,
                        Comparison::Less => actual < expected, Comparison::LessEqual => actual <= expected,
                        _ => unreachable!("handled route operator"),
                    }),
                }
            }
        }
    }
}

struct Branch<'a> { key:String, node:String, condition:Condition, decisions:DecisionRules, machine:Option<BranchMachine<'a>> }
struct BranchMachine<'a> {
    machine:Machines,
    observation:Option<Observation<'a>>,
    processed:usize,
    current:Option<(Bar,Vec<ScalarValue>)>,
    history:VecDeque<(Bar,Vec<ScalarValue>)>,
}
struct Active { index:usize, episode:String, side:Option<super::super::Side> }

pub(super) struct Router<'a> {
    branches:Vec<Branch<'a>>,
    workflow:String,
    active:Option<Active>,
}

impl Router<'_> {
    pub(super) fn select(&mut self, row: &[ScalarValue], clock: &Clock<'_>, bar:Bar,
        position: Option<Position>, snapshot: Option<PositionSnapshot>) -> Result<()> {
        self.active = if let Some(position) = position {
            position.owner.and_then(|owner| {
                let index = self.branches.iter().position(|branch| branch.key == owner.key)?;
                Some(Active {index,episode:owner.episode,side:Some(position.side)})
            })
        } else {
            self.branches.iter().position(|branch| branch.condition.matches(row)).map(|index| {
                let key = &self.branches[index].key;
                let digest = format!("{:x}",Sha256::digest(format!("{}|{key}|{}",self.workflow,clock.signal_timestamp)));
                Active {index,episode:format!("route-{}",&digest[..16]),side:None}
            })
        };
        if let Some(active) = &self.active && let Some(branch) = &mut self.branches[active.index].machine {
            branch.history.clear();
            branch.history.extend(branch.current.take());
            let mut row = row.to_vec();
            branch.machine.step(&mut row,bar,clock,branch.processed,snapshot,false)?;
            if let Some(observation) = &mut branch.observation { observation.observe(&row,bar.start,true); }
            branch.current = Some((bar,row));
            branch.processed += 1;
        }
        Ok(())
    }

    pub(super) fn emit_observations(&self, capture:&mut Capture<'_>, count:&mut usize, truncated:&mut bool) -> Result<()> {
        let mut observations = self.branches.iter()
            .filter_map(|branch| branch.machine.as_ref()?.observation.as_ref())
            .filter_map(|observation| observation.first_scored().map(|time| (time,observation)))
            .collect::<Vec<_>>();
        observations.sort_by_key(|(time,_)| *time);
        for (_,observation) in observations {
            if *count >= 64 {
                *truncated = true;
                break;
            }
            if observation.emit(capture)? {
                *count += 1;
                *truncated |= observation.truncated();
            }
        }
        Ok(())
    }

    pub(super) fn signals<'a>(&'a self, row: &'a [ScalarValue], clock: &'a Clock<'_>, close: f64) -> Vec<Signal<'a>> {
        let Some(active) = &self.active else { return Vec::new() };
        let branch = &self.branches[active.index];
        let mut signals = if let Some(machine) = &branch.machine {
            let (_,row) = machine.current.as_ref().expect("active route has a machine frame");
            branch.decisions.signals(row,clock,close,machine.history.len(),&machine.history)
        } else { branch.decisions.signals(row,clock,close,0,&VecDeque::new()) };
        // The ownership gate evaluates the selected latest branch decision.
        let allowed = |signal: &Signal<'_>| match active.side {
            None => matches!(signal.action,"BUY"|"SELL"),
            Some(super::super::Side::Long) => matches!(signal.action,"SELL"|"EXIT_LONG"),
            Some(super::super::Side::Short) => matches!(signal.action,"BUY"|"EXIT_SHORT"),
        };
        if signals.last().is_some_and(|signal| !allowed(signal)) { return Vec::new(); }
        for signal in &mut signals {
            signal.producer_node_id = Some(&branch.node);
            signal.route_episode_id = Some(&active.episode);
            signal.route_key = Some(&branch.key);
        }
        signals
    }
}
