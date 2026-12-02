use serde::Deserialize;
use serde_json::Value;
use std::borrow::Cow;
use std::collections::{BTreeMap, BTreeSet};

use crate::{Result, formula::{Scalar, ScalarFormula}, invalid};

use super::{Bar, Clock, ScalarValue, field_slot, lifecycle::PositionSnapshot, super::account};

const MARKET_FIELDS: [&str; 6] = ["marketLocalDate", "marketBarStartTime", "marketBarCloseTime",
    "marketTimestampEpoch", "marketBarEndEpoch", "marketLocalWeekday"];
const POSITION_FIELDS: [&str; 9] = ["executionIsFlat", "executionQuantity", "executionPendingEntry",
    "executionPendingExit", "executionLocalDate", "executionBarStartTime", "executionBarCloseTime",
    "executionTimestampEpoch", "executionBarEndEpoch"];

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Config {
    version: String,
    partition_by: Vec<String>,
    order_by: String,
    evaluation: BTreeMap<String, String>,
    #[serde(default)]
    parameters: BTreeMap<String, ScalarValue>,
    windows: Option<BTreeMap<String, WindowDefinition>>,
    machines: Vec<Definition>,
    exports: BTreeMap<String, String>,
    market_clock_context: Option<Value>,
    execution_position_context: Option<String>,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum WindowDefinition {
    Expression(String),
    Object { expression: String },
}

struct WindowProgram {
    names: Vec<String>,
    evaluation_order: Vec<(usize, ScalarFormula)>,
}

impl WindowProgram {
    fn compile(
        node_id: &str, definitions: BTreeMap<String, WindowDefinition>, columns: &[&str],
        parameter_names: &[String],
    ) -> Result<Self> {
        let names: Vec<_> = definitions.keys().cloned().collect();
        let mut inputs = columns.to_vec();
        inputs.extend(names.iter().chain(parameter_names).map(String::as_str));
        let first_window = columns.len();
        let end_windows = first_window + names.len();
        let mut pending = BTreeMap::new();
        for (slot, (name, definition)) in definitions.into_iter().enumerate() {
            if columns.contains(&name.as_str()) || MARKET_FIELDS.contains(&name.as_str())
                || name == "parameters" || name.starts_with("parameters.")
            {
                return Err(window_error(node_id, &name, "FIELD_COLLISION"));
            }
            let expression = match definition {
                WindowDefinition::Expression(expression) | WindowDefinition::Object { expression } => expression,
            };
            let formula = compile_expression(&expression, &inputs)
                .map_err(|_| window_error(node_id, &name, "UNSUPPORTED_EXPRESSION"))?;
            let dependencies = formula.input_dependencies().into_iter()
                .filter(|input| (first_window..end_windows).contains(input))
                .map(|input| input - first_window).collect::<BTreeSet<_>>();
            pending.insert(slot, (formula, dependencies));
        }
        let mut evaluation_order = Vec::with_capacity(names.len());
        while let Some((&first, _)) = pending.first_key_value() {
            let ready: Vec<_> = pending.iter()
                .filter(|(_, (_, deps))| deps.iter().all(|dep| !pending.contains_key(dep)))
                .map(|(&slot, _)| slot).collect();
            if ready.is_empty() {
                return Err(window_error(node_id, &names[first], "DEPENDENCY_CYCLE"));
            }
            for slot in ready {
                let (formula, _) = pending.remove(&slot).expect("ready window slot");
                evaluation_order.push((slot, formula));
            }
        }
        Ok(Self { names, evaluation_order })
    }

    fn evaluate(&self, row: &mut Vec<ScalarValue>, parameters: &[ScalarValue]) -> Result<()> {
        if self.names.is_empty() {
            return Ok(());
        }
        let first_window = row.len();
        row.resize(first_window + self.names.len(), ScalarValue::Null);
        for (slot, formula) in &self.evaluation_order {
            let value = formula.evaluate_with_history(|input, age| {
                if age != 0 {
                    Scalar::Null
                } else if input < row.len() {
                    row[input].as_scalar()
                } else {
                    parameters[input - row.len()].as_scalar()
                }
            })?;
            row[first_window + slot] = ScalarValue::from(value);
        }
        Ok(())
    }
}

fn window_error(node_id: &str, name: &str, reason: &str) -> Box<dyn std::error::Error> {
    invalid(format!("STATE_MACHINE_WINDOW_INVALID: {}", serde_json::json!({
        "nodeId": node_id, "fieldPath": format!("/config/windows/{}", pointer_segment(name)), "reason": reason,
    })))
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Definition {
    id: String,
    initial_state: String,
    #[serde(default)]
    variables: BTreeMap<String, Value>,
    #[serde(default)]
    stores: BTreeMap<String, Value>,
    transitions: Vec<TransitionDefinition>,
}

fn pointer_segment(name: &str) -> String {
    name.replace('~', "~0").replace('/', "~1")
}

fn variable_initial(node_id: &str, machine_index: usize, name: &str, declaration: &Value) -> Result<ScalarValue> {
    let error = |suffix: &str, reason: &str| invalid(format!("STATE_MACHINE_VARIABLE_INVALID: {}", serde_json::json!({
        "nodeId": node_id,
        "fieldPath": format!("/config/machines/{machine_index}/variables/{}{suffix}", pointer_segment(name)),
        "reason": reason,
    })));
    let (initial, kind, suffix) = if let Some(fields) = declaration.as_object() {
        if let Some(field) = fields.keys().find(|field| !matches!(field.as_str(), "type" | "initial")) {
            return Err(error(&format!("/{}", pointer_segment(field)), "UNKNOWN_FIELD"));
        }
        let kind = fields.get("type").ok_or_else(|| error("/type", "REQUIRED"))?;
        let kind = kind.as_str().filter(|kind| matches!(*kind, "number" | "boolean" | "string"))
            .ok_or_else(|| error("/type", "INVALID_TYPE"))?;
        (fields.get("initial").unwrap_or(&Value::Null), Some(kind), "/initial")
    } else {
        (declaration, None, "")
    };
    match (initial, kind) {
        (Value::Null, _) => Ok(ScalarValue::Null),
        (Value::Number(value), None | Some("number")) => value.as_f64().map(ScalarValue::Number)
            .ok_or_else(|| error(suffix, "INVALID_INITIAL")),
        (Value::Bool(value), None | Some("boolean")) => Ok(ScalarValue::Bool(*value)),
        (Value::String(value), None | Some("string")) => Ok(ScalarValue::Text(value.clone())),
        _ => Err(error(suffix, "INVALID_INITIAL")),
    }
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
    #[cfg(feature = "studio-script")]
    variable_names: Vec<(String, bool)>,
    transitions: Vec<Transition>,
    sequence: u64,
    age: u64,
}

impl Machine {
    fn context(&self) -> impl Iterator<Item = ScalarValue> + '_ {
        [ScalarValue::Text(self.state.clone()),ScalarValue::Number(self.age as f64),ScalarValue::Number(self.sequence as f64)]
            .into_iter().chain(self.variables.iter().cloned())
    }
}

pub(super) struct Machines {
    machines: Vec<Machine>,
    parameters: Vec<ScalarValue>,
    windows: WindowProgram,
    exports: Vec<(String, ScalarFormula)>,
    partition_by_timeframe: bool,
    market_clock: bool,
    pub(super) position_context: bool,
    input_slots: BTreeSet<usize>,
}

impl Machines {
    pub(super) fn compile(node_id: &str, config: &Value, features: &[String]) -> Result<Self> {
        let Config {
            version, partition_by, order_by, evaluation, parameters, machines, exports, market_clock_context,
            execution_position_context, windows,
        } = serde_json::from_value(config.clone())?;
        let expected = [
            ("trigger", "bar_close"),
            ("transitionPolicy", "first_match"),
            ("assignments", "simultaneous"),
            ("nullConditionPolicy", "false"),
        ];
        let partition_by_timeframe = partition_by == ["symbol", "timeframe"];
        if version != "feature_state_machine.v1" || !(partition_by == ["symbol"] || partition_by_timeframe)
            || order_by != "timestamp" || evaluation.len() != expected.len()
            || expected.iter().any(|(key, value)| evaluation.get(*key).map(String::as_str) != Some(*value))
        {
            return Err(invalid("unsupported single-clock state machine evaluation"));
        }
        let market_clock = match market_clock_context {
            None => false,
            Some(config) if config == serde_json::json!({"version":"bar_clock.v1", "timezone":"America/New_York"}) => true,
            _ => return Err(invalid("unsupported historical market clock context")),
        };
        let position_context = match execution_position_context.as_deref() {
            None => false,
            Some("native_flat_pending.v1") => true,
            _ => return Err(invalid("unsupported historical execution position context")),
        };
        if features.iter().any(|field| market_clock && MARKET_FIELDS.contains(&field.as_str())
            || position_context && POSITION_FIELDS.contains(&field.as_str()))
        {
            return Err(invalid("historical machine context field collision"));
        }
        let mut ids = BTreeSet::new();
        let parameter_names: Vec<_> = parameters.keys().map(|name| format!("parameters.{name}")).collect();
        let upstream_names: Vec<_> = features.iter().map(String::as_str)
            .chain(MARKET_FIELDS.into_iter().filter(|_| market_clock))
            .chain(POSITION_FIELDS.into_iter().filter(|_| position_context)).collect();
        let windows = WindowProgram::compile(node_id, windows.unwrap_or_default(), &upstream_names, &parameter_names)?;
        let mut machine_fields = Vec::new();
        for machine in &machines {
            if !ids.insert(machine.id.as_str()) || machine.id.is_empty() || machine.initial_state.is_empty() || !machine.stores.is_empty() {
                return Err(invalid("invalid single-clock state machine identity"));
            }
            machine_fields.extend(["state","stateAgeBars","sequence"].map(|field| format!("machine.{}.{field}",machine.id)));
            machine_fields.extend(machine.variables.keys().map(|name| format!("machine.{}.variables.{name}", machine.id)));
        }
        let global_names: Vec<_> = upstream_names.into_iter()
            .chain(windows.names.iter().chain(&parameter_names).chain(&machine_fields).map(String::as_str)).collect();
        let mut programs = Vec::new();
        let mut input_slots: BTreeSet<_> = windows.evaluation_order.iter()
            .flat_map(|(_, formula)| formula.input_dependencies())
            .filter(|&slot| slot < features.len()).collect();
        for (machine_index, machine) in machines.into_iter().enumerate() {
            let mut transition_ids = BTreeSet::new();
            let fields: Vec<_> = machine.variables.keys().map(String::as_str).collect();
            let mut local_names = fields.clone();
            local_names.extend(global_names.iter().copied());
            let variables = machine.variables.iter()
                .map(|(name, declaration)| variable_initial(node_id, machine_index, name, declaration))
                .collect::<Result<_>>()?;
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
                let assignments: Vec<_> = transition.set.iter().map(|(name, source)| {
                    let source = match source {
                        Value::String(value) => value.clone(),
                        Value::Null => "None".into(),
                        Value::Bool(true) => "True".into(),
                        Value::Bool(false) => "False".into(),
                        Value::Number(number) => number.to_string(),
                        _ => return Err(invalid("unsupported state machine assignment")),
                    };
                    Ok((field_slot(&fields, name)?, compile_expression(&source, &local_names)?))
                }).collect::<Result<_>>()?;
                for formula in std::iter::once(&when).chain(assignments.iter().map(|(_, formula)| formula)) {
                    input_slots.extend(formula.input_dependencies().into_iter()
                        .filter_map(|slot| slot.checked_sub(fields.len()).filter(|&slot| slot < features.len())));
                }
                transitions.push(Transition { id: transition.id.clone(), from, to: transition.to.clone(), when, assignments });
            }
            #[cfg(feature = "studio-script")]
            let variable_names = machine.variables.iter().map(|(name, declaration)| {
                let initial = if declaration.is_object() { &declaration["initial"] } else { declaration };
                (name.clone(), initial.is_i64() || initial.is_u64())
            }).collect();
            programs.push(Machine { id: machine.id, state: machine.initial_state, variables, transitions, sequence: 0, age:0,
                #[cfg(feature = "studio-script")]
                variable_names,
            });
        }
        let exports: Vec<_> = exports.into_iter().map(|(name, source)| {
            if global_names.contains(&name.as_str()) {
                return Err(invalid(format!("state machine export collides with field {name}")));
            }
            Ok((name, compile_expression(&source, &global_names)?))
        }).collect::<Result<_>>()?;
        input_slots.extend(exports.iter().flat_map(|(_, formula)| formula.input_dependencies())
            .filter(|&slot| slot < features.len()));
        Ok(Self { machines: programs, parameters: parameters.into_values().collect(), windows, exports,
            partition_by_timeframe, market_clock, position_context, input_slots })
    }

    // A native program already owns one fixed symbol and decision timeframe.
    // The second partition key changes evidence identity, not the input clock.
    fn partition_key<'a>(partition_by_timeframe: bool, symbol: &'a str, timeframe: &str) -> Cow<'a, str> {
        if partition_by_timeframe { Cow::Owned(format!("{symbol}|{timeframe}")) }
        else { Cow::Borrowed(symbol) }
    }

    pub(super) fn input_slots(&self) -> &BTreeSet<usize> { &self.input_slots }

    pub(super) fn context_fields(&self) -> impl Iterator<Item = &str> {
        MARKET_FIELDS.into_iter().filter(|_| self.market_clock)
            .chain(POSITION_FIELDS.into_iter().filter(|_| self.position_context))
            .chain(self.windows.names.iter().map(String::as_str))
    }

    pub(super) fn export_names(&self) -> impl Iterator<Item = &str> {
        self.exports.iter().map(|(name, _)| name.as_str())
    }

    #[cfg(feature = "studio-script")]
    pub(super) fn script_checkpoint(&self, latest: &Value, config_hash: &str, transitions_at_last_bar: &[Value]) -> Value {
        use serde_json::json;

        let machines = self.machines.iter().map(|machine| {
            let transition = transitions_at_last_bar.iter().find(|trace| trace["machineId"] == machine.id);
            let variables = machine.variable_names.iter().zip(&machine.variables).map(|((name, integer), value)| {
                let value = match value {
                    ScalarValue::Number(number) if *integer && number.fract() == 0.0
                        && (-9_223_372_036_854_775_808.0..9_223_372_036_854_775_808.0).contains(number) =>
                        json!(*number as i64),
                    _ => json!(value),
                };
                (name.clone(), value)
            }).collect::<serde_json::Map<_, _>>();
            (machine.id.clone(), json!({
                "state": machine.state, "stateAgeBars": machine.age, "sequence": machine.sequence,
                "variables": variables, "stores": {}, "transitioned": transition.is_some(),
                "enteredState": transition.map(|row| &row["to"]), "exitedState": transition.map(|row| &row["from"]),
                "lastTransitionId": transition.map(|row| &row["transitionId"]),
            }))
        }).collect::<serde_json::Map<_, _>>();
        let mut checkpoint = json!({
            "schemaVersion": "state_checkpoint.v2", "configHash": config_hash,
            "lastInputTimestamp": latest["timestamp"], "lastInputBarIndex": latest["barIndex"],
            "machines": machines, "windowDslVersion": "window_dsl.v4", "windowRequiresFixedOrigin": false,
            "historyValueEncoding": "window_values.v1", "historyRows": [],
        });
        if self.market_clock {
            checkpoint["marketClockScope"] = json!({"symbol":latest["symbol"],"timeframe":latest["timeframe"],
                "version":"bar_clock.v1","timezone":"America/New_York"});
        }
        let symbol = latest["symbol"].as_str().expect("state partition symbol");
        let timeframe = if self.partition_by_timeframe {
            latest["timeframe"].as_str().expect("state partition timeframe")
        } else { "" };
        json!({Self::partition_key(self.partition_by_timeframe, symbol, timeframe): checkpoint})
    }

    pub(super) fn step(
        &mut self, features: &mut Vec<ScalarValue>, bar: Bar, clock: &Clock<'_>, index: usize,
        position: Option<PositionSnapshot>, record_transitions: bool,
    ) -> Result<Vec<Value>> {
        let mut trace = Vec::new();
        if self.market_clock {
            let day = account::market_day(bar);
            features.extend([
                ScalarValue::Text(account::date(day)), ScalarValue::Text(clock.local_time.clone()),
                ScalarValue::Text(super::clock_of_day(i64::from(bar.ny_close_second))),
                ScalarValue::Number(bar.start as f64), ScalarValue::Number(bar.end as f64),
                ScalarValue::Number(((day + 3).rem_euclid(7) + 1) as f64),
            ]);
        }
        if self.position_context {
            let position = position.ok_or_else(|| invalid("execution_position_provider_unavailable"))?;
            features.extend([
                ScalarValue::Bool(position.quantity == 0.0), ScalarValue::Number(position.quantity),
                ScalarValue::Bool(position.pending_entry), ScalarValue::Bool(position.pending_exit),
                ScalarValue::Text(account::date(account::market_day(bar))), ScalarValue::Text(clock.local_time.clone()),
                ScalarValue::Text(super::clock_of_day(i64::from(bar.ny_close_second))),
                ScalarValue::Number(bar.start as f64), ScalarValue::Number(bar.end as f64),
            ]);
        }
        self.windows.evaluate(features, &self.parameters)?;
        let before: Vec<_> = self.machines.iter().flat_map(Machine::context).collect();
        for machine in &mut self.machines {
            let inputs: Vec<_> = machine.variables.iter().chain(features.iter()).chain(&self.parameters)
                .chain(&before).map(ScalarValue::as_scalar).collect();
            let mut transitioned = false;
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
                machine.age = 0;
                transitioned = true;
                if record_transitions {
                    trace.push(serde_json::json!({
                        "partitionKey": Self::partition_key(self.partition_by_timeframe, clock.symbol, clock.timeframe),
                        "timestamp": clock.timestamp, "barIndex": index,
                        "machineId": machine.id, "transitionId": transition.id,
                        "from": machine.state, "to": transition.to, "sequence": machine.sequence,
                    }));
                }
                machine.state.clone_from(&transition.to);
                break;
            }
            if !transitioned { machine.age += 1; }
        }
        let after: Vec<_> = self.machines.iter().flat_map(Machine::context).collect();
        let inputs: Vec<_> = features.iter().chain(&self.parameters)
            .chain(&after)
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

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn state_machine_windows_evaluate_holiday_predicates_before_transitions() {
        let mut config = json!({
            "version":"feature_state_machine.v1", "partitionBy":["symbol","timeframe"], "orderBy":"timestamp",
            "evaluation":{"trigger":"bar_close", "transitionPolicy":"first_match",
                "assignments":"simultaneous", "nullConditionPolicy":"false"},
            "marketClockContext":{"version":"bar_clock.v1","timezone":"America/New_York"},
            "windows":{
                "canTrade":{"expression":"not closed2025 and close > parameters.minimum"},
                "closed2025":{"expression":"marketLocalDate == '2025-01-09' or marketLocalDate == '2025-11-27'"}
            },
            "parameters":{"minimum":100},
            "machines":[{"id":"opening", "initialState":"idle", "transitions":[
                {"id":"open", "from":"idle", "to":"armed", "when":"canTrade"}
            ]}],
            "exports":{"armed":"machine.opening.state == 'armed'"}
        });
        let mut machine = Machines::compile("ib", &config, &["close".to_owned()]).unwrap();
        assert_eq!(machine.input_slots(), &BTreeSet::from([0]));
        for (index, (stamp, closure, armed)) in [
            ("2025-01-09T14:35:00Z", true, false),
            ("2025-01-10T14:35:00Z", false, true),
        ].into_iter().enumerate() {
            let end = chrono::DateTime::parse_from_rfc3339(stamp).unwrap().timestamp();
            let bar = Bar { start: end - 300, end, open: 101., high: 101., low: 101.,
                close: 101., ny_close_second: 9 * 3600 + 35 * 60, volume: 1., source_flags: 0 };
            let clock = Clock::new(bar, "MNQ", "5m").unwrap();
            let mut row = vec![ScalarValue::Number(101.0)];
            let trace = machine.step(&mut row, bar, &clock, index, None, true).unwrap();
            assert_eq!(serde_json::to_value(&row[7..]).unwrap(), json!([!closure, closure, armed]));
            assert_eq!(trace.len(), usize::from(armed));
            if armed {
                assert_eq!(trace[0]["partitionKey"], "MNQ|5m");
                #[cfg(feature = "studio-script")]
                {
                    let latest = json!({"symbol":"MNQ","timeframe":"5m","timestamp":stamp,"barIndex":index});
                    let checkpoint = machine.script_checkpoint(&latest, "fixture", &trace);
                    assert!(checkpoint.get("MNQ").is_none());
                    assert_eq!(checkpoint["MNQ|5m"]["machines"]["opening"]["state"], "armed");
                }
            }
        }
        config["partitionBy"] = json!(["timeframe"]);
        assert!(Machines::compile("ib", &config, &["close".to_owned()]).is_err());
        config["partitionBy"] = json!(["symbol", "timeframe"]);
        config["windows"]["closed2025"] = json!("not canTrade");
        let error = Machines::compile("ib", &config, &["close".to_owned()]).err().unwrap().to_string();
        assert!(error.contains("DEPENDENCY_CYCLE"), "{error}");
        config["windows"]["closed2025"] = json!("shift(close, 1) > 100");
        let error = Machines::compile("ib", &config, &["close".to_owned()]).err().unwrap().to_string();
        assert!(error.contains("UNSUPPORTED_EXPRESSION"), "{error}");
    }

    #[test]
    fn state_machine_reads_legacy_scalar_variable_declarations() {
        let mut config = json!({
            "version":"feature_state_machine.v1", "partitionBy":["symbol"], "orderBy":"timestamp",
            "evaluation":{"trigger":"bar_close", "transitionPolicy":"first_match",
                "assignments":"simultaneous", "nullConditionPolicy":"false"},
            "machines":[{"id":"reclaim", "initialState":"idle",
                "transitions":[{"id":"reset_for_new_day", "from":"idle", "to":"idle", "when":"True",
                    "set":{"exitBar":null, "frozenStop":null, "frozenTarget":null, "signalBar":null}}],
                "variables":{"exitBar":null, "frozenStop":null, "frozenTarget":null, "signalBar":null,
                    "armed":false, "entries":2, "optional":{"type":"number"},
                    "typed":{"type":"string", "initial":"ready"}}},
                {"id":"no_variables", "initialState":"idle", "transitions":[]}],
            "exports":{}
        });
        let compiled = Machines::compile("daily_lifecycle", &config, &[]).unwrap();
        let variables = &compiled.machines[0].variables;
        assert_eq!(serde_json::to_value(variables).unwrap(), json!([false, 2.0, null, null, null, null, null, "ready"]));
        let resets = &compiled.machines[0].transitions[0].assignments;
        assert_eq!(resets.len(), 4);
        assert!(resets.iter().all(|(_, assignment)| {
            matches!(assignment.evaluate_with_history(|_, _| unreachable!()), Ok(crate::formula::Scalar::Null))
        }));
        assert!(compiled.machines[1].variables.is_empty());
        #[cfg(feature = "studio-script")]
        assert_eq!(compiled.machines[0].variable_names[1], ("entries".to_owned(), true));

        for (declaration, suffix, reason) in [
            (json!({"initial":null}), "/type", "REQUIRED"),
            (json!({"type":null}), "/type", "INVALID_TYPE"),
            (json!({"type":"number", "initial":"bad"}), "/initial", "INVALID_INITIAL"),
            (json!({"type":"number", "unexpected":true}), "/unexpected", "UNKNOWN_FIELD"),
            (json!([]), "", "INVALID_INITIAL"),
        ] {
            config["machines"][0]["variables"]["typed~/value"] = declaration;
            let failure = Machines::compile("daily_lifecycle", &config, &[]).err().unwrap().to_string();
            let diagnostic: Value = serde_json::from_str(failure.strip_prefix("STATE_MACHINE_VARIABLE_INVALID: ").unwrap()).unwrap();
            assert_eq!(diagnostic, json!({"nodeId":"daily_lifecycle", "reason":reason,
                "fieldPath":format!("/config/machines/0/variables/typed~0~1value{suffix}")}));
        }
    }
}
