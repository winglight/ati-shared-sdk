use serde::Deserialize;
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

use crate::{Result, formula::ScalarFormula, invalid};

use super::{ScalarValue, field_slot};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Config {
    version: String,
    partition_by: Vec<String>,
    order_by: String,
    evaluation: BTreeMap<String, String>,
    #[serde(default)]
    parameters: BTreeMap<String, ScalarValue>,
    machines: Vec<Definition>,
    exports: BTreeMap<String, String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Definition {
    id: String,
    initial_state: String,
    variables: BTreeMap<String, Variable>,
    transitions: Vec<TransitionDefinition>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Variable {
    #[serde(rename = "type")]
    kind: String,
    initial: ScalarValue,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum SourceStates {
    One(String),
    Many(Vec<String>),
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TransitionDefinition {
    id: String,
    from: SourceStates,
    to: String,
    #[serde(default)]
    priority: i64,
    when: String,
    #[serde(default)]
    set: BTreeMap<String, Value>,
}

struct Transition {
    id: String,
    from: Vec<String>,
    to: String,
    when: ScalarFormula,
    assignments: Vec<(usize, ScalarFormula)>,
}

struct Machine {
    id: String,
    state: String,
    variables: Vec<ScalarValue>,
    transitions: Vec<Transition>,
    sequence: u64,
}

pub(super) struct Machines {
    machines: Vec<Machine>,
    parameters: Vec<ScalarValue>,
    exports: Vec<(String, ScalarFormula)>,
}

impl Machines {
    pub(super) fn compile(config: &Value, features: &[String]) -> Result<Self> {
        let Config {
            version, partition_by, order_by, evaluation, parameters, machines, exports,
        } = serde_json::from_value(config.clone())?;
        let expected = [
            ("trigger", "bar_close"),
            ("transitionPolicy", "first_match"),
            ("assignments", "simultaneous"),
            ("nullConditionPolicy", "false"),
        ];
        if version != "feature_state_machine.v1" || partition_by != ["symbol"]
            || order_by != "timestamp" || evaluation.len() != expected.len()
            || expected.iter().any(|(key, value)| evaluation.get(*key).map(String::as_str) != Some(*value))
        {
            return Err(invalid("unsupported single-clock state machine evaluation"));
        }
        let mut ids = BTreeSet::new();
        let parameter_names: Vec<_> = parameters.keys().map(|name| format!("parameters.{name}")).collect();
        let mut machine_fields = Vec::new();
        for machine in &machines {
            if !ids.insert(machine.id.as_str()) || machine.id.is_empty() || machine.initial_state.is_empty() {
                return Err(invalid("invalid single-clock state machine identity"));
            }
            machine_fields.extend(machine.variables.keys().map(|name| format!("machine.{}.variables.{name}", machine.id)));
        }
        let global_names: Vec<_> = features.iter().chain(&parameter_names).chain(&machine_fields)
            .map(String::as_str).collect();
        let mut programs = Vec::new();
        for machine in machines {
            let mut transition_ids = BTreeSet::new();
            let fields: Vec<_> = machine.variables.keys().map(String::as_str).collect();
            let mut local_names = fields.clone();
            local_names.extend(global_names.iter().copied());
            let mut variables = Vec::new();
            for variable in machine.variables.values() {
                if !matches!((&variable.initial, variable.kind.as_str()),
                    (ScalarValue::Null, "number" | "boolean" | "string")
                    | (ScalarValue::Number(_), "number")
                    | (ScalarValue::Bool(_), "boolean")
                    | (ScalarValue::Text(_), "string"))
                {
                    return Err(invalid("unsupported state machine variable type or initial value"));
                }
                variables.push(variable.initial.clone());
            }
            let mut definitions = machine.transitions;
            definitions.sort_by_key(|transition| std::cmp::Reverse(transition.priority));
            let mut transitions = Vec::new();
            for transition in &definitions {
                if transition.to.is_empty() || transition.id.is_empty() || !transition_ids.insert(transition.id.as_str()) {
                    return Err(invalid("invalid single-clock state machine transition"));
                }
                let from = match &transition.from {
                    SourceStates::One(state) => vec![state.clone()],
                    SourceStates::Many(states) => states.clone(),
                };
                let when = compile_expression(&transition.when, &local_names)?;
                let assignments = transition.set.iter().map(|(name, source)| {
                    let source = match source {
                        Value::String(value) => value.clone(),
                        Value::Bool(true) => "True".into(),
                        Value::Bool(false) => "False".into(),
                        Value::Number(number) => number.to_string(),
                        _ => return Err(invalid("unsupported state machine assignment")),
                    };
                    Ok((field_slot(&fields, name)?, compile_expression(&source, &local_names)?))
                }).collect::<Result<_>>()?;
                transitions.push(Transition { id: transition.id.clone(), from, to: transition.to.clone(), when, assignments });
            }
            programs.push(Machine { id: machine.id, state: machine.initial_state, variables, transitions, sequence: 0 });
        }
        let exports = exports.into_iter().map(|(name, source)| {
            if global_names.contains(&name.as_str()) {
                return Err(invalid(format!("state machine export collides with field {name}")));
            }
            Ok((name, compile_expression(&source, &global_names)?))
        }).collect::<Result<_>>()?;
        Ok(Self { machines: programs, parameters: parameters.into_values().collect(), exports })
    }

    pub(super) fn export_names(&self) -> impl Iterator<Item = &str> {
        self.exports.iter().map(|(name, _)| name.as_str())
    }

    pub(super) fn step(
        &mut self, features: &mut Vec<ScalarValue>, symbol: &str, timestamp: &str, index: usize,
        record_transitions: bool,
    ) -> Result<Vec<Value>> {
        let mut trace = Vec::new();
        let before: Vec<_> = self.machines.iter().flat_map(|machine| machine.variables.iter().cloned()).collect();
        for machine in &mut self.machines {
            let inputs: Vec<_> = machine.variables.iter().chain(features.iter()).chain(&self.parameters)
                .chain(&before).map(ScalarValue::as_scalar).collect();
            for transition in &machine.transitions {
                if !transition.from.iter().any(|state| state == "*" || state == &machine.state)
                    || !transition.when.evaluate(&inputs)?.truth()
                {
                    continue;
                }
                let values = transition.assignments.iter().map(|(slot, formula)| {
                    Ok((*slot, ScalarValue::from(formula.evaluate(&inputs)?)))
                }).collect::<Result<Vec<_>>>()?;
                for (slot, value) in values {
                    machine.variables[slot] = value;
                }
                machine.sequence += 1;
                if record_transitions {
                    trace.push(serde_json::json!({
                        "partitionKey": symbol, "timestamp": timestamp, "barIndex": index,
                        "machineId": machine.id, "transitionId": transition.id,
                        "from": machine.state, "to": transition.to, "sequence": machine.sequence,
                    }));
                }
                machine.state.clone_from(&transition.to);
                break;
            }
        }
        let inputs: Vec<_> = features.iter().chain(&self.parameters)
            .chain(self.machines.iter().flat_map(|machine| &machine.variables))
            .map(ScalarValue::as_scalar).collect();
        let exports = self.exports.iter().map(|(_, formula)| {
            Ok(ScalarValue::from(formula.evaluate(&inputs)?))
        }).collect::<Result<Vec<_>>>()?;
        features.extend(exports);
        Ok(trace)
    }
}

fn compile_expression(source: &str, inputs: &[&str]) -> Result<ScalarFormula> {
    let formula = ScalarFormula::compile(source, inputs)?;
    if !formula.supports_bounded_transform() {
        return Err(invalid("unsupported state machine expression"));
    }
    Ok(formula)
}
