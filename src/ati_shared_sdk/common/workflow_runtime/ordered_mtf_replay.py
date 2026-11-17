"""Bounded feature pages for capability-checked ordered dependency graphs.

Existing computation/state-machine owners implement all state transitions.
This adapter only schedules their inputs; it never truncates an unconsumed bar.
"""
from collections.abc import Mapping
from bisect import bisect_left, bisect_right
from copy import deepcopy
from ..strategy_semantics.feature_frame import parse_utc_timestamp

def _source_stamp(row):
    return parse_utc_timestamp(row['timestamp'],path='source.timestamp')

def _source_rows_ordered(values):
    # Preserve parsing/error precedence across the entire source, without
    # retaining a datetime list plus sorted/deduplicated copies of its history.
    previous=None;ordered=True
    for row in values:
        clock=_source_stamp(row)
        if previous is not None and clock<=previous:ordered=False
        previous=clock
    return ordered

def _requested_clocks_present(values,requested):
    # Both sides are already strictly ordered. Visit each source row at most
    # once instead of allocating a second all-history datetime set.
    source=iter(values);clock=None
    for wanted in requested:
        while clock is None or clock<wanted:
            try:clock=_source_stamp(next(source))
            except StopIteration:return False
        if clock!=wanted:return False
    return True

def supports_ordered_mtf_feature_replay(workflow):
    # Compatibility entry point. Eligibility is compiled per node/clock, not
    # selected by a named strategy, source count, or join count.
    from .workflow_replay_plan import compile_workflow_replay_plan
    plan=compile_workflow_replay_plan(workflow)
    return plan.pageable and plan.signal_output_supported

async def run_ordered_page(owner,engine,workflow,*,inputs,variables,run_options):
    """Run one bounded page; outer FeatureCheckpointReplay stages the transaction."""
    options={**run_options,'compact_internal_replay':False}
    trace_sink=options.pop('feature_trace_page_sink',None)
    result=await engine.run(workflow,inputs=inputs,variables={**variables,
        '__statefulIncrementalReplay__':owner.last_primary_time is not None, '__orderedMtfCheckpointReplay__':True,
        'stateMachineCheckpoints':owner.checkpoints,
        'stateMachinePreviousRows':owner.previous_rows},**options)
    if result.status!='completed':return result
    for node in result.node_runs:
        if (node.node_type=='feature.state_machine' and node.output is not None
                and node.output.get('data',{}).get('featureRows')):
            owner.checkpoints[node.node_id]=deepcopy(node.output['artifacts']['stateMachineCheckpoints'])
            owner.previous_rows[node.node_id]=deepcopy(node.output['data']['latest'])
    if trace_sink is not None:
        trace_sink.append_result_page(result)
    # Diagnostics from completed pages are not persistent continuation state.
    if run_options.get('compact_internal_replay'):
        for node in result.node_runs:node.inputs={};node.output=None
    return result

