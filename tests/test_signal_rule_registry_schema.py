"""The public engine registry must expose the executable rule grammar."""
from copy import deepcopy

from ati_shared_sdk.common.workflow_runtime.builtin_nodes import DecisionSignalRuleEngineNode
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


def test_engine_publishes_canonical_signal_rule_definition_without_mutating_it():
    canonical = deepcopy(DecisionSignalRuleEngineNode.DEFINITION.config_schema)
    engine = StrategyStudioWorkflowEngine()
    item = engine.get_node_definition("decision.signal_rule_engine")
    assert item.config_schema == canonical
    listed = next(node for node in engine.list_node_definitions()
                  if node.node_type == "decision.signal_rule_engine")
    assert listed.config_schema == canonical
    item.config_schema["properties"]["entryRules"]["items"]["required"].clear()
    assert engine.get_node_definition(item.node_type).config_schema == canonical
    assert DecisionSignalRuleEngineNode.DEFINITION.config_schema == canonical
