//! Dependency and input-port validation shared by historical workflow compilers.

use std::collections::{BTreeMap, VecDeque};

use serde_json::Value;

use crate::{Result, invalid};

pub(crate) struct WorkflowGraph<'a> {
    nodes: BTreeMap<&'a str, &'a Value>,
    inputs: BTreeMap<&'a str, Vec<&'a Value>>,
    output: &'a str,
}

impl<'a> WorkflowGraph<'a> {
    pub(crate) fn compile(workflow: &'a Value) -> Result<Self> {
        let nodes = workflow["nodes"].as_array().ok_or_else(|| invalid("historical workflow has no nodes"))?;
        let edges = workflow["edges"].as_array().ok_or_else(|| invalid("historical workflow has no edges"))?;
        let output = field(workflow, "outputNodeId")?;
        let mut by_id = BTreeMap::new();
        let mut inputs: BTreeMap<_, Vec<_>> = BTreeMap::new();
        let mut consumers: BTreeMap<_, Vec<_>> = BTreeMap::new();
        for node in nodes {
            let id = field(node, "nodeId")?;
            field(node, "type")?;
            if by_id.insert(id, node).is_some() {
                return Err(invalid(format!("historical workflow has duplicate node {id}")));
            }
            inputs.insert(id, Vec::new());
            consumers.insert(id, Vec::new());
        }
        if !by_id.contains_key(output) {
            return Err(invalid("historical workflow output node is missing"));
        }
        for edge in edges {
            let from = field(edge, "fromNodeId")?;
            let to = field(edge, "toNodeId")?;
            field(edge, "toInputKey")?;
            consumers.get_mut(from).ok_or_else(|| invalid(format!("unknown workflow source node {from}")))?
                .push(to);
            inputs.get_mut(to).ok_or_else(|| invalid(format!("unknown workflow destination node {to}")))?
                .push(edge);
        }
        let mut remaining: BTreeMap<_, _> =
            inputs.iter().map(|(&id, edges)| (id, edges.len())).collect();
        let mut pending: VecDeque<_> =
            remaining.iter().filter_map(|(&id, &count)| (count == 0).then_some(id)).collect();
        let mut visited = 0;
        while let Some(node) = pending.pop_front() {
            visited += 1;
            for destination in &consumers[node] {
                let count = remaining.get_mut(destination).expect("indexed destination");
                *count -= 1;
                if *count == 0 {
                    pending.push_back(destination);
                }
            }
        }
        if visited != by_id.len() {
            return Err(invalid("historical workflow dependencies contain a cycle"));
        }
        Ok(Self { nodes: by_id, inputs, output })
    }

    pub(crate) fn output(&self) -> &'a str {
        self.output
    }

    pub(crate) fn node_type(&self, id: &str) -> &'a str {
        self.nodes[id]["type"].as_str().expect("validated node type")
    }

    pub(crate) fn node(&self, id: &str) -> &'a Value {
        self.nodes[id]
    }

    pub(crate) fn incoming(&self, id: &str) -> &[&'a Value] {
        &self.inputs[id]
    }

    pub(crate) fn sole_edge(&self, node: &str, port: &str, path: &str) -> Result<&'a Value> {
        let edges = &self.inputs[node];
        let [edge] = edges.as_slice() else {
            return Err(invalid(format!("expected one incoming edge for {node}")));
        };
        if edge["toInputKey"] != port || edge["fromPath"] != path || !edge["when"].is_null()
            || !edge["toInputHandle"].is_null()
        {
            return Err(invalid(format!("unsupported historical workflow edge for {node}.{port}")));
        }
        Ok(edge)
    }

    pub(crate) fn single_input(&self, node: &str, port: &str) -> Result<&'a str> {
        let mut matches = self.inputs[node].iter().filter(|edge| edge["toInputKey"] == port);
        let Some(edge) = matches.next() else {
            return Err(invalid(format!("missing historical workflow input {node}.{port}")));
        };
        if matches.next().is_some() {
            return Err(invalid(format!("ambiguous historical workflow input {node}.{port}")));
        }
        field(edge, "fromNodeId")
    }
}

fn field<'a>(object: &'a Value, field: &str) -> Result<&'a str> {
    object[field].as_str().filter(|value| !value.trim().is_empty())
        .ok_or_else(|| invalid(format!("invalid historical workflow field {field}")))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn graph_resolves_inputs_by_port_independent_of_node_order() {
        let graph = json!({
            "nodes": [
                {"nodeId":"decision", "type":"decision.signal_rule_engine"},
                {"nodeId":"source", "type":"source.market_bars"},
            ],
            "edges": [{"fromNodeId":"source", "toNodeId":"decision", "toInputKey":"features"}],
            "outputNodeId":"decision",
        });
        let compiled = WorkflowGraph::compile(&graph).unwrap();
        assert_eq!(compiled.output(), "decision");
        assert_eq!(compiled.single_input("decision", "features").unwrap(), "source");
        assert_eq!(compiled.node_type("source"), "source.market_bars");
    }

    #[test]
    fn graph_rejects_cycles_before_execution() {
        let graph = json!({
            "nodes":[{"nodeId":"a", "type":"feature.computation_transform"}],
            "edges":[{"fromNodeId":"a", "toNodeId":"a", "toInputKey":"features"}],
            "outputNodeId":"a",
        });
        assert!(WorkflowGraph::compile(&graph).is_err());
    }
}