async def _run_ordered_signal_pages(owner,engine,workflow,*,inputs,variables,primary_bars,
                                   source_identity,page_size,run_options):
    import copy
    from .runtime_container_copy import _copy_runtime_containers
    from .workflow_engine import _extract_signal_rows
    if type(page_size) is not int or not 1<=page_size<=4096:raise ValueError('ordered_page_size_invalid')
    if run_options.get('feature_trace_page_sink') is not None:
        # Evidence canonicalization makes additional page-local containers.
        # A shared conservative quantum bounds that peak for every consumer.
        page_size=min(page_size,512)
    computations=run_options.get('computation_replay_states')
    if computations is None:raise ValueError('ordered_pages_require_computation_checkpoints')
    sources=[n for n in workflow.nodes if n.type in {'source.market_bars','input.market_bars'}]
    from .workflow_replay_plan import compile_workflow_replay_plan
    plan=compile_workflow_replay_plan(workflow)
    if not (plan.pageable and plan.signal_output_supported):raise ValueError('workflow_replay_capability_unavailable: '+repr(plan.issues))
    primary=next(n for n in sources if n.node_id==plan.primary_source)
    stamp=_source_stamp
    def bar_end(row,node):
        # Same native timestamp=open fallback as _base_feature_rows. No guessed
        # exchange calendar or substitution of a closed HTF clock for primary.
        if row.get('end') is not None:return parse_utc_timestamp(row['end'],path='source.end')
        from datetime import timedelta
        from .computation_executor import _interval_seconds
        return stamp(row)+timedelta(seconds=_interval_seconds(str(row.get('timeframe') or row.get('interval') or node.config['timeframe'])))
    rows={}
    for n in sources:
        payload=inputs.get(n.node_id) or (inputs.get('bars') if n==primary else None)
        values=payload.get('bars') if isinstance(payload,Mapping) else payload
        if not isinstance(values,list) or (n==primary and not values):raise ValueError('ordered_page_source_missing')
        if not _source_rows_ordered(values):raise ValueError('ordered_page_source_order_invalid')
        last=owner.last_outputs.get(n.node_id,{}).get('sourceRow')
        if last is not None:
            # bisect's key reads only logarithmically many existing rows.
            # The source order proof above makes a parallel clock array redundant.
            last_clock=stamp(last)
            position=bisect_left(values,last_clock,key=stamp)
            if position<len(values) and stamp(values[position])==last_clock and values[position]!=last:
                raise ValueError('ordered_source_revision_requires_replay')
        rows[n.node_id]=values
    # Reuse caller-owned score rows instead of allocating all-history clock
    # lists/sets. One-shot iterables retain compatibility via a reference list.
    if not isinstance(primary_bars,(list,tuple)):primary_bars=list(primary_bars)
    if not _source_rows_ordered(primary_bars):raise ValueError('ordered_page_primary_order_invalid')
    if not primary_bars or not _requested_clocks_present(rows[primary.node_id],(stamp(r) for r in primary_bars)):
        raise ValueError('ordered_page_primary_mismatch')
    if owner.last_primary_time is not None and stamp(primary_bars[0])<=owner.last_primary_time:
        raise ValueError('simulation_feature_checkpoint_page_order_invalid')
    last_requested=stamp(primary_bars[-1])
    primary_values=rows[primary.node_id]
    first_index=(0 if owner.last_primary_time is None else
                 bisect_right(primary_values,owner.last_primary_time,key=stamp))
    end_index=bisect_right(primary_values,last_requested,key=stamp)
    if first_index>=end_index:raise ValueError('ordered_page_not_advanced')
    def requested(clock):
        index=bisect_left(primary_bars,clock,key=stamp)
        return index<len(primary_bars) and stamp(primary_bars[index])==clock
    staged=copy.copy(owner)
    for key in ('checkpoints','previous_rows','last_outputs'):
        setattr(staged,key,_copy_runtime_containers(getattr(owner,key)))
    options={**run_options,'computation_replay_states':_copy_runtime_containers(computations)}
    if owner.last_primary_time is None:
        initial_cutoff=bar_end(primary_values[first_index],primary)
        for source in sources:
            if source!=primary and (not rows[source.node_id] or bar_end(rows[source.node_id][0],source)>=initial_cutoff):
                staged.last_outputs.setdefault(source.node_id,{})['emptyStartSchema']=True
    schema_sources=[key for key,value in staged.last_outputs.items() if value.get('emptyStartSchema')]
    variables={**variables,'__emptyContextWarmupSources__':schema_sources}
    signals=[]
    cursors={n.node_id:0 for n in sources}
    for offset in range(first_index,end_index,page_size):
        page=primary_values[offset:min(offset+page_size,end_index)]
        cutoff=bar_end(page[-1],primary)
        page_inputs={**inputs,'bars':page,'bar':page[-1]}
        for n in sources:
            if n==primary:selected=page
            else:
                values=rows[n.node_id];start=cursors[n.node_id]
                last=staged.last_outputs.get(n.node_id,{}).get('sourceRow')
                while start<len(values) and last is not None and stamp(values[start])<=stamp(last):start+=1
                end=start
                while end<len(values) and bar_end(values[end],n)<=cutoff:end+=1
                selected=values[start:end]
                if last is not None:selected=[last,*selected]
                # Before its first closed bar a real subscription is empty.
                # Source/indicator/ASOF already support this null-warmup path;
                # never execute a future seed or commit its source cursor.
                cursors[n.node_id]=end
            if selected:
                staged.last_outputs[n.node_id]={**staged.last_outputs.get(n.node_id,{}),'sourceRow':deepcopy(selected[-1])}
            original=inputs.get(n.node_id)
            page_inputs[n.node_id]={**(original if isinstance(original,Mapping) else {}),'bars':selected}
        result=await staged.run(engine,workflow,inputs=page_inputs,variables=variables,
                               primary_bars=page,source_identity=source_identity,**options)
        if result.status!='completed':return result
        # Carried feature context can emit an otherwise valid signal again.
        # Keep all candidates for newly owned bars, not earlier page clocks.
        page_clocks={stamp(row) for row in page}
        for signal in _extract_signal_rows(result.output):
            clock=stamp(signal)
            if clock in page_clocks and requested(clock):signals.append(signal)
    result.output={**result.output,'signals':signals,'runtimeSignals':[],'latestSignal':None,
        'data':{**result.output.get('data',{}),'signals':signals,'runtimeSignals':[],'latestSignal':None},
        'meta':{**result.output.get('meta',{}),'count':len(signals)},
        'stats':{**result.output.get('stats',{}),'signals':len(signals)},
        'summary':{**result.output.get('summary',{}),'signals':len(signals)}}
    sink=run_options.get('feature_trace_page_sink')
    if sink is not None:sink.commit()
    for key in ('checkpoints','previous_rows','last_outputs','owner','last_primary_time'):
        setattr(owner,key,getattr(staged,key))
    computations.clear();computations.update(options['computation_replay_states'])
    return result


