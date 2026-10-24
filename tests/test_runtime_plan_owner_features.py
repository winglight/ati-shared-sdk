"""StrategySpec admission shares typed-owner output declarations with Workflow."""
import pytest

from ati_shared_sdk.common.execution_position_context import EXECUTION_POSITION_FEATURES
from ati_shared_sdk.common.runtime_plan import compile_strategy_runtime_plan
from ati_shared_sdk.common.strategy_semantics.state_machine import scan_state_machine
from test_state_machine_execution_context import workflow


def spec(field, *, enabled=True, owner=True):
    w=workflow()
    value=w.model_dump(mode='json',by_alias=True)
    nodes=value['nodes']
    machine=next(n for n in nodes if n['nodeId']=='appliedCycle')
    machine['enabled']=enabled
    if not owner:machine['config'].pop('executionPositionContext')
    decision=next(n for n in nodes if n['nodeId']=='signal')
    decision['config'].pop('entryExecutionGate',None)
    decision['config']['signalTemplate']={'metadata':{'owned':{'type':'feature','ref':field}}}
    # Entry rules use ordinary source close so negative cases isolate the owner
    # field declaration, rather than failing on a disabled machine's exports.
    decision['config']['featureSets'][0]['entryRules']=[{
        'id':'ordinary','side':'long','left':{'type':'feature','ref':'close'},
        'operator':'gt','right':{'type':'constant','value':0.}}]
    return {'metadata':{'workflowId':'owner-admission','name':'Owner admission'},
        'runtimeSemanticsSpec':value['runtimeSemanticsSpec'],
        'specLayeringMode':'strategy_v3','stageGraphSpec':{
            'nodes':[{k:n[k] for k in ('nodeId','type','title','enabled','config') if k in n} for n in nodes],
            'edges':[{k:e[k] for k in ('fromNodeId','toNodeId','toInputKey','toInputAlias','fromPath') if e.get(k) is not None} for e in value['edges']],
            'outputNodeId':value['outputNodeId']},
        'strategyV3Projection':{'riskOverlay':{'schemaVersion':'strategy-risk-overlay.v3','rules':[]},
            'exitLifecycle':value['runtimeSpecs']['eeSpec'],
            'executionPreference':{'schemaVersion':'strategy-execution-preference.v3','preferences':[]},
            'validationRequirements':{'schemaVersion':'strategy-validation-requirements.v3','requirements':[]}}}


@pytest.mark.parametrize('field',sorted(EXECUTION_POSITION_FEATURES))
def test_every_owner_field_is_declared_only_by_enabled_explicit_context(field):
    plan=compile_strategy_runtime_plan(spec(field))
    assert EXECUTION_POSITION_FEATURES <= plan.feature_catalog
    assert 'signal' in plan.compiled_signal_rules
    for kwargs in ({'owner':False},{'enabled':False}):
        with pytest.raises(ValueError,match='Unknown feature ref: '+field):
            compile_strategy_runtime_plan(spec(field,**kwargs))


def test_admission_never_invents_provider_for_prepared_or_serialized_execution():
    plan=compile_strategy_runtime_plan(spec('executionBarEndEpoch'))
    machine=plan.compiled_state_machines['appliedCycle']
    row=dict(symbol='MNQ',timeframe='5m',timestamp='2025-10-01T14:45:00Z',
        open=101.,high=102.,low=99.,close=100.,volume=1.,
        executionIsFlat=True,executionPendingEntry=False,executionPendingExit=False)
    for provider in (None,{'quantity':0.}):
        with pytest.raises(ValueError,match='execution_position_provider_unavailable'):
            scan_state_machine([row],machine,execution_position_context=provider)
