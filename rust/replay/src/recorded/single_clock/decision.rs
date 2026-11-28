use std::{borrow::Cow, collections::{BTreeMap, BTreeSet}};

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::{Result, formula::Scalar, invalid};

use super::{Clock, RAW_FIELDS, ScalarValue, field_slot};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Config {
    version: String,
    anchor_input: String,
    direction: String,
    alignment: Alignment,
    unknown_policy: String,
    feature_set_combine: BTreeMap<String, Combine>,
    feature_sets: [RuleGroup; 1],
    #[serde(default)]
    signal_template: Template,
    #[serde(default)]
    exit_signal_template: Template,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Alignment {
    mode: String,
    on_missing: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct RuleGroup {
    input_alias: String,
    entry_combine: Combine,
    exit_combine: Combine,
    entry_rules: Vec<RuleDefinition>,
    exit_rules: Vec<RuleDefinition>,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum Combine { All, Any }

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RuleDefinition {
    id: String,
    side: Option<String>,
    operator: Operator,
    left: Operand,
    enabled: Option<bool>,
    required: Option<bool>,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum Operator { IsTrue, IsFalse }

#[derive(Default, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Template {
    entry_price: Option<Operand>,
    metadata: Option<BTreeMap<String, Operand>>,
    reference_levels: Option<BTreeMap<String, Operand>>,
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum Operand {
    Feature { #[serde(rename = "ref")] field: String },
    Bar { field: String },
}

impl Operand {
    fn slot(self, fields: &[&str]) -> Result<usize> {
        match self {
            Self::Feature { field } => field_slot(fields, &field),
            Self::Bar { field } => field_slot(&RAW_FIELDS, &field),
        }
    }
}

struct Rule {
    id: String,
    side: String,
    slot: usize,
    expected: bool,
    required: bool,
}

struct Phase {
    combine: Combine,
    rules: Vec<Rule>,
    price: Option<usize>,
    metadata: Option<BTreeMap<String, usize>>,
    reference_levels: Option<BTreeMap<String, usize>>,
}

impl Phase {
    fn compile(
        combine: Combine, definitions: Vec<RuleDefinition>, template: Template, names: &[&str], alias: &str,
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
            if rule.enabled != Some(false) {
                rules.push(Rule {
                    id: format!("{alias}:{}", rule.id),
                    side,
                    slot: rule.left.slot(names)?,
                    expected: matches!(rule.operator, Operator::IsTrue),
                    required: rule.required.unwrap_or(true),
                });
            }
        }
        let compile_fields = |fields: BTreeMap<String, Operand>| {
            fields.into_iter().map(|(key, operand)| Ok((key, operand.slot(names)?)))
                .collect::<Result<BTreeMap<_, _>>>()
        };
        Ok(Self {
            combine,
            rules,
            price: template.entry_price.map(|value| value.slot(names)).transpose()?,
            metadata: template.metadata.map(compile_fields).transpose()?,
            reference_levels: template.reference_levels.map(compile_fields).transpose()?,
        })
    }

    fn match_rules<'a>(&'a self, side: &str, row: &[ScalarValue]) -> Option<Vec<&'a str>> {
        let mut ids = Vec::new();
        let mut applicable = false;
        let mut required = 0;
        let mut passed = 0;
        for rule in &self.rules {
            if !rule.side.is_empty() && rule.side != side && rule.side != "both" {
                continue;
            }
            applicable = true;
            let matches = row[rule.slot].as_scalar().truth() == rule.expected;
            if matches {
                ids.push(rule.id.as_str());
            }
            if rule.required {
                required += 1;
                passed += usize::from(matches);
            }
        }
        let accepted = required == 0 || match self.combine {
            Combine::All => required == passed,
            Combine::Any => passed > 0,
        };
        (applicable && accepted).then_some(ids)
    }
}

pub(super) struct DecisionRules {
    sides: Vec<(&'static str, &'static str, &'static str)>,
    entry: Phase,
    exit: Phase,
}

// The declaration order also supplies the sorted keys used by source identities.
#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(super) struct Signal<'a> {
    pub(super) action: &'static str,
    bar_index: usize,
    confidence: u8,
    pub(super) entry_price: f64,
    matched_rule_ids: Vec<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    metadata: Option<BTreeMap<&'a str, &'a ScalarValue>>,
    price: f64,
    reason: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    reference_levels: Option<BTreeMap<&'a str, &'a ScalarValue>>,
    replay_source: &'static str,
    side: &'static str,
    pub(super) symbol: &'a str,
    timeframe: &'a str,
    pub(super) timestamp: Cow<'a, str>,
}

impl DecisionRules {
    pub(super) fn compile(config: &Value, names: &[String], edge_alias: Option<&str>) -> Result<Self> {
        let config: Config = serde_json::from_value(config.clone())?;
        let [group] = config.feature_sets;
        if config.version != "signal_rule_engine.dsl.v3" || config.alignment.mode != "exact"
            || config.alignment.on_missing != "unknown" || config.unknown_policy != "no_signal"
            || config.anchor_input != group.input_alias || edge_alias != Some(group.input_alias.as_str())
            || config.feature_set_combine.keys().any(|key| !matches!(key.as_str(), "entry" | "exit"))
        {
            return Err(invalid("unsupported single-clock signal rule configuration"));
        }
        let sides = match config.direction.as_str() {
            "long_only" => vec![("long", "BUY", "EXIT_LONG")],
            "short_only" => vec![("short", "SELL", "EXIT_SHORT")],
            "long_short" => vec![("long", "BUY", "EXIT_LONG"), ("short", "SELL", "EXIT_SHORT")],
            _ => return Err(invalid("unsupported single-clock signal direction")),
        };
        let names: Vec<_> = names.iter().map(String::as_str).collect();
        Ok(Self {
            sides,
            entry: Phase::compile(group.entry_combine, group.entry_rules, config.signal_template, &names, &group.input_alias)?,
            exit: Phase::compile(group.exit_combine, group.exit_rules, config.exit_signal_template, &names, &group.input_alias)?,
        })
    }

    pub(super) fn signals<'a>(&'a self, row: &'a [ScalarValue], clock: &'a Clock<'_>, close: f64, index: usize) -> Vec<Signal<'a>> {
        let mut signals = Vec::new();
        for (entry, phase) in [(true, &self.entry), (false, &self.exit)] {
            for &(side, entry_action, exit_action) in &self.sides {
                let Some(matched_ids) = phase.match_rules(side, row) else { continue };
                let price = phase.price.and_then(|slot| match row[slot].as_scalar() {
                    Scalar::Number(value) => Some(value),
                    _ => None,
                }).unwrap_or(close);
                let bind = |fields: &'a BTreeMap<String, usize>| {
                    fields.iter().map(|(name, slot)| (name.as_str(), &row[*slot])).collect()
                };
                signals.push(Signal {
                    action: if entry { entry_action } else { exit_action }, bar_index: index,
                    confidence: 1, entry_price: price, reason: matched_ids.join(","), matched_rule_ids: matched_ids,
                    metadata: phase.metadata.as_ref().map(bind), price,
                    reference_levels: phase.reference_levels.as_ref().map(bind),
                    replay_source: "signal_rule_engine_dsl_v3", side, symbol: clock.symbol, timeframe: clock.timeframe,
                    timestamp: Cow::Borrowed(&clock.signal_timestamp),
                });
            }
        }
        signals
    }
}
