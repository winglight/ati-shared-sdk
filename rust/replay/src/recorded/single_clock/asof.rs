//! Backward ASOF over independently admitted, fixed-clock market streams.

use std::{collections::BTreeSet, sync::Arc};

use serde::Deserialize;
use serde_json::Value;

use crate::{Result, invalid, workflow::WorkflowGraph};

use super::{Bar, Clock, Features, RAW_FIELDS, ScalarValue, timeframe_width};

pub(super) type Source<'a> = (&'a str, &'a str);

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct Config {
    version: String,
    direction: Option<String>,
    left_time: Option<String>,
    right_time: Option<String>,
    partition_by: Option<Vec<String>>,
    allow_exact_matches: Option<bool>,
    prefix_by_timeframe: Option<bool>,
    prefix_separator: Option<String>,
    prefix_leading: Option<String>,
    require_closed: Option<bool>,
    missing_match_policy: Option<String>,
    output_features: Option<Vec<String>>,
}

pub(super) struct Definition<'a> {
    config: Config,
    context: Vec<ContextDefinition<'a>>,
}

struct ContextDefinition<'a> {
    symbol: &'a str,
    timeframe: &'a str,
    features: Features,
}

struct Context<'a> {
    source: Source<'a>,
    features: Features,
    columns: Vec<(usize, usize)>,
    rows: Arc<[Bar]>,
    next: usize,
    current: Vec<ScalarValue>,
}

pub(super) struct Join<'a> {
    context: Vec<Context<'a>>,
    projection: Vec<Option<usize>>,
    exact: bool,
}

pub(super) fn source_identity<'a>(config: &'a Value) -> Result<Source<'a>> {
    let symbol = config["symbol"].as_str().filter(|symbol| !symbol.is_empty()
        && symbol.bytes().all(|byte| byte.is_ascii_uppercase() || byte.is_ascii_digit() || matches!(byte, b'.' | b'-' | b'_')))
        .ok_or_else(|| invalid("invalid historical market source symbol"))?;
    let timeframe = config["timeframe"].as_str().filter(|frame| timeframe_width(frame).is_some())
        .ok_or_else(|| invalid("unsupported historical market source timeframe"))?;
    if config.as_object().is_none_or(|config| config.keys().any(|key| !matches!(key.as_str(),
        "symbol" | "timeframe" | "lookbackBars" | "historyLookback" | "requireCausalSourceClocks" | "requireAvailabilityAtBarEnd")))
    {
        return Err(invalid("unsupported historical market source configuration"));
    }
    Ok((symbol, timeframe))
}

impl<'a> Definition<'a> {
    pub(super) fn compile(graph: &WorkflowGraph<'a>, node: &'a str) -> Result<(&'a str, Self, Vec<&'a str>)> {
        let config: Config = serde_json::from_value(graph.node(node)["config"].clone())?;
        if config.version != "feature_asof_join.v1" || config.direction.as_deref().unwrap_or("backward") != "backward"
            || config.left_time.as_deref().unwrap_or("end") != "end" || config.right_time.as_deref().unwrap_or("end") != "end"
            || config.require_closed == Some(false) || config.missing_match_policy.as_deref().unwrap_or("null") != "null"
            || !matches!(config.prefix_separator.as_deref().unwrap_or("."), "." | "_" | "__")
        {
            return Err(invalid("unsupported historical ASOF clock or missing-match policy"));
        }
        if let Some(partition) = &config.partition_by
            && partition.iter().any(|key| !matches!(key.as_str(), "symbol" | "timeframe"))
        {
            return Err(invalid("unsupported historical ASOF partition key"));
        }
        let mut primary = None;
        let mut context = Vec::new();
        let mut nodes = Vec::new();
        for edge in graph.incoming(node) {
            if edge["fromPath"] != "$" || !edge["when"].is_null() || !edge["toInputHandle"].is_null() {
                return Err(invalid("unsupported historical ASOF edge"));
            }
            let id = edge["fromNodeId"].as_str().expect("validated ASOF edge");
            if edge["toInputKey"] == "primary" && primary.is_none() {
                primary = Some(id);
                continue;
            }
            if edge["toInputKey"] != "contextFeatures" || graph.node_type(id) != "feature.indicator_pack"
                || graph.node(id)["enabled"] != true
            {
                return Err(invalid("historical ASOF context requires a native feature frame"));
            }
            let source = graph.sole_edge(id, "bars", "$.data.bars")?["fromNodeId"].as_str().expect("validated context edge");
            if graph.node_type(source) != "source.market_bars" || graph.node(source)["enabled"] != true
                || !graph.incoming(source).is_empty()
            {
                return Err(invalid("historical ASOF context requires independent market bars"));
            }
            let (symbol, timeframe) = source_identity(&graph.node(source)["config"])?;
            let features = Features::compile(&graph.node(id)["config"], timeframe_width(timeframe).expect("validated timeframe"))?
                .for_node(id);
            context.push(ContextDefinition { symbol, timeframe, features });
            nodes.extend([id, source]);
        }
        if context.is_empty() {
            return Err(invalid("historical ASOF join has no independent context"));
        }
        Ok((primary.ok_or_else(|| invalid("historical ASOF join has no primary input"))?, Self { config, context }, nodes))
    }

