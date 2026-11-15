"""Inspect real node continuations before selecting the historical scheduler.

Every plan is inspectable, including nodes still requiring an existing barwise
or full-history owner. An unsupported node is not permission to truncate its
history, reset its state, or batch externally visible effects.
"""
from dataclasses import dataclass

@dataclass(frozen=True)
class NodeReplayCapability:
    node_id: str
    mode: str
    clock_source: str | None
    reason: str | None = None

@dataclass(frozen=True)
class WorkflowReplayPlan:
    primary_source: str | None
    nodes: tuple[NodeReplayCapability, ...]
    issues: tuple[tuple[str, str], ...]
    signal_output_supported: bool = False

    @property
    def pageable(self):
        """Every node has an exact page adapter; not a constant-RSS promise.

        Input/output storage is owned by the caller. ASOF must retain pending
        availability evidence, and configured history bounds still consume
        their declared space. Neither may be silently truncated for memory.
        """
        return self.primary_source is not None and not self.issues

    @property
    def bounded(self):
        # Compatibility with initial consumers: this selects the page adapter,
        # not a bound on arbitrary pending evidence or caller trace storage.
        return self.pageable


def compile_workflow_replay_plan(workflow):
    from .computation_runtime_cache import compile_runtime_computation_plan
    from .computation_replay import supports_computation_replay
    from ..strategy_semantics.state_machine import compile_state_machine_config
    nodes={n.node_id:n for n in workflow.nodes}
    edges=list(workflow.edges)
    issues=[];caps={};clocks={}
    sources=[n for n in nodes.values() if n.type in {'source.market_bars','input.market_bars'}]
    candidates=[n.node_id for n in sources if n.config.get('symbol')==workflow.execution_profile.symbol
                and n.config.get('timeframe')==workflow.execution_profile.timeframe]
    primary=candidates[0] if len(candidates)==1 else None
    if primary is None:issues.append(('$graph','decision_clock_source_ambiguous'))
    if workflow.workflow_config.evaluation_mode not in (None,'vectorized'):
        issues.append(('$graph','existing_barwise_owner_required'))
    if any(e.when is not None for e in edges):issues.append(('$graph','conditional_edge_cursor_not_implemented'))
    pending=set(nodes)
    while pending:
        ready=[k for k in sorted(pending) if all(e.from_node_id in caps for e in edges if e.to_node_id==k)]
        if not ready:
            issues.append(('$graph','dependency_cycle_or_missing_node'));break
        for k in ready:
            n=nodes[k];incoming=[e for e in edges if e.to_node_id==k]
            upstream={clocks.get(e.from_node_id) for e in incoming}
            clock=next(iter(upstream)) if len(upstream)==1 else None
            mode='unimplemented';reason=None
            if not n.enabled:reason='disabled_node_passthrough_not_proven'
            elif n.config.get('useCache') or n.config.get('cachePolicy',{}).get('enabled'):
                reason='external_cache_owner_required'
            elif n in sources:
                clock=k;mode='ordered_source'
                if incoming:reason='source_has_upstream_dependency'
            elif not incoming:reason='missing_input_dependency'
            elif n.type=='feature.asof_join':
                left=[e for e in incoming if e.to_input_key=='primary']
                right=[e for e in incoming if e.to_input_key=='contextFeatures']
                if len(incoming)!=2 or len(left)!=1 or len(right)!=1:
                    reason='asof_input_ports_invalid'
                elif any(n.config.get(key)!=value for key,value in {
                    'direction':'backward','requireClosed':True,'allowExactMatches':False,
                    'leftTime':'end','rightTime':'end','missingMatchPolicy':'null'}.items()):
                    reason='asof_context_retention_contract_not_supported'
                elif clocks.get(left[0].from_node_id)!=primary:
                    # All side clocks advance to the decision cutoff; a nested
                    # side-clock join needs its own release schedule first.
                    reason='secondary_clock_join_schedule_not_implemented'
                else:clock=primary;mode='asof_retained_context'
            elif clock is None:reason='mixed_clock_input_requires_join'
            elif n.type in {'feature.indicator_pack','feature.computation_transform'}:
                try:
                    compiled=compile_runtime_computation_plan(n.config)
                    if supports_computation_replay(compiled):mode='computation_checkpoint'
                    else:reason='compiled_kernel_or_formula_has_no_replay_adapter'
                except (ValueError,TypeError,KeyError):reason='invalid_computation_plan'
            elif n.type=='feature.row_merge':
                from .row_merge import compile_row_merge_config
                try:
                    compile_row_merge_config(n.config)
                    mode='strict_same_clock_merge'
                except (ValueError,TypeError):reason='invalid_row_merge_plan'
            elif n.type=='feature.state_machine':
                try:
                    program=compile_state_machine_config(n.config)
                    if n.config.get('executionPositionContext') is not None:
                        reason='economic_feedback_requires_barwise_owner'
                    elif program.registered_program is not None or not program.requires_unbounded_history:
                        mode='state_machine_checkpoint'
                    else:reason='state_machine_retains_unbounded_history'
                except (ValueError,TypeError):reason='invalid_state_machine_plan'
            elif n.type=='decision.signal_rule_engine':
                mode='bounded_decision_history'
                if clock!=primary:reason='decision_not_on_primary_clock'
                elif n.config.get('alignment',{}).get('mode','exact')!='exact':reason='decision_alignment_requires_adapter'
                else:
                    for group in n.config.get('featureSets') or [n.config]:
                        for rule in [*group.get('entryRules',[]),*group.get('exitRules',[])]:
                            if rule.get('operator') not in {'gt','gte','lt','lte','eq','neq','is_true','is_false','crosses_above','crosses_below','rising','falling'} or any(
                                '[' in str((rule.get(side) or {}).get('ref','')) for side in ('left','right')):
                                reason='decision_history_requires_adapter'
            elif n.type=='execution.trade_signal_batch':
                mode='signal_batch'
                if clock!=primary:reason='signal_batch_not_on_primary_clock'
            else:reason='node_checkpoint_adapter_not_implemented'
            if reason:issues.append((k,reason))
            caps[k]=NodeReplayCapability(k,mode,clock,reason);clocks[k]=clock;pending.remove(k)
    output=nodes.get(workflow.output_node_id)
    signal_output_supported=bool(output is not None and output.type in {
        'execution.trade_signal_batch','decision.signal_rule_engine'})
    return WorkflowReplayPlan(primary,tuple(caps.values()),tuple(issues),signal_output_supported)
