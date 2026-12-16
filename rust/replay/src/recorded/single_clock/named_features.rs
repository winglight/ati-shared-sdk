use std::{collections::{BTreeMap, BTreeSet}, sync::Arc};

use serde_json::Value;

use crate::{Result, invalid, workflow::WorkflowGraph};

use super::{Bar, Clock, Features, Machines, RAW_FIELDS, ScalarValue, asof, row_merge, volume_profile};

enum Node<'a> {
    Indicators(Features),
    Profile(volume_profile::Profile<'a>),
    Merge(row_merge::Projection),
    Transform(usize, Features),
    Machine(usize, Machines),
}

struct Compiler<'a, 'graph> {
    graph: &'graph WorkflowGraph<'a>,
    source: &'a str,
    width: i64,
    slots: BTreeMap<&'a str, usize>,
    inputs: BTreeSet<&'a str>,
    layouts: Vec<Vec<String>>,
    nodes: Vec<Node<'a>>,
}

impl<'a> Compiler<'a, '_> {
    fn upstream(&self, id: &str, port: &str, path: &str) -> Result<&'a str> {
        let edge = self.graph.sole_edge(id, port, path)?;
        if !edge["toInputAlias"].is_null() {
            return Err(invalid("unexpected named historical feature input alias"));
        }
        self.graph.single_input(id, port)
    }

    fn node(&mut self, id: &'a str) -> Result<usize> {
        if let Some(&slot) = self.slots.get(id) {
            return Ok(slot);
        }
        let definition = self.graph.node(id);
        if definition["enabled"] != true {
            return Err(invalid("disabled node in named historical feature graph"));
        }
        let config = &definition["config"];
        let (layout, node) = match self.graph.node_type(id) {
            "feature.indicator_pack" => {
                if self.upstream(id, "bars", "$.data.bars")? != self.source {
                    return Err(invalid("named historical features require the primary bar source"));
                }
                let features = Features::compile(config, self.width)?.for_node(id);
                (features.names.clone(), Node::Indicators(features))
            }
            "feature.volume_profile" => {
                let (anchor, detail, profile) = volume_profile::Profile::compile(self.graph, id)?;
                if anchor != self.source {
                    return Err(invalid("named historical volume profile requires the primary bar source"));
                }
                self.inputs.extend(detail);
                let layout = RAW_FIELDS.into_iter().chain(profile.columns()).map(str::to_owned).collect();
                (layout, Node::Profile(profile))
            }
            "feature.row_merge" => {
                let (config, sources) = row_merge::Config::read(self.graph, id)?;
                let slots = sources.into_iter().map(|source| self.node(source)).collect::<Result<Vec<_>>>()?;
                let inputs = slots.into_iter().map(|slot| (slot, self.layouts[slot].as_slice())).collect::<Vec<_>>();
                let (layout, projection) = config.project(&inputs, false)?;
                (layout, Node::Merge(projection))
            }
            "feature.computation_transform" => {
                let slot = self.node(self.upstream(id, "features", "$")?)?;
                let features = Features::compile_computations(config, self.width, self.layouts[slot].clone(), true)?.for_node(id);
                (features.names.clone(), Node::Transform(slot, features))
            }
            "feature.state_machine" => {
                let slot = self.node(self.upstream(id, "features", "$")?)?;
                let mut layout = self.layouts[slot].clone();
                let machine = Machines::compile(id, config, &layout)?;
                if machine.position_context {
                    return Err(invalid("named historical features do not support execution position context"));
                }
                machine.extend_output_fields(&mut layout);
                (layout, Node::Machine(slot, machine))
            }
            _ => return Err(invalid(format!("unsupported named historical feature node {}", self.graph.node_type(id)))),
        };
        let slot = self.layouts.len();
        self.slots.insert(id, slot);
        self.layouts.push(layout);
        self.nodes.push(node);
        Ok(slot)
    }
}

pub(super) struct NamedFeatures<'a> {
    nodes: Vec<Node<'a>>,
    layouts: Vec<Vec<String>>,
    outputs: Vec<(&'a str, usize)>,
}

impl<'a> NamedFeatures<'a> {
    pub(super) fn compile(
        graph: &WorkflowGraph<'a>, source: &'a str, width: i64, anchor: &'a str, anchor_layout: &[String],
        outputs: impl Iterator<Item = (&'a str, &'a str)>,
    ) -> Result<(Self, BTreeSet<&'a str>)> {
        let mut compiler = Compiler {
            graph, source, width, slots: BTreeMap::from([(anchor, 0)]), inputs: BTreeSet::new(),
            layouts: vec![anchor_layout.to_vec()], nodes: Vec::new(),
        };
        let outputs = outputs.map(|(alias, id)| Ok((alias, compiler.node(id)?))).collect::<Result<Vec<_>>>()?;
        compiler.inputs.extend(compiler.slots.into_keys().filter(|&id| id != anchor));
        Ok((Self { nodes: compiler.nodes, layouts: compiler.layouts, outputs }, compiler.inputs))
    }