    pub(super) fn bind(self, primary: Source<'_>, names: &[String]) -> Result<(Vec<String>, Join<'a>)> {
        let outputs: Option<BTreeSet<_>> = self.config.output_features.as_ref().filter(|fields| !fields.is_empty())
            .map(|fields| fields.iter().map(|field| field.trim()).filter(|field| !field.is_empty()).collect());
        let keep = |field: &str| outputs.as_ref().is_none_or(|output| output.contains(field));
        let mut layout: Vec<_> = names.iter().enumerate().filter(|(_, name)| RAW_FIELDS.contains(&name.as_str()) || keep(name))
            .map(|(slot, name)| (name.clone(), Some(slot))).collect();
        let partition = self.config.partition_by.as_deref().filter(|keys| !keys.is_empty());
        let mut context = Vec::new();
        for ContextDefinition { symbol, timeframe, features } in self.context {
            let compatible = partition.map_or(symbol == primary.0, |fields| fields.iter().all(|field| match field.as_str() {
                "symbol" => symbol == primary.0,
                "timeframe" => timeframe == primary.1,
                _ => unreachable!("validated ASOF partition"),
            }));
            let separator = self.config.prefix_separator.as_deref().unwrap_or(".");
            let leading = self.config.prefix_leading.as_deref().unwrap_or_default();
            let mut columns = Vec::new();
            for (slot, name) in features.names.iter().enumerate() {
                if matches!(name.as_str(), "timestamp" | "is_closed" | "barIndex")
                    || partition.map_or(name == "symbol", |fields| fields.contains(name))
                {
                    continue;
                }
                let name = if self.config.prefix_by_timeframe.unwrap_or(true) {
                    format!("{leading}{timeframe}{separator}{name}")
                } else { name.clone() };
                if !keep(&name) { continue; }
                let target = if let Some(target) = layout.iter().position(|(field, _)| field == &name) {
                    if RAW_FIELDS.contains(&name.as_str()) {
                        return Err(invalid("historical ASOF context would replace a primary clock or bar field"));
                    }
                    target
                } else {
                    layout.push((name, None));
                    layout.len() - 1
                };
                columns.push((target, slot));
            }
            if compatible && !columns.is_empty() {
                context.push(Context { source: (symbol, timeframe), features, columns,
                    rows: Arc::from([]), next: 0, current: Vec::new() });
            }
        }
        for field in outputs.into_iter().flatten() {
            if !layout.iter().any(|(name, _)| name == field) {
                layout.push((field.to_owned(), None));
            }
        }
        let (names, projection) = layout.into_iter().unzip();
        Ok((names, Join { context, projection, exact: self.config.allow_exact_matches.unwrap_or(true) }))
    }
}

