"""Schema-only null warmup for an actual not-yet-closed subscription.

No source bar, price, timestamp, availability or checkpoint is manufactured.
Only declared field names and the workflow's existing source timeframe travel
through an empty frame so ASOF can preserve its null/missing-match semantics.
"""
from collections.abc import Mapping


def empty_computation_frame(node, context, compiled, upstream=None, *, base_fields=True):
    from .workflow_replay_plan import compile_workflow_replay_plan
    plan = compile_workflow_replay_plan(context.workflow)
    clock = next((c.clock_source for c in plan.nodes if c.node_id == node.node_id), None)
    source = next((n for n in context.workflow.nodes if n.node_id == clock), None)
    timeframe = source.config.get('timeframe') if source is not None else None
    prior = upstream.get('meta', {}).get('emptyContextSchema', {}) if isinstance(upstream, Mapping) else {}
    fields = set(prior.get('fields', ())) | set(compiled.output_aliases)
    if base_fields:
        fields.update(('symbol','timestamp','end','is_closed','open','high','low','close','volume','time','start','eventTime',
                       'availableAt','timeframe','barIndex'))
    return {'type':'feature_set', 'data':{'latest':{},'rows':0,'featureRows':[]},
            'meta':{'featureNames':sorted(fields),
                    'emptyContextSchema':{'timeframe':timeframe,'fields':sorted(fields)}},
            'trace':{'reasons':['awaiting_first_closed_source_bar']},
            'artifacts':{'bars':[]},'stats':{'rows':0}}


def join_empty_contexts(join, primary_rows, context_rows, *, frames, **kwargs):
    schemas = []
    for rows, frame in zip(context_rows, frames):
        meta = (frame.get('meta') or {}) if isinstance(frame, Mapping) else {}
        schemas.append(meta.get('declaredContextSchema') or (meta.get('emptyContextSchema') if not rows else None))
    result = join(primary_rows, context_rows, context_field_schemas=schemas, **kwargs)
    config = kwargs['config']
    selected = config.get('outputFeatures') or None
    excluded = set(config.get('partitionBy') or ['symbol']) | {
        config.get('rightTime') or 'end','timestamp','end','is_closed','isClosed'}
    for rows, frame in zip(context_rows, frames):
        if not isinstance(frame, Mapping):
            continue
        meta = frame.get('meta') or {}
        schema = meta.get('declaredContextSchema') or (meta.get('emptyContextSchema') if not rows else None)
        if not isinstance(schema, Mapping) or not schema.get('timeframe'):
            continue
        prefix = (str(config.get('prefixLeading') or '') + str(schema['timeframe']) +
                  str(config.get('prefixSeparator') or '.')) if config.get('prefixByTimeframe', True) else ''
        for row in result:
            for field in schema['fields']:
                key = prefix + field
                if field not in excluded and (selected is None or key in selected):
                    row.setdefault(key, None)
    return result


def propagate_empty_context_schema(output, inputs):
    """Transport schema provenance only; never alter a feature row or value."""
    if not isinstance(output, Mapping) or output.get('type') != 'feature_set':
        return output
    def has_empty(value):
        if not isinstance(value, Mapping):
            return False
        if value.get('type') == 'feature_set':
            meta = value.get('meta') or {}
            return ('emptyContextSchema' in meta or 'declaredContextSchema' in meta
                    or bool(meta.get('emptyContextProvenance')))
        return any(has_empty(item) for item in value.values() if isinstance(item, Mapping))
    if has_empty(inputs):
        return {**output, 'meta': {**(output.get('meta') or {}), 'emptyContextProvenance': True}}
    return output


def declared_trace_fields(workflow):
    """Compile declared names without inspecting any source row or value."""
    from .computation_runtime_cache import compile_runtime_computation_plan
    from ..strategy_semantics.state_machine import compile_state_machine_config
    from .row_merge import compile_row_merge_config
    from .workflow_replay_plan import compile_workflow_replay_plan
    clocks={c.node_id:c.clock_source for c in compile_workflow_replay_plan(workflow).nodes}
    nodes={n.node_id:n for n in workflow.nodes}; result={}
    base={'symbol','timestamp','timeframe','open','high','low','close','volume','start','end',
          'eventTime','availableAt','is_closed','time','barIndex'}
    def fields(key):
        if key in result:return result[key]
        node=nodes[key];links=[e for e in workflow.edges if e.to_node_id==key]
        incoming=set().union(*(fields(e.from_node_id) for e in links)) if links else set()
        if node.type in {'source.market_bars','input.market_bars'}:value=set(base)
        elif node.type in {'feature.indicator_pack','feature.computation_transform'}:
            value=incoming | set(compile_runtime_computation_plan(node.config).output_aliases)
        elif node.type=='feature.state_machine':
            p=compile_state_machine_config(node.config)
            value=incoming | set(p.registered_program.outputs.values() if p.registered_program else p.exports)
        elif node.type=='feature.row_merge':
            p=compile_row_merge_config(node.config)
            value=set(p.join_keys)|{f.target for i in p.inputs for f in i.fields}
        elif node.type=='feature.asof_join':
            primary=next(e.from_node_id for e in links if e.to_input_key=='primary')
            value=set(fields(primary))
            excluded=set(node.config.get('partitionBy') or ['symbol'])|{'timestamp','end','is_closed','isClosed',node.config.get('rightTime') or 'end'}
            for edge in links:
                if edge.to_input_key!='contextFeatures':continue
                source=nodes[clocks[edge.from_node_id]]
                prefix=(str(node.config.get('prefixLeading') or '')+str(source.config['timeframe'])+
                        str(node.config.get('prefixSeparator') or '.')) if node.config.get('prefixByTimeframe',True) else ''
                value|={prefix+f for f in fields(edge.from_node_id)-excluded}
        else:value=incoming
        result[key]=value;return value
    for key in nodes:fields(key)
    return result


def decorate_declared_context(output, node, inputs, context):
    if not isinstance(output, Mapping) or output.get('type')!='feature_set':return output
    from .workflow_replay_plan import compile_workflow_replay_plan
    sources=context.variables.get('__emptyContextWarmupSources__') or ()
    if sources:
        plan=getattr(context, '_empty_context_plan', None)
        if plan is None:
            plan=compile_workflow_replay_plan(context.workflow)
            context._empty_context_plan=plan
        clock=next((c.clock_source for c in plan.nodes if c.node_id==node.node_id),None)
        if clock in sources:
            schemas=getattr(context, '_empty_context_fields', None)
            if schemas is None:
                schemas=declared_trace_fields(context.workflow)
                context._empty_context_fields=schemas
            source=next(n for n in context.workflow.nodes if n.node_id==clock)
            output={**output,'meta':{**output.get('meta',{}),'declaredContextSchema':{
                'fields':sorted(schemas[node.node_id]),'timeframe':source.config['timeframe']}}}
    output=propagate_empty_context_schema(output, inputs)
    if (output.get('meta') or {}).get('emptyContextProvenance'):
        schemas=getattr(context, '_empty_context_fields', None)
        if schemas is None:
            schemas=declared_trace_fields(context.workflow)
            context._empty_context_fields=schemas
        links=[e for e in context.workflow.edges if e.to_node_id==node.node_id]
        inherited=set().union(*(schemas[e.from_node_id] for e in links)) if links else set()
        output={**output,'meta':{**output['meta'],'declaredTraceSchema':{
            'featureNames':sorted(schemas[node.node_id]),'preservedInputFields':sorted(inherited)}}}
    return output
