use std::collections::{BTreeSet, HashSet};

use serde::Deserialize;
use serde_json::{Value, json};

use crate::{Result, invalid, workflow::WorkflowGraph};

use super::{RAW_FIELDS, ScalarValue, field_slot, report::Capture, super::account::utc_clock};

const REFS: &str = "entryFillRefs";
const SEQUENCE: &str = "entryFillSequence";

pub(super) fn valid_reference(value: &str) -> bool {
    !value.is_empty() && value.trim() == value && value.chars().count() <= 512 && !value.chars().any(|c| c < ' ')
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct Merge {
    version: String,
    primary_input_alias: String,
    join_keys: Vec<String>,
    collision_policy: String,
    missing_row_policy: String,
    inputs: [MergeInput; 2],
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct MergeInput {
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

enum Projection {
    Feature(usize),
    References,
    Sequence,
}

pub(super) struct MergeProjection {
    steps: Vec<Projection>,
    market_only_projection: bool,
}

impl Merge {
    pub(super) fn compile_node<'a>(graph: &WorkflowGraph<'a>, node: &str) -> Result<(&'a str, Self)> {
        let config: Self = serde_json::from_value(graph.node(node)["config"].clone())?;
        if config.version != "row_merge.v1" || config.join_keys != ["symbol", "timestamp"]
            || config.collision_policy != "error" || config.missing_row_policy != "error"
            || graph.incoming(node).len() != 2 || config.inputs[0].input_alias == config.inputs[1].input_alias
        {
            return Err(invalid("unsupported execution feedback row merge"));
        }
        let mut primary = None;
        for branch in &config.inputs {
            let edges: Vec<_> = graph.incoming(node).iter()
                .filter(|edge| edge["toInputAlias"] == branch.input_alias).collect();
            let [edge] = edges.as_slice() else {
                return Err(invalid("invalid execution feedback merge input"));
            };
            if edge["toInputKey"] != "features" || edge["fromPath"] != "$" || !edge["when"].is_null()
                || !edge["toInputHandle"].is_null()
            {
                return Err(invalid("unsupported execution feedback merge edge"));
            }
            let source = edge["fromNodeId"].as_str().expect("validated source node");
            if branch.input_alias == config.primary_input_alias {
                primary = Some(source);
            } else if graph.node_type(source) != "source.execution_feedback" || graph.node(source)["enabled"] != true
                || graph.node(source)["config"] != json!({"version":"execution_feedback.v1"})
                || !graph.incoming(source).is_empty()
            {
                return Err(invalid("execution feedback merge requires the native feedback owner"));
            }
        }
        Ok((primary.ok_or_else(|| invalid("execution feedback merge has no primary input"))?, config))
    }

    pub(super) fn project(self, upstream: &[String]) -> Result<(Vec<String>, MergeProjection)> {
        let upstream: Vec<_> = upstream.iter().map(String::as_str).collect();
        // The raw bar remains available to a decision's typed bar operands.
        let mut names: Vec<_> = RAW_FIELDS.into_iter().map(str::to_owned).collect();
        let mut steps: Vec<_> = (0..names.len()).map(Projection::Feature).collect();
        let mut declared = BTreeSet::new();
        let market_only_projection = self.inputs.iter().all(|buffer| !buffer.select.is_empty()
            && buffer.select.iter().all(|field| field.alias.is_none()));
        for input in self.inputs {
            for Field { field, alias } in input.select {
                let name = alias.unwrap_or_else(|| field.clone());
                if name.is_empty() || !declared.insert(name.clone()) {
                    return Err(invalid("execution feedback merge field collision"));
                }
                let step = if input.input_alias == self.primary_input_alias {
                    let slot = field_slot(&upstream, &field)?;
                    if RAW_FIELDS.contains(&name.as_str()) && name == field {
                        continue;
                    }
                    Projection::Feature(slot)
                } else {
                    match field.as_str() {
                        REFS => Projection::References,
                        SEQUENCE => Projection::Sequence,
                        _ => return Err(invalid("unsupported execution feedback field")),
                    }
                };
                if RAW_FIELDS.contains(&name.as_str()) {
                    return Err(invalid("execution feedback merge cannot replace the raw clock"));
                }
                names.push(name);
                steps.push(step);
            }
        }
        Ok((names, MergeProjection { steps, market_only_projection }))
    }
}

impl MergeProjection {
    pub(super) fn supports_warmup(&self, input_slots: &BTreeSet<usize>) -> bool {
        self.market_only_projection && input_slots.iter().all(|&slot| {
            matches!(self.steps.get(slot), Some(Projection::Feature(_)))
        })
    }

    pub(super) fn apply(&self, features: &[ScalarValue], snapshot: &Snapshot) -> Vec<ScalarValue> {
        self.steps.iter().map(|step| match step {
            Projection::Feature(slot) => features[*slot].clone(),
            Projection::References => ScalarValue::TextList(snapshot.references.clone()),
            Projection::Sequence => ScalarValue::Number(snapshot.sequence as f64),
        }).collect()
    }
}

#[derive(Default)]
pub(super) struct Snapshot {
    references: Vec<String>,
    sequence: u64,
}

impl Snapshot {
    pub(super) fn evidence(&self) -> Value {
        json!({"entryFillRefs":self.references,"entryFillSequence":self.sequence})
    }
}

#[derive(Default)]
pub(super) struct Ledger {
    pending: Snapshot,
    applied: HashSet<String>,
}

impl Ledger {
    pub(super) fn begin_bar(&mut self) -> Snapshot {
        Snapshot { references: std::mem::take(&mut self.pending.references), sequence: self.pending.sequence }
    }

    pub(super) fn applied_entry(&mut self, order: &str, reference: &str) {
        if self.applied.insert(order.to_owned()) {
            self.pending.sequence += 1;
            if !self.pending.references.iter().any(|value| value == reference) {
                self.pending.references.push(reference.to_owned());
            }
        }
    }
}

pub(super) struct Observation<'a> {
    node: &'a str,
    prefix: Option<(i64, i64, usize)>,
    first: Option<(i64, Option<u64>, Option<bool>)>,
    rows: usize,
    days: Option<usize>,
    ready: Option<usize>,
    gates: Vec<(String, usize, [usize; 4])>,
    truncated: bool,
}

fn valid_identifier(value: &str) -> bool {
    (1..=191).contains(&value.len()) && value.bytes().all(|byte| {
        byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'.' | b':' | b'-')
    })
}