impl<'a> Join<'a> {
    pub(super) fn emit_computations(&self, capture: &mut super::report::Capture<'_>) -> Result<()> {
        for context in &self.context {
            context.features.emit_computations(capture)?;
        }
        Ok(())
    }

    pub(super) fn bind_cash(&mut self, calendar: Option<&super::cash_features::Calendar>) -> Result<()> {
        for context in &mut self.context {
            context.features.bind_cash(calendar)?;
        }
        Ok(())
    }

    pub(super) fn sources(&self) -> impl Iterator<Item = Source<'a>> + '_ {
        self.context.iter().map(|item| item.source)
    }

    pub(super) fn can_compact_prior_poc_source(&self, source: Source<'_>) -> bool {
        self.context.iter().filter(|item| item.source == source).all(|item| {
            let features = &item.features;
            features.indicators.is_empty()
                && features.formulas.is_empty()
                && item.columns.iter().all(|&(_, slot)| slot == RAW_FIELDS.len())
                && matches!(features.computations.as_slice(),
                    [super::Computation { kernel: super::FeatureComputation::Cash(kernel), condition: None }]
                    if kernel.is_prior_poc())
        })
    }

    pub(super) fn bind_source(&mut self, source: Source<'_>, rows: &Arc<[Bar]>) {
        for context in self.context.iter_mut().filter(|item| item.source == source) {
            context.features.initialize_indicators(rows);
            context.rows = Arc::clone(rows);
        }
    }

