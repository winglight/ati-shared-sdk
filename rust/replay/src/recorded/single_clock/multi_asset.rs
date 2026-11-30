//! Causal market-frame alignment and decimal spread features.

use std::{collections::{BTreeMap, BTreeSet}, sync::Arc};

use chrono::{DateTime, SecondsFormat};
use serde::Deserialize;
use serde_json::{Value, json};

use crate::{Result, invalid, workflow::WorkflowGraph};

use super::{Bar, Clock, Features, ScalarValue, asof, feature_decimal::Decimal, timeframe_width};

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "lowercase")]
enum Missing {
    Error,
    Drop,
    Null,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct AlignmentConfig {
    version: String,
    anchor_input: String,
    direction: String,
    event_time_field: String,
    available_at_field: String,
    on_missing: Missing,
    #[serde(default)]
    freshness_limit_seconds: BTreeMap<String, Value>,
}

pub(super) struct Definition<'a> {
    config: AlignmentConfig,
    peers: BTreeMap<String, Peer<'a>>,
}

struct Peer<'a> {
    source: asof::Source<'a>,
    features: Features,
    freshness: Option<Decimal>,
    bars: Arc<[Bar]>,
    next: usize,
    current: Option<Value>,
}

pub(super) struct Alignment<'a> {
    anchor: String,
    anchor_columns: Vec<String>,
    peers: BTreeMap<String, Peer<'a>>,
    on_missing: Missing,
}

fn strict_decimal(value: &Value) -> Result<Decimal> {
    let text = if let Some(text) = value.as_str() {
        text.to_owned()
    } else if value.is_i64() || value.is_u64() {
        value.to_string()
    } else {
        return Err(invalid("multi_asset_decimal_invalid"));
    };
    text.parse().map_err(|_| invalid("multi_asset_decimal_invalid"))
}

fn append_columns(columns: &mut Vec<String>, fields: &[&str]) -> Result<()> {
    for name in fields {
        if columns.iter().any(|column| column == name) {
            return Err(invalid(format!("duplicate multi-asset field {name}")));
        }
        columns.push((*name).to_owned());
    }
    Ok(())
}

impl<'a> Definition<'a> {
    pub(super) fn compile(graph: &WorkflowGraph<'a>, node: &'a str) -> Result<(&'a str, Self, Vec<&'a str>)> {
        let config: AlignmentConfig = serde_json::from_value(graph.node(node)["config"].clone())?;
        if config.version != "feature_multi_asset_align.v1" || config.direction != "backward"
            || config.event_time_field != "eventTime" || config.available_at_field != "availableAt"
        {
            return Err(invalid("unsupported multi-asset alignment clocks"));
        }
        let mut anchor = None;
        let mut peers = BTreeMap::new();
        let mut branches = Vec::new();
        for edge in graph.incoming(node) {
            if edge["fromPath"] != "$" || edge["toInputKey"] != "frames"
                || !edge["when"].is_null() || !edge["toInputHandle"].is_null()
            {
                return Err(invalid("unsupported multi-asset feature edge"));
            }
            let alias = edge["toInputAlias"].as_str().map(str::trim).filter(|key| !key.is_empty())
                .ok_or_else(|| invalid("multi_asset_aliases_invalid"))?;
            let frame = edge["fromNodeId"].as_str().expect("validated multi-asset edge");
            if alias == config.anchor_input.trim() {
                if anchor.replace(frame).is_some() {
                    return Err(invalid("multi_asset_aliases_invalid"));
                }
                continue;
            }
            if graph.node_type(frame) != "feature.indicator_pack" || graph.node(frame)["enabled"] != true {
                return Err(invalid("multi-asset peers require a native market feature frame"));
            }
            let source = graph.single_input(frame, "bars")?;
            graph.sole_edge(frame, "bars", "$.data.bars")?;
            if graph.node_type(source) != "source.market_bars" || graph.node(source)["enabled"] != true
                || !graph.incoming(source).is_empty()
            {
                return Err(invalid("multi-asset peers require independent market bars"));
            }
            let identity = asof::source_identity(&graph.node(source)["config"])?;
            let features = Features::compile(&graph.node(frame)["config"], timeframe_width(identity.1).unwrap())?
                .for_node(frame);
            let freshness = config.freshness_limit_seconds.get(alias).map(strict_decimal).transpose()?;
            if freshness.as_ref().is_some_and(|limit| !limit.is_positive()) {
                return Err(invalid("multi_asset_freshness_invalid"));
            }
            let peer = Peer {
                source: identity, features, freshness, bars: Arc::from([]), next: 0, current: None,
            };
            if peers.insert(alias.to_owned(), peer).is_some() {
                return Err(invalid("multi_asset_aliases_invalid"));
            }
            branches.extend([frame, source]);
        }
        if peers.is_empty() {
            return Err(invalid("multi_asset_aliases_invalid"));
        }
        let anchor = anchor.ok_or_else(|| invalid("multi_asset_anchor_invalid"))?;
        Ok((anchor, Self { config, peers }, branches))
    }