    pub(super) fn outputs(&self) -> impl Iterator<Item = (&'a str, &[String])> {
        self.outputs.iter().map(|&(alias, slot)| (alias, self.layouts[slot].as_slice()))
    }

    pub(super) fn sources(&self) -> impl Iterator<Item = asof::Source<'a>> + '_ {
        self.nodes.iter().filter_map(|node| match node {
            Node::Profile(profile) => profile.source(),
            _ => None,
        })
    }

    pub(super) fn bind_source(&mut self, source: asof::Source<'_>, rows: &Arc<[Bar]>) {
        for node in &mut self.nodes {
            if let Node::Profile(profile) = node {
                profile.bind_source(source, rows);
            }
        }
    }

    pub(super) fn has_machines(&self) -> bool {
        self.nodes.iter().any(|node| matches!(node, Node::Machine(..)))
    }

    fn computations_mut(&mut self) -> impl Iterator<Item = &mut Features> {
        self.nodes.iter_mut().filter_map(|node| match node {
            Node::Indicators(features) | Node::Transform(_, features) => Some(features),
            _ => None,
        })
    }

    pub(super) fn bind_cash(&mut self, calendar: Option<&super::cash_features::Calendar>) -> Result<()> {
        for features in self.computations_mut() {
            features.bind_cash(calendar)?;
        }
        Ok(())
    }

    pub(super) fn directional_kernels(&mut self) -> impl Iterator<Item = &mut super::technical::DirectionalMovement> {
        self.computations_mut().flat_map(Features::directional_kernels)
    }

    pub(super) fn emit_computations(&self, capture: &mut super::report::Capture<'_>) -> Result<()> {
        for node in &self.nodes {
            if let Node::Indicators(features) | Node::Transform(_, features) = node {
                features.emit_computations(capture)?;
            }
        }
        Ok(())
    }

