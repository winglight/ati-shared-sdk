"""Explicit graph-exit ownership checks for new Strategy v3 definitions.

Historical definition reads and the EE evaluation kernel remain unchanged.
Adding an owner is a deliberate definition revision, never a runtime fallback.
"""
from collections.abc import Mapping
from copy import deepcopy


def _payload(workflow):
    return workflow.model_dump(mode='json', by_alias=True) if hasattr(workflow, 'model_dump') else workflow


def signal_exit_nodes(workflow):
    """Active DSL exits with a directed, enabled path to the selected output."""
    value = _payload(workflow)
    nodes = {n['nodeId']: n for n in value.get('nodes', []) if n.get('enabled', True)}
    reachable = {value.get('outputNodeId')} & nodes.keys()
    edges = value.get('edges', [])
    while True:
        parents = {e['fromNodeId'] for e in edges if e.get('toNodeId') in reachable and e.get('fromNodeId') in nodes}
        expanded = reachable | parents
        if expanded == reachable:
            break
        reachable = expanded
    result = []
    for node_id in sorted(reachable):
        node = nodes[node_id]
        if node.get('type') != 'decision.signal_rule_engine':
            continue
        config = node.get('config') or {}
        groups = [config, *(config.get('featureSets') or [])]
        if any(isinstance(rule, Mapping) and rule.get('enabled', True)
               for group in groups for rule in group.get('exitRules', [])):
            result.append(node_id)
    return result


def validate_signal_exit_ownership(workflow):
    """Reject silently ignored exit intent at save/generation admission only."""
    value = _payload(workflow)
    if value.get('specLayeringMode') != 'strategy_v3' or not signal_exit_nodes(value):
        return
    spec = (value.get('runtimeSpecs') or {}).get('eeSpec') or {}
    rules = spec.get('rules') or []
    for rule in rules:
        if (rule.get('enabled', True) and rule.get('layer') == 'state'
                and rule.get('semantic') == 'reverse_signal.reduce_then_close'
                and (rule.get('triggerParams') or {}).get('policy', 'reduce_then_close')
                    in {'reduce_then_close', 'close_only', 'close_immediately', 'reduce_only'}):
            return
    raise ValueError('signal_exit_owner_missing: connected exitRules require an enabled signal-consuming EE rule')


def with_close_only_signal_exit_owner(workflow, *, rule_id):
    """Return an explicit new draft candidate; change only one EE rule array.

    The caller must review and save with the native owner/configuration CAS.
    This helper never writes a plan, starts work or changes a frozen definition.
    """
    value = deepcopy(_payload(workflow))
    if value.get('specLayeringMode') != 'strategy_v3' or not signal_exit_nodes(value):
        raise ValueError('signal_exit_repair_requires_connected_strategy_v3_exits')
    spec = value.get('runtimeSpecs', {}).get('eeSpec', {})
    if spec.get('schemaVersion') != 'strategy-exit-lifecycle.v3' or not isinstance(spec.get('rules'), list):
        raise ValueError('signal_exit_repair_requires_explicit_exit_spec')
    if not isinstance(rule_id, str) or not rule_id.strip() or any(r.get('ruleId') == rule_id for r in spec['rules']):
        raise ValueError('signal_exit_repair_requires_unique_rule_id')
    if any(r.get('enabled', True) and r.get('semantic') == 'reverse_signal.reduce_then_close' for r in spec['rules']):
        raise ValueError('signal_exit_repair_existing_owner_requires_review')
    spec['rules'].append({'ruleId': rule_id, 'layer': 'state',
        'semantic': 'reverse_signal.reduce_then_close', 'enabled': True,
        'triggerParams': {'ownershipScope': 'any_route', 'policy': 'close_only'}})
    validate_signal_exit_ownership(value)
    return value
