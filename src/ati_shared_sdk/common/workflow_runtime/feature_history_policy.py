"""History obligations are not source admission or coverage permission."""
from .computation_runtime_cache import compile_runtime_computation_plan, compile_runtime_state_machine_program

def workflow_requires_fixed_origin(workflow):
    for node in workflow.nodes:
        if not getattr(node, 'enabled', True): continue
        if node.type == 'feature.state_machine':
            p = compile_runtime_state_machine_program(node.config)
            if p.registered_program is not None or p.requires_unbounded_history or p.windows.requires_full_history:
                return True
        elif node.type in {'feature.indicator_pack','feature.computation_transform'}:
            p = compile_runtime_computation_plan(node.config)
            if any(c.kind == 'indicator' and c.kernel is not None and c.kernel.catalog_metadata().get('requiresFixedOrigin') is True for c in p.computations):
                return True
    return False
