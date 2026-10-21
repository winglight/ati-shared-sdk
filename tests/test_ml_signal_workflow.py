from ati_shared_sdk.common.ml_signal_workflow import target_position_spec, target_position_workflow
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition


def test_target_position_replay_and_export_share_graph_risk_and_exit_specs():
    spec=target_position_spec(model_strategy_id='rl-example',symbol='SPY',timeframe='5m')
    workflow=target_position_workflow(model_strategy_id='rl-example',symbol='SPY',timeframe='5m')
    parsed=StrategyStudioWorkflowDefinition.model_validate(workflow)
    assert parsed.output_node_id=='target-position'
    graph=spec.stage_graph_spec.model_dump(by_alias=True,mode='json')
    execution_nodes=lambda nodes: [{key:node[key] for key in ('nodeId','type','config')} for node in nodes]
    assert execution_nodes(workflow['nodes'])==execution_nodes(graph['nodes'])
    assert workflow['runtimeSpecs']['riskSpec']==spec.strategy_v3_projection['riskOverlay']
    assert workflow['runtimeSpecs']['eeSpec']==spec.strategy_v3_projection['exitLifecycle']
    assert 'orderSpec' not in workflow['runtimeSpecs']

    assert spec.spec_layering_mode==parsed.spec_layering_mode=='strategy_v3'
    from ati_shared_sdk.common.runtime_plan import compile_strategy_runtime_plan
    assert compile_strategy_runtime_plan(spec).spec_hash