    pub(super) fn step(&mut self, input: &[ScalarValue], bar: Bar) -> Result<Vec<ScalarValue>> {
        let mut output: Vec<_> = self.projection.iter().map(|slot| slot.map_or(ScalarValue::Null, |slot| input[slot].clone())).collect();
        for context in &mut self.context {
            while let Some(&candidate) = context.rows.get(context.next) {
                if candidate.end > bar.end || !self.exact && candidate.end == bar.end {
                    break;
                }
                let clock = Clock::new(candidate, context.source.0, context.source.1)?;
                context.current = context.features.step(candidate, &clock, context.next)?;
                context.next += 1;
            }
            for &(target, slot) in &context.columns {
                // With an explicit projection, unmatched contexts leave a
                // primary value intact and only absent columns become null.
                if let Some(value) = context.current.get(slot) {
                    output[target] = value.clone();
                }
            }
        }
        Ok(output)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn bar(start: i64, width: i64, close: f64) -> Bar {
        Bar {
            start, end: start + width, open: close, high: close, low: close, close,
            volume: 1.0, ny_close_second: 36_000, source_flags: 0,
        }
    }

    #[test]
    fn compact_prior_poc_preserves_closed_asof_across_sessions_and_gaps() {
        let calendar = super::super::cash_features::Calendar::compile(vec![
            (120, 300), (600, 720), (900, 1080), (1320, 1500),
        ]).unwrap();
        // The second session is short. The third is missing an interior minute,
        // so the fourth must not carry the older session's POC forward.
        let rows: Arc<[_]> = [
            (0, 99.0), (60, 99.0), (120, 100.0), (180, 100.0), (240, 100.0),
            (300, 98.0), (360, 98.0), (600, 110.0), (660, 110.0), (720, 98.0), (780, 98.0),
            (900, 120.0), (1020, 120.0), (1080, 98.0), (1140, 98.0), (1320, 130.0),
        ].map(|(start, close)| bar(start, 60, close)).into();
        let compact = calendar.retain_prior_poc_bars(rows.iter().copied().map(Ok), 12).unwrap();
        assert_eq!(compact.len(), 12);
        assert!(calendar.retain_prior_poc_bars(rows.iter().copied().map(Ok), 11).is_err());
        let source = ("MNQ", "1m");
        let primary_names = RAW_FIELDS.map(str::to_owned);
        let bind = |outputs: &[&str], exact| {
            let inputs: serde_json::Map<_, _> = ["open", "high", "low", "close", "volume"].into_iter()
                .map(|key| (key.to_owned(), json!({"type":"series","ref":format!("bar.{key}")}))).collect();
            let features = Features::compile(&json!({"version":"indicator_pack.v3","computations":[{
                "id":"previous","kind":"indicator",
                "implementation":{"name":"us_cash_prior_session_poc","version":"1.0.0"},
                "inputs":inputs,"outputs":{"poc":"previous"},"parameters":{},"condition":{"type":"always"}
            }]}), 60).unwrap();
            let config = serde_json::from_value(json!({"version":"feature_asof_join.v1",
                "partitionBy":["symbol"],"allowExactMatches":exact,"outputFeatures":outputs})).unwrap();
            Definition { config, context: vec![ContextDefinition { symbol: source.0,
                timeframe: source.1, features }] }.bind(("MNQ", "5m"), &primary_names).unwrap()
        };
        assert!(!bind(&["1m.previous", "1m.close"], true).1.can_compact_prior_poc_source(source));
        for exact in [true, false] {
            let (names, mut full) = bind(&["1m.previous"], exact);
            let (_, mut reduced) = bind(&["1m.previous"], exact);
            assert!(reduced.can_compact_prior_poc_source(source));
            full.bind_cash(Some(&calendar)).unwrap();
            reduced.bind_cash(Some(&calendar)).unwrap();
            full.bind_source(source, &rows);
            reduced.bind_source(source, &compact);
            let slot = names.iter().position(|name| name == "1m.previous").unwrap();
            let input = vec![ScalarValue::Null; primary_names.len()];
            for close in (60..=1440).step_by(30) {
                let decision = bar(close - 60, 60, 100.0);
                let a = serde_json::to_value(&full.step(&input, decision).unwrap()[slot]).unwrap();
                let b = serde_json::to_value(&reduced.step(&input, decision).unwrap()[slot]).unwrap();
                assert_eq!(a, b, "decision closes at {close}, exact={exact}");
                match close {
                    690 => assert_eq!(b, json!(100.0)),
                    810 => assert!(b.is_null()),
                    990 => assert_eq!(b, json!(110.0)),
                    1410 => assert!(b.is_null()),
                    _ => {}
                }
            }
        }
    }

    #[test]
    fn independent_context_only_changes_after_a_permitted_close() {
        let frame = || {
            let features = Features::compile(&json!({"version":"indicator_pack.v2"}), 300).unwrap();
            ContextDefinition { symbol: "MES", timeframe: "5m", features }
        };
        let source = ("MES", "5m");
        let bars = Arc::from([bar(0, 300, 40.0), bar(900, 300, 60.0)]);
        for exact in [true, false] {
            let config = serde_json::from_value(json!({"version":"feature_asof_join.v1",
                "partitionBy":["timeframe"], "allowExactMatches":exact, "prefixLeading":"peer",
                "outputFeatures":["peer5m.close"]})).unwrap();
            let primary = RAW_FIELDS.map(str::to_owned);
            let (names, mut join) = Definition { config, context: vec![frame()] }.bind(("MNQ", "5m"), &primary).unwrap();
            join.bind_source(source, &bars);
            let feature = names.iter().position(|name| name == "peer5m.close").unwrap();
            let row = vec![ScalarValue::Null; primary.len()];
            let mut step = |end: i64| join.step(&row, bar(end - 60, 60, 100.0)).unwrap()[feature].clone();
            assert!(matches!(step(299), ScalarValue::Null));
            assert!(matches!((exact, step(300)), (true, ScalarValue::Number(40.0)) | (false, ScalarValue::Null)));
            assert!(matches!(step(301), ScalarValue::Number(40.0)));
            assert!(matches!(step(1150), ScalarValue::Number(40.0)));
            assert!(matches!(step(1201), ScalarValue::Number(60.0)));
        }
    }
}