    pub(super) fn bind(self, columns: &mut Vec<String>) -> Result<Alignment<'a>> {
        let anchor_columns = columns.clone();
        append_columns(columns, &["end", "eventTime", "availableAt", "anchorAlias", "inputs", "missingAliases", "staleAliases"])?;
        Ok(Alignment {
            anchor: self.config.anchor_input.trim().to_owned(), anchor_columns,
            peers: self.peers, on_missing: self.config.on_missing,
        })
    }
}

fn end_label(bar: Bar) -> Result<String> {
    DateTime::from_timestamp(bar.end, 0).map(|clock| clock.to_rfc3339_opts(SecondsFormat::Secs, true))
        .ok_or_else(|| invalid("invalid multi-asset availability clock"))
}

fn payload(columns: &[String], frame: &[ScalarValue], bar: Bar, event: &str) -> Result<Value> {
    let mut object = columns.iter().zip(frame).map(|(field, value)| {
        Ok((field.clone(), serde_json::to_value(value)?))
    }).collect::<Result<serde_json::Map<String, Value>>>()?;
    let end = end_label(bar)?;
    object.insert("end".to_owned(), json!(end));
    object.insert("eventTime".to_owned(), json!(event));
    object.insert("availableAt".to_owned(), json!(end));
    Ok(Value::Object(object))
}

impl<'a> Alignment<'a> {
    pub(super) fn emit_computations(&self, capture: &mut super::report::Capture<'_>) -> Result<()> {
        for peer in self.peers.values() {
            peer.features.emit_computations(capture)?;
        }
        Ok(())
    }

    pub(super) fn bind_cash(&mut self, calendar: Option<&super::cash_features::Calendar>) -> Result<()> {
        for peer in self.peers.values_mut() {
            peer.features.bind_cash(calendar)?;
        }
        Ok(())
    }

    pub(super) fn sources(&self) -> impl Iterator<Item = asof::Source<'a>> + '_ {
        self.peers.values().map(|peer| peer.source)
    }

    pub(super) fn bind_source(&mut self, source: asof::Source<'_>, bars: &Arc<[Bar]>) {
        for peer in self.peers.values_mut().filter(|peer| peer.source == source) {
            peer.features.initialize_indicators(bars);
            peer.bars = Arc::clone(bars);
        }
    }