async def run_ordered_signal_pages(owner,engine,workflow,*,inputs,variables,primary_bars,
                                   source_identity,page_size,run_options):
    """State and trace pages share the existing replay transaction boundary."""
    sink=run_options.get('feature_trace_page_sink')
    if sink is not None:
        if any(not callable(getattr(sink,name,None)) for name in ('begin','append_result_page','commit','abort')):
            raise ValueError('feature_trace_page_sink_contract_invalid')
        sink.begin()
    committed=False
    try:
        result=await _run_ordered_signal_pages(owner,engine,workflow,inputs=inputs,variables=variables,
            primary_bars=primary_bars,source_identity=source_identity,page_size=page_size,run_options=run_options)
        committed=result.status=='completed'
        return result
    finally:
        if sink is not None and not committed:sink.abort()


def align_replay_merge_frames(frames, payloads):
    """Remove only marked carried rows before the unchanged strict merge.

    Different native kernels retain different finite tails. Those tails are
    context, not new rows; the merge must join the same newly owned clock set.
    A context-only side clock still presents one real cursor to downstream ASOF.
    """
    fresh={}
    for alias,rows in frames.items():
        payload=payloads[alias]
        meta=payload.get('meta',{}) if isinstance(payload,Mapping) else {}
        count=meta.get('incrementalReplayContextRows',0)
        if type(count) is not int or not 0<=count<=len(rows):
            raise ValueError('row_merge_replay_context_metadata_invalid')
        fresh[alias]=rows[count:]
    if all(not rows for rows in fresh.values()):
        if any(not rows for rows in frames.values()):
            raise ValueError('row_merge_context_cursor_missing')
        return {alias:rows[-1:] for alias,rows in frames.items()},1
    return fresh,0


def prepare_decision_replay_frames(frames, config, states, node_id):
    """Carry declared rule lookback; rule evaluation remains the original DSL."""
    import hashlib,json
    from .computation_replay import replay_timestamp
    history=0
    for group in config.get('featureSets') or [config]:
        for rule in [*group.get('entryRules',[]),*group.get('exitRules',[])]:
            if rule.get('operator') in {'crosses_above','crosses_below','rising','falling'}:
                try:lookback=max(int(rule.get('lookback',1)),1)
                except (TypeError,ValueError):lookback=1
                history=max(history,lookback)
    if history==0:return frames
    fingerprint=hashlib.sha256(json.dumps(config,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    saved=states.get(node_id)
    if saved is not None and (saved.get('schemaVersion')!='decision_history.v1' or saved.get('fingerprint')!=fingerprint
            or set(saved.get('frames',{}))!=set(frames)):
        raise ValueError('decision_history_checkpoint_mismatch')
    output={};tails={}
    for alias,rows in frames.items():
        old=(saved or {}).get('frames',{}).get(alias,[])
        merged={replay_timestamp(row):row for row in old}
        clocks=[replay_timestamp(row) for row in rows]
        if clocks!=sorted(set(clocks)):raise ValueError('decision_history_input_order_invalid')
        for clock,row in zip(clocks,rows):
            if clock in merged and merged[clock]!=row:raise ValueError('decision_history_context_revision')
            merged[clock]=row
        combined=[merged[clock] for clock in sorted(merged)]
        output[alias]=combined;tails[alias]=deepcopy(combined[-history:])
    # Engine owns this staged node-keyed bag; downstream failure cannot commit it.
    states[node_id]={'schemaVersion':'decision_history.v1','fingerprint':fingerprint,'frames':tails}
    return output
