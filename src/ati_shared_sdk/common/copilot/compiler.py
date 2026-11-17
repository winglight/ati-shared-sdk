"""Deterministic Copilot-to-native SPEC compilation using only the shared SDK."""
from ati_shared_sdk.common.schemas import StrategySpecDocument,compute_strategy_spec_hash
from ati_shared_sdk.common.schemas.strategy_spec import build_subscription_item_id,ExecutionWiringSpec,RiskManagementSpec
from ati_shared_sdk.common.workflow_runtime.schemas import StrategyStudioWorkflowDefinition
from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine
from ati_shared_sdk.common.strategy_v3_runtime import compile_strategy_v3_risk,compile_strategy_v3_exit
from ati_shared_sdk.common.risk_ee_spec import require_executable_exit_engine_spec


def compile_workflow(value,*,engine=None):
    if isinstance(value, dict) and value.get('schemaVersion') == 'ati-screener-strategy.v1':
        from ati_shared_sdk.common.screener_strategy import ScreenerStrategyContract
        contract = ScreenerStrategyContract.model_validate(value)
        document = StrategySpecDocument.model_validate(dict(
            metadata=dict(workflowId=contract.workflow_id, name=contract.name.strip(), usage='SCREENER'),
            primaryTimeframe=contract.timeframe,
            screenerStrategySpec=contract.model_dump(mode='json', by_alias=True)))
        document.spec_hash = compute_strategy_spec_hash(document)
        return dict(normalizedSpec=document.model_dump(mode='json', by_alias=True),
                    adoptionEligible=True, adoptionBlockers=[])
    workflow=StrategyStudioWorkflowDefinition.model_validate(value)
    engine=engine or StrategyStudioWorkflowEngine()
    definitions={item.node_type:item for item in engine.list_node_definitions()}
    nodes=[]
    for node in workflow.nodes:
        if node.type not in definitions or node.type=='source.execution_feedback' or any(word in node.type.lower() for word in ('coded','python')):
            raise ValueError('Unsupported native trading node: '+node.type)
        definition=definitions[node.type]
        nodes.append(dict(nodeId=node.node_id,type=node.type,title=node.title,enabled=node.enabled,config=node.config,
                          inputKeys=definition.input_keys,outputObjectType=definition.output_contract.get('objectType','GenericObject')))
    for edge in workflow.edges:
        if edge.when is not None or edge.to_input_handle is not None:
            raise ValueError('Conditional edge/handle semantics are not supported by the native SPEC graph.')
    subscriptions=[]
    for target in workflow.data_subscription_spec.subscriptions:
        subscriptions.append(dict(subscriptionId=build_subscription_item_id(target.stream,target.symbol,target.timeframe),
            symbol=target.symbol,stream=target.stream,timeframe=target.timeframe,historyLookback=target.history_lookback,
            realtimeRequired=target.realtime_required,metadata=target.metadata))
    timeframe=workflow.execution_profile.timeframe
    risk,exit_spec=workflow.runtime_specs.risk_spec,workflow.runtime_specs.ee_spec
    projection=None
    mode=workflow.spec_layering_mode
    v3=risk.get('schemaVersion')=='strategy-risk-overlay.v3' or exit_spec.get('schemaVersion')=='strategy-exit-lifecycle.v3'
    if mode=='strategy_v3' or v3:
        if not timeframe:
            raise ValueError('A declared primary timeframe is required for native Strategy v3 compilation.')
        # A missing stop/exit rule cannot be filled with an invented risk budget.
        if not risk:
            raise ValueError('An explicit Strategy v3 risk overlay is required; an empty rules list is allowed.')
        projection=dict(riskOverlay=risk,exitLifecycle=exit_spec)
        compiled_risk=compile_strategy_v3_risk(risk)
        compiled_exit=compile_strategy_v3_exit(exit_spec,timeframe=timeframe).model_dump(mode='json',by_alias=True)
        mode='strategy_v3'
    else:
        unknown=set(risk)-{field.alias or name for name,field in RiskManagementSpec.model_fields.items()}
        if unknown:
            raise ValueError('Unsupported risk fields: '+', '.join(sorted(unknown)))
        compiled_risk=risk
        compiled_exit=exit_spec or None
    # Wiring is system configuration, not model-supplied arbitrary HTTP routes.
    if workflow.runtime_bindings:
        defaults=ExecutionWiringSpec().model_dump(mode='json',by_alias=True)
        if any(key not in defaults or defaults[key]!=item for key,item in workflow.runtime_bindings.items()):
            raise ValueError('Custom execution wiring is not supported by Copilot generation.')
    document=StrategySpecDocument.model_validate(dict(metadata=dict(workflowId=workflow.workflow_id,name=workflow.name.strip(),usage=workflow.metadata.get("usage"),tags=[item.strip() for item in workflow.tags if item.strip()]),
        primaryTimeframe=timeframe,dataSubscriptionSpec=dict(subscriptions=subscriptions),
        stageGraphSpec=dict(nodes=nodes,edges=[item.model_dump(mode='json',by_alias=True,exclude_none=True) for item in workflow.edges],outputNodeId=workflow.output_node_id),
        riskManagementSpec=compiled_risk,exitEngineSpec=compiled_exit,runtimeSemanticsSpec=workflow.runtime_semantics_spec,
        specLayeringMode=mode,strategyV3Projection=projection))
    document.spec_hash=compute_strategy_spec_hash(document)
    missing=[]
    output=next((node for node in nodes if node['nodeId']==workflow.output_node_id),None)
    if not workflow.entry_workflow or not output or output['outputObjectType']!='trade_signal_batch':
        missing.append('TRADE_SIGNAL_OUTPUT_REQUIRED')
    if not subscriptions:
        missing.append('DATA_SUBSCRIPTIONS_REQUIRED')
    if document.exit_engine_spec is None:
        missing.append('EXPLICIT_EXIT_PROTECTION_REQUIRED')
    else:
        require_executable_exit_engine_spec(document.exit_engine_spec)
    return dict(normalizedSpec=document.model_dump(mode='json',by_alias=True),adoptionEligible=not missing,adoptionBlockers=missing)