    pub(super) fn step(&mut self, row: &mut Vec<ScalarValue>, bar: Bar, clock: &Clock<'_>) -> Result<bool> {
        let mut matched = serde_json::Map::new();
        let mut missing = Vec::new();
        let mut stale = Vec::new();
        for (alias, peer) in &mut self.peers {
            if peer.bars.is_empty() {
                return Err(invalid("feature.multi_asset_align requires non-empty feature rows for every alias"));
            }
            while let Some(&candidate) = peer.bars.get(peer.next) {
                if candidate.start > bar.start || candidate.end > bar.end {
                    break;
                }
                let clock = Clock::new(candidate, peer.source.0, peer.source.1)?;
                let features = peer.features.step(candidate, &clock, peer.next)?;
                peer.current = Some(payload(&peer.features.names, &features, candidate, &clock.timestamp)?);
                peer.next += 1;
            }
            let observation = match &peer.current {
                None => {
                    missing.push(alias.clone());
                    Value::Null
                }
                Some(observation) => {
                    let candidate = peer.bars[peer.next - 1];
                    let age = Decimal::from((bar.end - candidate.end) as usize);
                    if peer.freshness.as_ref().is_some_and(|limit| age.subtract(limit, 34).is_positive()) {
                        stale.push(alias.clone());
                        Value::Null
                    } else {
                        observation.clone()
                    }
                }
            };
            matched.insert(alias.clone(), observation);
        }
        if !missing.is_empty() || !stale.is_empty() {
            match self.on_missing {
                Missing::Error => return Err(invalid("multi_asset_observation_unavailable")),
                Missing::Drop => return Ok(false),
                Missing::Null => {}
            }
        }
        matched.insert(self.anchor.clone(), payload(&self.anchor_columns, row, bar, &clock.timestamp)?);
        let end = end_label(bar)?;
        row.extend([
            ScalarValue::Text(end.clone()),
            ScalarValue::Text(clock.timestamp.clone()),
            ScalarValue::Text(end),
            ScalarValue::Text(self.anchor.clone()),
            ScalarValue::Json(Value::Object(matched)),
            ScalarValue::TextList(missing),
            ScalarValue::TextList(stale),
        ]);
        Ok(true)
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct SpreadConfig {
    version: String,
    legs: Vec<Leg>,
    on_missing: Option<Missing>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Leg {
    input_alias: String,
    price_field: Option<String>,
    weight_decimal: Value,
}

pub(super) struct Spread {
    inputs: usize,
    legs: Vec<(String, String, Decimal)>,
    drop_unavailable: bool,
}

impl Spread {
    pub(super) fn compile(value: &Value, names: &mut Vec<String>) -> Result<Self> {
        let config: SpreadConfig = serde_json::from_value(value.clone())?;
        if config.version != "feature_synthetic_spread.v1" {
            return Err(invalid("synthetic_spread_version_unsupported"));
        }
        let inputs = names.iter().position(|name| name == "inputs")
            .ok_or_else(|| invalid("synthetic_spread_input_invalid"))?;
        let mut aliases = BTreeSet::new();
        let legs = config.legs.into_iter().map(|leg| {
            let alias = leg.input_alias.trim();
            let price = leg.price_field.as_deref().unwrap_or("close").trim();
            let weight = strict_decimal(&leg.weight_decimal)?;
            if alias.is_empty() || price.is_empty() || weight.is_zero() || !aliases.insert(alias.to_owned()) {
                return Err(invalid("synthetic_spread_legs_invalid"));
            }
            Ok((alias.to_owned(), price.to_owned(), weight))
        }).collect::<Result<Vec<_>>>()?;
        if legs.len() < 2 {
            return Err(invalid("synthetic_spread_legs_invalid"));
        }
        append_columns(names, &["spreadDecimal", "spreadLegs"])?;
        Ok(Self { inputs, legs, drop_unavailable: matches!(config.on_missing, Some(Missing::Drop)) })
    }

    pub(super) fn step(&self, row: &mut Vec<ScalarValue>) -> Result<bool> {
        const PRECISION: i32 = 28;
        let ScalarValue::Json(inputs) = &row[self.inputs] else {
            return Err(invalid("synthetic_spread_input_invalid"));
        };
        let mut total = Decimal::from(0);
        let mut contributions = Vec::with_capacity(self.legs.len());
        for (alias, field, weight) in &self.legs {
            let Some(price) = inputs.get(alias).and_then(|leg| leg.get(field)).filter(|price| !price.is_null()) else {
                return if self.drop_unavailable { Ok(false) } else { Err(invalid("synthetic_spread_price_unavailable")) };
            };
            let price = strict_decimal(price)?;
            let weighted = price.multiply(weight, PRECISION);
            total = total.add(&weighted, PRECISION);
            contributions.push(json!({
                "inputAlias":alias,"priceDecimal":price.text(),"weightDecimal":weight.text(),
                "contributionDecimal":weighted.text()
            }));
        }
        row.push(ScalarValue::Text(total.text()));
        row.push(ScalarValue::Json(Value::Array(contributions)));
        Ok(true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bar(start: i64, end: i64) -> Bar {
        Bar {
            start, end, open: 100.0, high: 101.0, low: 99.0, close: 100.25,
            volume: 1.0, ny_close_second: 36_000, source_flags: 0,
        }
    }

    #[test]
    fn alignment_requires_both_clocks_and_enforces_freshness() {
        let features = Features::compile(&json!({"version":"indicator_pack.v2"}), 60).unwrap();
        let mut names = features.names.clone();
        let definition = Definition {
            config: serde_json::from_value(json!({
                "version":"feature_multi_asset_align.v1","anchorInput":"fast","direction":"backward",
                "eventTimeField":"eventTime","availableAtField":"availableAt","onMissing":"null",
            })).unwrap(),
            peers: BTreeMap::from([("peer".to_owned(), Peer {
                source: ("MES", "1m"), features, freshness: Some("120".parse().unwrap()),
                bars: Arc::from([bar(60, 120), bar(300, 390)]), next: 0, current: None,
            })]),
        };
        let mut alignment = definition.bind(&mut names).unwrap();
        let spread = Spread::compile(&json!({
            "version":"feature_synthetic_spread.v1","onMissing":"drop",
            "legs":[{"inputAlias":"fast","priceField":"barIndex","weightDecimal":"1.2"},
                    {"inputAlias":"peer","priceField":"barIndex","weightDecimal":"-3.4"}],
        }), &mut names).unwrap();
        let slot = |name: &str| names.iter().position(|value| value == name).unwrap();
        for (index, (anchor, expected)) in [
            (bar(0, 120), json!(["peer"])),
            (bar(120, 240), json!([])),
            (bar(180, 300), json!([])),
            (bar(310, 360), json!([])),
            (bar(360, 450), json!([])),
        ].into_iter().enumerate() {
            let clock = Clock::new(anchor, "MNQ", "5m").unwrap();
            let mut row = vec![ScalarValue::Null; alignment.anchor_columns.len()];
            row[slot("barIndex")] = ScalarValue::Integer(index as i64);
            assert!(alignment.step(&mut row, anchor, &clock).unwrap());
            assert_eq!(serde_json::to_value(&row[slot("missingAliases")]).unwrap(), expected);
            let stale = if matches!(index, 2 | 3) { json!(["peer"]) } else { json!([]) };
            assert_eq!(serde_json::to_value(&row[slot("staleAliases")]).unwrap(), stale);
            if spread.step(&mut row).unwrap() {
                let expected = if index == 1 { "1.2" } else { "1.4" };
                assert_eq!(serde_json::to_value(&row[slot("spreadDecimal")]).unwrap(), expected);
            } else {
                assert!(matches!(index, 0 | 2 | 3));
            }
        }
    }
}
