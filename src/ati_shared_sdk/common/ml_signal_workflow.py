"""One execution wrapper shared by development replay and signed releases."""
from .risk_ee_spec import build_exit_scenario_ee_spec, build_minimal_risk_management_spec
from .schemas import StrategySpecDocument, compute_strategy_spec_hash


def standard_signal_spec(*, model_strategy_id: str, symbol: str, timeframe: str,
                         name: str = "Standard ML signal", owner: str = "ml-research"):
    workflow_id = f"ml-{model_strategy_id}"
    ee = build_exit_scenario_ee_spec("atr", workflow_id=workflow_id, symbols=[symbol],
        timeframe=timeframe, atr_period=14, atr_multiple=1.0, risk_ratio=2.0)
    spec = StrategySpecDocument.model_validate({
        "metadata": {"workflowId": workflow_id, "name": name, "owner": owner, "tags": ["ml-strategy", "standard-signal"]},
        "dataSubscriptionSpec": {"subscriptions": [{"subscriptionId": f"{symbol}|bar_{timeframe}", "symbol": symbol, "stream": "bars", "timeframe": timeframe, "realtimeRequired": True}]},
        "stageGraphSpec": {"nodes": [
            {"nodeId": "bars", "type": "source.market_bars", "title": "Market bars", "outputObjectType": "market_bars", "config": {"symbol": symbol, "timeframe": timeframe, "lookbackBars": 1000}},
            {"nodeId": "model-decision", "type": "decision.ml_signal_score", "title": "Standard ML signal", "inputKeys": ["bars"], "outputObjectType": "decision_result", "config": {"version": "ml_signal_score.v2", "decisionContract": "SIGNAL_SCORE"}},
            {"nodeId": "signals", "type": "execution.trade_signal_batch", "title": "Trade signals", "inputKeys": ["decision"], "outputObjectType": "trade_signal_batch", "config": {}}],
            "edges": [{"fromNodeId": "bars", "toNodeId": "model-decision", "toInputKey": "bars", "fromPath": "$.data.bars"}, {"fromNodeId": "model-decision", "toNodeId": "signals", "toInputKey": "decision", "fromPath": "$"}], "outputNodeId": "signals"},
        "riskManagementSpec": build_minimal_risk_management_spec(workflow_id=workflow_id, strategy_id=model_strategy_id, symbols=[symbol]),
        "exitEngineSpec": ee.model_dump(by_alias=True, mode="json", exclude_none=True),
        "runtimeSemanticsSpec": {"schemaVersion": "runtime_semantics.v1", "featureOwner": "stage_graph", "signalOwner": "stage_graph", "riskOwner": "risk_management_spec", "exitOwner": "exit_engine_spec"},
    })
    spec.spec_hash = compute_strategy_spec_hash(spec)
    return spec


def standard_signal_workflow(*, model_strategy_id: str, symbol: str, timeframe: str):
    spec = standard_signal_spec(model_strategy_id=model_strategy_id, symbol=symbol, timeframe=timeframe)
    from .workflow_runtime.schemas import StrategyStudioWorkflowDefinition
    graph = spec.stage_graph_spec.model_dump(by_alias=True, mode="json")
    return StrategyStudioWorkflowDefinition.model_validate({
        "workflowId": spec.metadata.workflow_id, "name": spec.metadata.name,
        "executionProfile": {"mode": "replay", "symbol": symbol, "timeframe": timeframe},
        "outputContract": {"type": "trade_signal_batch", "publishable": True},
        "nodes": graph["nodes"], "edges": graph["edges"], "outputNodeId": graph["outputNodeId"],
        "runtimeSpecs": {"riskSpec": spec.risk_management_spec.model_dump(by_alias=True, mode="json", exclude_none=True),
                         "eeSpec": spec.exit_engine_spec.model_dump(by_alias=True, mode="json", exclude_none=True)},
        "runtimeSemanticsSpec": spec.runtime_semantics_spec.model_dump(by_alias=True, mode="json", exclude_none=True),
    }).model_dump(by_alias=True, mode="json")