    pub(super) fn append_rows(
        &mut self, anchor: Vec<ScalarValue>, bar: Bar, clock: &Clock<'_>, index: usize,
        trace: bool, transitions: &mut Vec<Value>,
    ) -> Result<Vec<ScalarValue>> {
        let mut rows = Vec::with_capacity(self.nodes.len() + 1);
        rows.push(anchor);
        for node in &mut self.nodes {
            let row = match node {
                Node::Indicators(features) => features.step(bar, clock, index)?,
                Node::Profile(profile) => {
                    let mut row = rows[0][..RAW_FIELDS.len()].to_vec();
                    profile.step(&mut row, bar, clock)?;
                    row
                }
                Node::Merge(projection) => projection.apply(&rows),
                Node::Transform(slot, features) => features.compute(bar, rows[*slot].clone())?,
                Node::Machine(slot, machine) => {
                    let mut row = rows[*slot].clone();
                    transitions.extend(machine.step(&mut row, bar, clock, index, None, trace)?);
                    row
                }
            };
            rows.push(row);
        }
        let mut result = std::mem::take(&mut rows[0]);
        for &(_, slot) in &self.outputs {
            result.extend_from_slice(&rows[slot]);
        }
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn workflow() -> Value {
        let market = |id, timeframe| json!({"nodeId":id,"type":"source.market_bars","enabled":true,
            "config":{"symbol":"MNQ","timeframe":timeframe}});
        let edge = |from, to, port, path, alias| json!({"fromNodeId":from,"toNodeId":to,
            "toInputKey":port,"fromPath":path,"toInputAlias":alias});
        let merge = |id| json!({"nodeId":id,"type":"feature.row_merge","enabled":true,"config":{
            "version":"row_merge.v1","primaryInputAlias":"base","inputs":[
                {"inputAlias":"base","select":[{"field":"close"}]},
                {"inputAlias":"profile","select":[{"field":"profileObservationCount"},{"field":"poc"}]}]}});
        json!({"outputNodeId":"out","executionProfile":{"timezone":"America/New_York"},"nodes":[
            market("main", "5m"), market("detail", "1m"),
            {"nodeId":"base","enabled":true,"type":"feature.indicator_pack","config":{"version":"indicator_pack.v2"}},
            {"nodeId":"profile","enabled":true,"type":"feature.volume_profile","config":{
                "version":"volume_profile.v1","distributionInputMode":"distribution_bars",
                "priceBinning":{"mode":"ticks","tickSizeDecimal":"0.25","ticksPerBin":1,"alignment":"instrument_tick_grid",
                    "levelPriceConvention":"bin_center","offGridPricePolicy":"error"},
                "window":{"type":"rolling_bars","bars":2,"minimumPeriods":1,"includeCurrentAnchorBar":true},
                "allocation":{"mode":"close","coveragePolicy":"require_complete","minimumCoverageRatio":1.0,"volumeReconciliationTolerancePct":0},
                "valueArea":{"enabled":true,"percentage":0.65,"method":"contiguous_from_poc",
                    "pocTieBreak":"closest_to_weighted_mean_then_lower","expansionTieBreak":"include_both"},
                "outputs":["poc"],"artifactPolicy":{"mode":"none"}}},
            merge("left"), merge("right"),
            {"nodeId":"decide","enabled":true,"type":"decision.signal_rule_engine","config":{
                "version":"signal_rule_engine.dsl.v3","direction":"long_only","anchorInput":"base","featureSets":[
                    {"inputAlias":"base","entryCombine":"all","entryRules":[]},
                    {"inputAlias":"left","entryCombine":"all","entryRules":[]},
                    {"inputAlias":"right","entryCombine":"all","entryRules":[]}]}},
            {"nodeId":"out","enabled":true,"type":"execution.trade_signal_batch","config":{}}],"edges":[
                edge("main","base","bars","$.data.bars",None), edge("main","profile","anchorBars","$.data.bars",None),
                edge("detail","profile","distributionBars","$.data.bars",None),
                edge("base","left","features","$",Some("base")), edge("profile","left","features","$",Some("profile")),
                edge("base","right","features","$",Some("base")), edge("profile","right","features","$",Some("profile")),
                edge("base","decide","features","$",Some("base")), edge("left","decide","features","$",Some("left")),
                edge("right","decide","features","$",Some("right")), edge("decide","out","decision","$",None)]})
    }

    fn bar(start: i64, width: i64, close: f64, volume: f64) -> Bar {
        Bar { start, end: start + width, open: close, high: close, low: close, close, volume,
            ny_close_second: 0, source_flags: super::super::CLOSED }
    }

    #[test]
    fn named_branches_share_the_closed_distribution_without_replacing_the_decision_clock() {
        let workflow = workflow();
        let mut program = super::super::compile(&workflow).unwrap();
        assert_eq!(program.source(), ("MNQ", "5m"));
        assert_eq!(program.context_sources(), BTreeSet::from([("MNQ", "1m")]));
        assert_eq!(program.context_end(("MNQ", "1m"), 0), 240);
        let detail: Arc<[Bar]> = (0..10).map(|i| bar(i * 60, 60, if i < 5 {100.0} else {105.0}, 2.0))
            .collect::<Vec<_>>().into();
        program.bind_context(("MNQ", "1m"), &detail);
        assert_eq!(program.named_features.as_ref().unwrap().nodes.iter().filter(|node| matches!(node, Node::Profile(_))).count(), 1);
        let anchor = bar(0, 300, 100.0, 10.0);
        let clock = Clock::new(anchor, "MNQ", "5m").unwrap();
        let (values, _) = program.features_at(anchor, &clock, 0, None, None, false).unwrap();
        for alias in ["left", "right"] {
            for (field, expected) in [("poc", 100.0), ("profileObservationCount", 1.0)] {
                let name = format!("{alias}.{field}");
                let slot = program.names.iter().position(|candidate| *candidate == name).unwrap();
                assert_eq!(super::super::numeric(&values[slot]), Some(expected));
            }
        }
        let mut incomplete = super::super::compile(&workflow).unwrap();
        let gapped = detail[1..].iter().copied().filter(|bar| bar.start != 360).collect::<Vec<_>>().into();
        incomplete.bind_context(("MNQ", "1m"), &gapped);
        let anchor = bar(300, 300, 105.0, 10.0);
        let clock = Clock::new(anchor, "MNQ", "5m").unwrap();
        assert!(incomplete.features_at(anchor, &clock, 0, None, None, false).is_err_and(|error|
            error.to_string() == "volume_profile_distribution_incomplete"));
    }

    #[test]
    fn named_profile_requires_all_trades_on_the_certified_sparse_clock() {
        use super::super::super::DATABENTO_TRADE_BARS;

        let workflow = workflow();
        let observed = |start, width, price, volume| Bar {
            source_flags: super::super::CLOSED | DATABENTO_TRADE_BARS,
            ..bar(start, width, price, volume)
        };
        let detail = [observed(0, 60, 100.0, 1.0), observed(420, 60, 105.0, 2.0)];
        let anchor = observed(300, 300, 105.0, 2.0);
        for (candidate, minute, complete) in [
            (anchor, detail[1], true),
            (Bar { source_flags: super::super::CLOSED, ..anchor }, detail[1], false),
            (anchor, Bar { source_flags: super::super::CLOSED, ..detail[1] }, false),
            (Bar { volume: 3.0, ..anchor }, detail[1], false),
            (Bar { high: 105.25, ..anchor }, detail[1], false),
        ] {
            let mut program = super::super::compile(&workflow).unwrap();
            let rows = Arc::from([detail[0], minute]);
            program.bind_context(("MNQ", "1m"), &rows);
            let clock = Clock::new(candidate, "MNQ", "5m").unwrap();
            let result = program.features_at(candidate, &clock, 0, None, None, false);
            if complete {
                let (values, _) = result.unwrap();
                let poc = program.names.iter().position(|name| name == "left.poc").unwrap();
                assert_eq!(super::super::numeric(&values[poc]), Some(105.0));
            } else {
                assert!(result.is_err_and(|error| error.to_string() == "volume_profile_distribution_incomplete"));
            }
        }
    }
}
