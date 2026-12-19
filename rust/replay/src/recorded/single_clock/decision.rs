use std::{borrow::Cow, collections::{BTreeMap, BTreeSet, VecDeque}};

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::{Result, formula::Scalar, invalid};

use super::{Bar, Clock, RAW_FIELDS, ScalarValue, field_slot};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Config {
    version: String,
    anchor_input: String,
    direction: String,
    #[serde(default)]
    alignment: Alignment,
    unknown_policy: Option<String>,
    entry_execution_gate: Option<String>,
    require_causal_availability: Option<bool>,
    feature_set_combine: Option<BTreeMap<String, Combine>>,
    feature_sets: Vec<RuleGroup>,
    #[serde(default)]
    parameters: BTreeMap<String, Value>,
    #[serde(default)]
    signal_template: Template,
    #[serde(default)]
    exit_signal_template: Template,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct LegacyConfig {
    version: String,
    direction: Option<String>,
    combine: Option<Combine>,
    unknown_policy: Option<String>,
    entry_rules: Vec<RuleDefinition>,
    #[serde(default)]
    exit_rules: Vec<RuleDefinition>,
    minimum_matches: Option<usize>,
    #[serde(default)]
    must: BTreeSet<String>,
    #[serde(default)]
    parameters: BTreeMap<String, Value>,
    #[serde(default)]
    signal_template: Template,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Alignment {
    mode: String,
    on_missing: String,
}

impl Default for Alignment {
    fn default() -> Self {
        Self { mode: "exact".into(), on_missing: "unknown".into() }
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct RuleGroup {
    input_alias: Option<String>,
    input_aliases: Option<Vec<String>>,
    entry_combine: Option<Combine>,
    exit_combine: Option<Combine>,
    entry_rules: Option<Vec<RuleDefinition>>,
    exit_rules: Option<Vec<RuleDefinition>>,
    entry_minimum_matches: Option<usize>,
    exit_minimum_matches: Option<usize>,
    #[serde(default)]
    entry_must: BTreeSet<String>,
    #[serde(default)]
    exit_must: BTreeSet<String>,
}

impl RuleGroup {
    fn aliases(&self) -> Vec<&str> {
        let names: Vec<_> = self.input_aliases.iter().flatten().map(|name| name.trim())
            .filter(|name| !name.is_empty()).collect();
        if !names.is_empty() { return names; }
        self.input_alias.as_deref().map(str::trim).filter(|name| !name.is_empty()).into_iter().collect()
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
#[derive(Clone, Copy)]
enum Combine { All, Any, NOfAll }

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RuleDefinition {
    id: String,
    // Provenance of a flattened rule. Operands still bind against the group layout.
    #[serde(rename = "inputAlias")]
    _input_alias: Option<String>,
    side: Option<String>,
    operator: Operator,
    left: Operand,
    right: Option<Operand>,
    lookback: Option<usize>,
    enabled: Option<bool>,
    required: Option<bool>,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
#[derive(Clone, Copy)]
enum Operator { IsTrue, IsFalse, Gt, Gte, Lt, Lte, Eq, Neq, CrossesAbove, CrossesBelow, Rising, Falling }

impl Operator {
    fn uses_right(self) -> bool {
        !matches!(self, Self::IsTrue | Self::IsFalse | Self::Rising | Self::Falling)
    }

    fn uses_previous(self) -> bool {
        matches!(self, Self::Rising | Self::Falling | Self::CrossesAbove | Self::CrossesBelow)
    }
}

fn ordered(value: Scalar<'_>) -> f64 {
    match value {
        Scalar::Number(value) => value,
        Scalar::Text(value) => value.trim().parse().unwrap_or(0.0),
        _ => 0.0,
    }
}

fn equal(left: Scalar<'_>, right: Scalar<'_>) -> bool {
    match (left, right) {
        (Scalar::Bool(left), Scalar::Number(right)) | (Scalar::Number(right), Scalar::Bool(left)) => {
            f64::from(u8::from(left)) == right
        }
        _ => left == right,
    }
}

#[derive(Default, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Template {
    entry_price: Option<Operand>,
    entry_price_by_side: Option<BTreeMap<String, Operand>>,
    metadata: Option<BTreeMap<String, Operand>>,
    reference_levels: Option<BTreeMap<String, Operand>>,
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum Operand {
    Feature { #[serde(rename = "ref")] field: String },
    Bar { field: String },
    Constant { value: Value },
    Parameter { #[serde(rename = "ref")] path: String },
}

struct Parameters<'a> {
    node: &'a BTreeMap<String, Value>,
    runtime: &'a Value,
}

impl Parameters<'_> {
    fn get(&self, path: &str) -> Result<ScalarValue> {
        let path = path.trim();
        let mut tokens = path.split('.');
        let first = tokens.next().filter(|key| !key.is_empty())
            .ok_or_else(|| invalid("empty signal parameter reference"))?;
        let value = self.node.get(first).or_else(|| self.runtime.get(first))
            .and_then(|root| tokens.try_fold(root, |value, token| value.as_object()?.get(token)))
            .ok_or_else(|| invalid(format!("unknown signal parameter {path}")))?;
        literal(value.clone())
    }
}

fn literal(value: Value) -> Result<ScalarValue> {
    if let Some(integer) = value.as_i64() {
        return Ok(ScalarValue::Integer(integer));
    }
    Ok(serde_json::from_value(value)?)
}

enum Binding {
    Slot(usize),
    Literal(ScalarValue),
}

impl Binding {
    fn read<'a>(&'a self, row: &'a [ScalarValue]) -> &'a ScalarValue {
        match self {
            Self::Slot(slot) => &row[*slot],
            Self::Literal(value) => value,
        }
    }
}

impl Operand {
    fn binding(self, fields: &[&str], parameters: &Parameters<'_>) -> Result<Binding> {
        Ok(match self {
            Self::Feature { field } => {
                let key = field.strip_prefix("feature.").filter(|_| !fields.contains(&field.as_str())).unwrap_or(&field);
                Binding::Slot(field_slot(fields, key)?)
            }
            Self::Bar { field } => Binding::Slot(field_slot(&RAW_FIELDS, &field)?),
            Self::Constant { value } => Binding::Literal(literal(value)?),
            Self::Parameter { path } => Binding::Literal(parameters.get(&path)?),
        })
    }
}

struct Rule {
    id: String,
    side: String,
    left: Binding,
    right: Option<Binding>,
    operator: Operator,
    lookback: usize,
    required: bool,
    must: bool,
}

impl Rule {
    fn matches(&self, row: &[ScalarValue], previous: Option<&[ScalarValue]>) -> bool {
        let left = self.left.read(row).as_scalar();
        if matches!(self.operator, Operator::IsTrue | Operator::IsFalse) {
            return left.truth() == matches!(self.operator, Operator::IsTrue);
        }
        if matches!(self.operator, Operator::Rising | Operator::Falling) {
            let Some(previous) = previous else { return false };
            let before = self.left.read(previous).as_scalar();
            let (left, before) = match (left, before) {
                (Scalar::Bool(left), Scalar::Bool(before)) => (f64::from(u8::from(left)), f64::from(u8::from(before))),
                _ => (ordered(left), ordered(before)),
            };
            return if matches!(self.operator, Operator::Rising) { left > before } else { left < before };
        }
        let right = self.right.as_ref().expect("validated comparison operand");
        let current = right.read(row).as_scalar();
        match self.operator {
            Operator::Eq => equal(left, current),
            Operator::Neq => !equal(left, current),
            Operator::Gt => ordered(left) > ordered(current),
            Operator::Gte => ordered(left) >= ordered(current),
            Operator::Lt => ordered(left) < ordered(current),
            Operator::Lte => ordered(left) <= ordered(current),
            Operator::CrossesAbove | Operator::CrossesBelow => {
                let Some(previous) = previous else { return false };
                let (before_left, before_right) = (ordered(self.left.read(previous).as_scalar()), ordered(right.read(previous).as_scalar()));
                if matches!(self.operator, Operator::CrossesAbove) {
                    before_left <= before_right && ordered(left) > ordered(current)
                } else { before_left >= before_right && ordered(left) < ordered(current) }
            }
            _ => unreachable!("operand form checked before comparison"),
        }
    }
}

struct Phase {
    combine: Combine,
    rules: Vec<Rule>,
    price: Option<Binding>,
    price_by_side: Option<BTreeMap<String, Binding>>,
    metadata: Option<BTreeMap<String, Binding>>,
    reference_levels: Option<BTreeMap<String, Binding>>,
    minimum: usize,
}

impl Phase {
    fn compile(
        combine: Combine, definitions: Vec<RuleDefinition>, template: Template, names: &[&str], alias: &str,
        minimum: Option<usize>, mut must: BTreeSet<String>, parameters: &Parameters<'_>,
        sides: &[(&str, &str, &str)],
    ) -> Result<Self> {
        let mut rules = Vec::new();
        let mut ids = BTreeSet::new();
        for rule in definitions {
            if !ids.insert(rule.id.clone()) || rule.id.is_empty() {
                return Err(invalid("invalid single-clock signal rule identity"));
            }
            let side = rule.side.unwrap_or_default();
            if !matches!(side.as_str(), "" | "long" | "short" | "both") {
                return Err(invalid("invalid single-clock signal rule side"));
            }
            let required = rule.required.unwrap_or(true);
            let is_must = must.remove(&rule.id);
            if is_must && (!required || rule.enabled == Some(false)) {
                return Err(invalid("required signal rule must be enabled and required"));
            }
            if rule.enabled != Some(false) {
                let lookback = rule.lookback.unwrap_or(1).max(1);
                if lookback > 10_000 || rule.operator.uses_right() && rule.right.is_none() {
                    return Err(invalid("signal rule operand count or lookback is unsupported"));
                }
                rules.push(Rule {
                    id: if alias.is_empty() { rule.id } else { format!("{alias}:{}", rule.id) },
                    side,
                    left: rule.left.binding(names, parameters)?,
                    right: if rule.operator.uses_right() {
                        rule.right.map(|value| value.binding(names, parameters)).transpose()?
                    } else {
                        None
                    },
                    operator: rule.operator,
                    lookback: if rule.operator.uses_previous() { lookback } else { 0 },
                    required,
                    must: is_must,
                });
            }
        }
        if !must.is_empty() || matches!(combine, Combine::NOfAll) && minimum.is_none_or(|count| count == 0) {
            return Err(invalid("invalid signal rule minimum or required rule identity"));
        }
        if let Some(prices) = &template.entry_price_by_side {
            if template.entry_price.is_some() || prices.keys().any(|side| !matches!(side.as_str(), "long" | "short"))
                || sides.iter().any(|(side, _, _)| !prices.contains_key(*side))
            {
                return Err(invalid("entry price by side requires every enabled direction"));
            }
        }
        let compile_fields = |fields: BTreeMap<String, Operand>| {
            fields.into_iter().map(|(key, operand)| Ok((key, operand.binding(names, parameters)?)))
                .collect::<Result<BTreeMap<_, _>>>()
        };
        Ok(Self {
            combine,
            rules,
            price: template.entry_price.map(|value| value.binding(names, parameters)).transpose()?,
            price_by_side: template.entry_price_by_side.map(compile_fields).transpose()?,
            metadata: template.metadata.map(compile_fields).transpose()?,
            reference_levels: template.reference_levels.map(compile_fields).transpose()?,
            minimum: minimum.unwrap_or(0),
        })
    }

    fn match_rules<'a>(&'a self, side: &str, row: &[ScalarValue], history: &VecDeque<(Bar, Vec<ScalarValue>)>,
                       record_optional: bool) -> Option<(Vec<&'a str>, Vec<&'a str>)> {
        let mut ids = Vec::new();
        let mut failed_optional = Vec::new();
        let mut applicable = false;
        let mut required = 0;
        let mut passed = 0;
        let mut failed_must = false;
        for rule in &self.rules {
            if !rule.side.is_empty() && rule.side != side && rule.side != "both" {
                continue;
            }
            applicable = true;
            let previous = rule.lookback.checked_sub(1).and_then(|age| history.get(age)).map(|(_, row)| row.as_slice());
            let matches = rule.matches(row, previous);
            if matches {
                ids.push(rule.id.as_str());
            } else if record_optional && (!rule.required || matches!(self.combine, Combine::NOfAll) && !rule.must) {
                failed_optional.push(rule.id.as_str());
            }
            if rule.required {
                required += 1;
                passed += usize::from(matches);
                failed_must |= rule.must && !matches;
            }
        }
        let accepted = required == 0 || match self.combine {
            Combine::All => required == passed,
            Combine::Any => passed > 0,
            Combine::NOfAll => passed >= self.minimum && !failed_must,
        };
        (applicable && accepted).then_some((ids, failed_optional))
    }

    fn applies(&self, side: &str) -> bool {
        self.rules.iter().any(|rule| rule.side.is_empty() || rule.side == side || rule.side == "both")
    }
}

pub(super) struct DecisionRules {
    pub(super) flat_gate: bool,
    sides: Vec<(&'static str, &'static str, &'static str)>,
    entry: Phase,
    exit: Phase,
    groups: Vec<(Phase, Phase)>,
    entry_combine: Combine,
    exit_combine: Combine,
    merges: Vec<(String, Vec<usize>)>,
    features_width: usize,
    replay_source: &'static str,
    legacy: bool,
}

// The declaration order also supplies the sorted keys used by source identities.
#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct Signal<'a> {
    pub(super) action: &'static str,
    bar_index: usize,
    confidence: serde_json::Number,
    #[serde(flatten, skip_serializing_if = "Option::is_none")]
    tracker_fields: Option<Value>,
    pub(super) entry_price: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    failed_optional_rule_ids: Option<Vec<&'a str>>,
    matched_rule_ids: Vec<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) metadata: Option<BTreeMap<&'a str, &'a ScalarValue>>,
    price: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) producer_node_id: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) quantity: Option<f64>,
    reason: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    reference_levels: Option<BTreeMap<&'a str, &'a ScalarValue>>,
    replay_source: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) route_episode_id: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) route_key: Option<&'a str>,
    side: &'static str,
    pub(super) symbol: &'a str,
    timeframe: &'a str,
    pub(super) timestamp: Cow<'a, str>,
}

impl<'a> Signal<'a> {
    pub(super) fn tracker(clock: &'a Clock<'_>, index: usize, close: f64, action: &'static str, fields: Value) -> Self {
        Self { action, bar_index: index, confidence: serde_json::Number::from_f64(0.79).unwrap(),
            tracker_fields: Some(fields), entry_price: close, price: close, side: action,
            timestamp: Cow::Borrowed(&clock.signal_timestamp), symbol: clock.symbol, timeframe: clock.timeframe,
            reason: format!("trendtracker_{}_qualified", action.to_ascii_lowercase()),
            replay_source: "workflow_engine_trendtracker", failed_optional_rule_ids: None,
            matched_rule_ids: Vec::new(), metadata: None, producer_node_id: None, quantity: None,
            reference_levels: None, route_key: None, route_episode_id: None }
    }
}

impl DecisionRules {
    fn sides(direction: &str) -> Result<Vec<(&'static str, &'static str, &'static str)>> {
        match direction {
            "long_only" => Ok(vec![("long", "BUY", "EXIT_LONG")]),
            "short_only" => Ok(vec![("short", "SELL", "EXIT_SHORT")]),
            "long_short" => Ok(vec![("long", "BUY", "EXIT_LONG"), ("short", "SELL", "EXIT_SHORT")]),
            _ => Err(invalid("unsupported single-clock signal direction")),
        }
    }

    fn compile_legacy(config: &Value, layouts: &BTreeMap<String, Vec<String>>, runtime: &Value) -> Result<Self> {
        let config: LegacyConfig = serde_json::from_value(config.clone())?;
        let replay_source = match config.version.as_str() {
            "signal_rule_engine.dsl.v1" => "signal_rule_engine_dsl_v1",
            "signal_rule_engine.dsl.v2" => "signal_rule_engine_dsl_v2",
            _ => return Err(invalid("unsupported legacy signal rule version")),
        };
        if layouts.len() != 1 || config.unknown_policy.as_deref().is_some_and(|policy| policy != "no_signal") {
            return Err(invalid("legacy signal rules require one exact feature frame"));
        }
        let sides = Self::sides(config.direction.as_deref().unwrap_or("long_short"))?;
        let features = layouts.values().next().expect("single feature frame");
        let names = features.iter().map(String::as_str).collect::<Vec<_>>();
        let parameters = Parameters { node:&config.parameters, runtime };
        let combine = config.combine.unwrap_or(Combine::All);
        if config.entry_rules.iter().all(|rule| rule.enabled == Some(false))
            || !matches!(combine, Combine::NOfAll) && (config.minimum_matches.is_some() || !config.must.is_empty())
        {
            return Err(invalid("invalid legacy signal match policy"));
        }
        let entry_ids = config.entry_rules.iter().map(|rule| rule.id.as_str()).collect::<BTreeSet<_>>();
        let exit_ids = config.exit_rules.iter().map(|rule| rule.id.as_str()).collect::<BTreeSet<_>>();
        if entry_ids.intersection(&exit_ids).next().is_some()
            || config.must.iter().any(|id| !entry_ids.contains(id.as_str()) && !exit_ids.contains(id.as_str()))
        {
            return Err(invalid("invalid legacy signal rule identity"));
        }
        let entry_must = config.must.iter().filter(|id| entry_ids.contains(id.as_str())).cloned().collect();
        let exit_must = config.must.iter().filter(|id| exit_ids.contains(id.as_str())).cloned().collect();
        let defaults = || Template::default();
        let template = |template| Phase::compile(Combine::All,Vec::new(),template,&names,"",None,BTreeSet::new(),&parameters,&sides);
        let entry = template(config.signal_template)?;
        let exit = template(defaults())?;
        let entry_rules = Phase::compile(combine,config.entry_rules,defaults(),&names,"",config.minimum_matches,entry_must,&parameters,&sides)?;
        let exit_rules = Phase::compile(combine,config.exit_rules,defaults(),&names,"",config.minimum_matches,exit_must,&parameters,&sides)?;
        Ok(Self { flat_gate:false, sides, entry, exit, groups:vec![(entry_rules,exit_rules)], entry_combine:Combine::All,
            exit_combine:Combine::All, merges:Vec::new(), features_width:features.len(), replay_source, legacy:true })
    }

    pub(super) fn check_feedback_identity(&self) -> Result<()> {
        match self.entry.metadata.as_ref().and_then(|metadata| metadata.get("executionFeedbackRef")) {
            Some(Binding::Slot(_)) => Ok(()),
            Some(Binding::Literal(ScalarValue::Text(reference))) if super::feedback::valid_reference(reference) => Ok(()),
            _ => Err(invalid("execution_feedback_ref_invalid")),
        }
    }

    pub(super) fn compile(config: &Value, layouts: &BTreeMap<String, Vec<String>>, stateful: bool,
                         causal_availability: bool, runtime: &Value) -> Result<Self> {
        if matches!(config["version"].as_str(), Some("signal_rule_engine.dsl.v1" | "signal_rule_engine.dsl.v2")) {
            return Self::compile_legacy(config, layouts, runtime);
        }
        let config: Config = serde_json::from_value(config.clone())?;
        let unknown_policy = config.unknown_policy.as_deref()
            .filter(|value| !value.is_empty()).unwrap_or("no_signal");
        let feature_set_combine = config.feature_set_combine.unwrap_or_default();
        if config.version != "signal_rule_engine.dsl.v3" || config.alignment.mode != "exact"
            || config.alignment.on_missing != "unknown" || !unknown_policy.trim().eq_ignore_ascii_case("no_signal")
            || !layouts.contains_key(&config.anchor_input)
            || config.feature_sets.iter().flat_map(RuleGroup::aliases).collect::<BTreeSet<_>>()
                != layouts.keys().map(String::as_str).collect()
            || config.require_causal_availability == Some(true) && !causal_availability
            || feature_set_combine.iter().any(|(key, combine)| !matches!(key.as_str(), "entry" | "exit") || matches!(combine, Combine::NOfAll))
        {
            return Err(invalid("unsupported single-clock signal rule configuration"));
        }
        let flat_gate = match config.entry_execution_gate.as_deref() {
            None => false,
            Some("flat_no_pending.v1") if stateful => true,
            _ => return Err(invalid("unsupported historical entry execution gate")),
        };
        let sides = Self::sides(&config.direction)?;
        let template_names: Vec<_> = layouts[&config.anchor_input].iter().map(String::as_str).collect();
        let parameters = Parameters { node: &config.parameters, runtime };
        let compile_template = |template| Phase::compile(Combine::All, Vec::new(), template, &template_names,
            &config.anchor_input, None, BTreeSet::new(), &parameters, &sides);
        let entry = compile_template(config.signal_template)?;
        let exit = compile_template(config.exit_signal_template)?;
        let mut groups = Vec::with_capacity(config.feature_sets.len());
        let mut group_names = BTreeSet::new();
        let mut merges = Vec::new();
        let features_width = layouts.values().map(Vec::len).max().unwrap_or(0);
        for group in config.feature_sets {
            let aliases = group.aliases();
            let name = aliases.join("+");
            if aliases.is_empty() || !group_names.insert(name.clone()) {
                return Err(invalid("duplicate historical signal group alias"));
            }
            let names: Vec<_> = if let [alias] = aliases.as_slice() {
                layouts[*alias].iter().map(String::as_str).collect()
            } else {
                let mut slots = BTreeMap::<&str,Vec<usize>>::new();
                for alias in aliases {
                    for (index, field) in layouts[alias].iter().enumerate().filter(|(_,field)| !field.is_empty()) {
                        slots.entry(field.as_str()).or_default().push(index);
                    }
                }
                let mut names = vec!["";features_width + merges.len()];
                for (field, slots) in slots {
                    if let [slot] = slots.as_slice() {
                        names[*slot] = field;
                    } else {
                        merges.push((field.to_owned(),slots));
                        names.push(field);
                    }
                }
                names
            };
            groups.push((
                Phase::compile(group.entry_combine.unwrap_or(Combine::All),group.entry_rules.unwrap_or_default(),
                    Template::default(),&names,&name,
                    group.entry_minimum_matches,group.entry_must,&parameters,&sides)?,
                Phase::compile(group.exit_combine.unwrap_or(Combine::Any),group.exit_rules.unwrap_or_default(),
                    Template::default(),&names,&name,
                    group.exit_minimum_matches,group.exit_must,&parameters,&sides)?,
            ));
        }
        Ok(Self {
            flat_gate, entry, exit, groups, sides,
            entry_combine:feature_set_combine.get("entry").copied().unwrap_or(Combine::All),
            exit_combine:feature_set_combine.get("exit").copied().unwrap_or(Combine::Any),
            merges,features_width,replay_source:"signal_rule_engine_dsl_v3",legacy:false,
        })
    }

    pub(super) fn materialize_groups(&self, row: &mut Vec<ScalarValue>) -> Result<()> {
        if self.merges.is_empty() { return Ok(()); }
        row.resize(self.features_width, ScalarValue::Null);
        for (field, slots) in &self.merges {
            let mut values = slots.iter().map(|&slot| &row[slot]).filter(|value| !matches!(value, ScalarValue::Null));
            let first = values.next().unwrap_or(&ScalarValue::Null);
            if values.any(|value| !equal(first.as_scalar(), value.as_scalar())) {
                return Err(invalid(format!("historical decision feature collision: {field}")));
            }
            row.push(first.clone());
        }
        Ok(())
    }

    pub(super) fn history_capacity(&self, stateful: bool) -> usize {
        let lookback = self.groups.iter().flat_map(|(entry, exit)| entry.rules.iter().chain(&exit.rules))
            .map(|rule| rule.lookback).max().unwrap_or(0);
        if stateful { lookback.min(1).max(usize::from(self.flat_gate)) } else { lookback }
    }

    pub(super) fn signals<'a>(&'a self, row: &'a [ScalarValue], clock: &'a Clock<'_>, close: f64, index: usize,
                              history: &VecDeque<(Bar, Vec<ScalarValue>)>) -> Vec<Signal<'a>> {
        let mut signals = Vec::new();
        for (entry, phase) in [(true, &self.entry), (false, &self.exit)] {
            for &(side, entry_action, exit_action) in &self.sides {
                let mut matching = Vec::new();
                let mut failed_optional = Vec::new();
                let (mut passes, mut applicable) = (0, 0);
                for (entry_group, exit_group) in &self.groups {
                    let group = if entry { entry_group } else { exit_group };
                    if let Some((ids, failed)) = group.match_rules(side, row, history, self.legacy) {
                        matching.extend(ids);
                        failed_optional.extend(failed);
                        passes += 1;
                        applicable += 1;
                    } else if group.applies(side) {
                        applicable += 1;
                    }
                }
                let combine = if entry { self.entry_combine } else { self.exit_combine };
                if passes == 0 || matches!(combine, Combine::All) && passes != applicable { continue; }
                let matched_ids = matching;
                let price = phase.price_by_side.as_ref().and_then(|prices| prices.get(side)).or(phase.price.as_ref())
                    .and_then(|value| match value.read(row).as_scalar() {
                    Scalar::Number(value) => Some(value),
                    Scalar::Text(value) => value.trim().parse::<f64>().ok().filter(|value| value.is_finite()),
                    _ => None,
                }).unwrap_or(close);
                let bind = |fields: &'a BTreeMap<String, Binding>| {
                    fields.iter().map(|(name, value)| (name.as_str(), value.read(row))).collect()
                };
                signals.push(Signal {
                    action: if entry { entry_action } else { exit_action }, bar_index: index,
                    confidence: 1.into(), tracker_fields: None, entry_price: price, reason: matched_ids.join(","), matched_rule_ids: matched_ids,
                    failed_optional_rule_ids: self.legacy.then_some(failed_optional),
                    metadata: phase.metadata.as_ref().map(bind), price, producer_node_id:None, quantity:None,
                    reference_levels: phase.reference_levels.as_ref().map(bind),
                    replay_source: self.replay_source, route_episode_id:None, route_key:None,
                    side, symbol: clock.symbol, timeframe: clock.timeframe,
                    timestamp: Cow::Borrowed(&clock.signal_timestamp),
                });
            }
        }
        signals
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn v3_signal_rules_use_frozen_workflow_defaults() {
        let layouts = BTreeMap::from([("features".to_owned(), vec!["ready".to_owned()])]);
        let mut config = json!({
            "version": "signal_rule_engine.dsl.v3",
            "anchorInput": "features",
            "direction": "long_only",
            "featureSets": [{
                "inputAlias": "features", "entryCombine": "all", "exitCombine": "any",
                "entryRules": [], "exitRules": []
            }]
        });
        let rules = DecisionRules::compile(&config, &layouts, false, false, &Value::Null).unwrap();
        assert!(matches!(rules.entry_combine, Combine::All));
        assert!(matches!(rules.exit_combine, Combine::Any));

        config["featureSets"][0].as_object_mut().unwrap().remove("exitCombine");
        config["featureSets"][0].as_object_mut().unwrap().remove("exitRules");
        let rules = DecisionRules::compile(&config, &layouts, false, false, &Value::Null).unwrap();
        assert!(matches!(rules.groups[0].1.combine, Combine::Any));
        config["featureSets"][0]["entryRules"] = json!([{"id":"saved-boolean", "operator":"is_true",
            "left":{"type":"feature", "ref":"ready"}, "right":{"type":"constant", "value":true}}]);
        let rules = DecisionRules::compile(&config, &layouts, false, false, &Value::Null).unwrap();
        assert!(rules.groups[0].0.rules[0].right.is_none());

        config["featureSets"][0]["entryRules"][0]["inputAlias"] = json!("features");
        config["featureSets"][0]["exitRules"] = json!([{"id":"protection", "inputAlias":"features",
            "operator":"is_true", "left":{"type":"feature", "ref":"ready"}}]);
        let with_provenance = DecisionRules::compile(&config, &layouts, false, false, &Value::Null).unwrap();
        let row = [ScalarValue::Bool(true)];
        assert_eq!(with_provenance.groups[0].0.rules[0].id, rules.groups[0].0.rules[0].id);
        assert!(with_provenance.groups[0].0.rules[0].matches(&row, None));
        assert!(with_provenance.groups[0].1.rules[0].matches(&row, None));

        config["unknownPolicy"] = Value::Null;
        config["featureSetCombine"] = json!({"entry": "any", "exit": "all"});
        let rules = DecisionRules::compile(&config, &layouts, false, false, &Value::Null).unwrap();
        assert!(matches!(rules.entry_combine, Combine::Any));
        assert!(matches!(rules.exit_combine, Combine::All));

        config["unknownPolicy"] = json!("unsupported");
        assert!(DecisionRules::compile(&config, &layouts, false, false, &Value::Null).is_err());
    }
}