impl<'a> Observation<'a> {
    pub(super) fn new(node: &'a str, first_export: usize, names: &[String]) -> Option<Self> {
        if !valid_identifier(node) {
            return None;
        }
        let mut gates: Vec<_> = names.iter().enumerate().skip(first_export)
            .filter(|(_, name)| valid_identifier(name))
            .map(|(slot, name)| (name.clone(), slot, [0; 4])).collect();
        let truncated = gates.len() > 64;
        gates.truncate(64);
        Some(Self {
            node, prefix: None, first: None, rows: 0, gates, truncated,
            days: names.iter().position(|name| name == "observedRthDays"),
            ready: names.iter().position(|name| name == "regimeReady"),
        })
    }

    pub(super) fn observe(&mut self, row: &[ScalarValue], time: i64, scored: bool) {
        if !scored {
            let (_, last, count) = self.prefix.get_or_insert((time, time, 0));
            *last = time;
            *count += 1;
            return;
        }
        if self.first.is_none() {
            let days = self.days.and_then(|slot| match row[slot] {
                ScalarValue::Number(n) if (0.0..9_007_199_254_740_992.0).contains(&n) && n.fract() == 0.0 => Some(n as u64),
                _ => None,
            });
            let ready = self.ready.and_then(|slot| match row[slot] {
                ScalarValue::Bool(value) => Some(value),
                _ => None,
            });
            self.first = Some((time, days, ready));
        }
        self.rows += 1;
        for (_, slot, counts) in &mut self.gates {
            counts[match row[*slot] {
                ScalarValue::Bool(true) => 0,
                ScalarValue::Bool(false) => 1,
                ScalarValue::Null => 2,
                _ => 3,
            }] += 1;
        }
    }

    pub(super) fn truncated(&self) -> bool {
        self.truncated
    }

    pub(super) fn first_scored(&self) -> Option<i64> {
        self.first.map(|(time,_,_)| time)
    }

    pub(super) fn emit(&self, capture: &mut Capture<'_>) -> Result<bool> {
        if let Some((first, last, rows)) = self.prefix {
            capture.feature_observation(None, json!({"observation":"prefix", "nodeId":self.node,
                "rowCount":rows, "firstTimestamp":utc_clock(first), "lastTimestamp":utc_clock(last)}))?;
        }
        let Some((first, days, ready)) = self.first else { return Ok(false) };
        capture.feature_observation(Some(first), json!({"observation":"first_scored", "nodeId":self.node,
            "scoredRowCount":self.rows, "firstFeatureTimestamp":utc_clock(first), "observedRthDays":days,
            "regimeReady":ready}))?;
        for (name, _, [yes, no, missing, other]) in &self.gates {
            capture.feature_observation(None, json!({"observation":"field_counts", "nodeId":self.node,
                "scoredRowCount":self.rows, "name":name, "trueCount":yes, "falseCount":no, "nullCount":missing,
                "otherCount":other}))?;
        }
        Ok(true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn feedback_is_once_per_applied_fill_and_visible_only_on_a_later_bar() {
        let mut ledger = Ledger::default();
        let decision = ledger.begin_bar();
        ledger.applied_entry("A", "open:confirmed");
        ledger.applied_entry("A", "open:confirmed");
        assert_eq!(decision.evidence(), json!({"entryFillRefs":[], "entryFillSequence":0}));
        assert_eq!(ledger.begin_bar().evidence(), json!({"entryFillRefs":["open:confirmed"], "entryFillSequence":1}));
        assert_eq!(ledger.begin_bar().evidence(), json!({"entryFillRefs":[], "entryFillSequence":1}));
        ledger.applied_entry("B", "open:confirmed");
        assert_eq!(ledger.begin_bar().evidence(), json!({"entryFillRefs":["open:confirmed"], "entryFillSequence":2}));
    }
}
