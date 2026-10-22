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
    return _workflow_from_spec(spec, symbol=symbol, timeframe=timeframe, output_type="trade_signal_batch", publishable=True)


def _workflow_from_spec(spec, *, symbol, timeframe, output_type, publishable):
    from .workflow_runtime.schemas import StrategyStudioWorkflowDefinition
    graph = spec.stage_graph_spec.model_dump(by_alias=True, mode="json")
    projection = spec.strategy_v3_projection
    runtime = ({"riskSpec":projection["riskOverlay"], "eeSpec":projection["exitLifecycle"]} if projection else
        {"riskSpec":spec.risk_management_spec.model_dump(by_alias=True,mode="json",exclude_none=True),
         "eeSpec":spec.exit_engine_spec.model_dump(by_alias=True,mode="json",exclude_none=True)})
    if not projection:
        # New canonical research wrappers use the existing, checked v3
        # projection. Preserve every effective rule rather than submitting a
        # legacy risk.v2 payload to a v3-only historical parser.
        from .strategy_v3_runtime import strategy_v3_from_effective_runtime
        runtime = strategy_v3_from_effective_runtime(runtime['riskSpec'], runtime['eeSpec'], timeframe=timeframe)
    return StrategyStudioWorkflowDefinition.model_validate({
        "specLayeringMode":"strategy_v3",
        "workflowId": spec.metadata.workflow_id, "name": spec.metadata.name,
        "executionProfile": {"mode": "replay", "symbol": symbol, "timeframe": timeframe},
        "outputContract": {"type": output_type, "publishable": publishable},
        "nodes": graph["nodes"], "edges": graph["edges"], "outputNodeId": graph["outputNodeId"],
        "runtimeSpecs": runtime,
        "runtimeSemanticsSpec": spec.runtime_semantics_spec.model_dump(by_alias=True, mode="json", exclude_none=True),
    }).model_dump(by_alias=True, mode="json")


def target_position_spec(*, model_strategy_id: str, symbol: str, timeframe: str,
                         name: str = "ML Target Position", owner: str = "ml-research"):
    """One target-position wrapper for research replay and signed exports.

    Risk and ATR exit semantics are inherited from the canonical ML wrapper;
    research must not validate against a different exit strategy than deployment.
    """
    spec = standard_signal_spec(model_strategy_id=model_strategy_id, symbol=symbol,
                                timeframe=timeframe, name=name, owner=owner)
    graph = spec.stage_graph_spec.model_dump(by_alias=True, mode="json")
    bars, decision = graph["nodes"][:2]
    decision.update(nodeId="target-position", type="decision.ml_target_position", title="ML Target Position",
                    config={"version":"ml_target_position.v1", "decisionContract":"TARGET_POSITION"})
    graph.update(nodes=[bars, decision], edges=[{"fromNodeId":"bars","toNodeId":"target-position",
                  "toInputKey":"bars","fromPath":"$.data.bars"}], outputNodeId="target-position")
    spec.stage_graph_spec = type(spec.stage_graph_spec).model_validate(graph)
    spec.metadata.tags = ["ml-strategy", "target-position", "offline-rl"]
    from .spec_layering import compile_spec_ownership_migration_preview
    risk = spec.risk_management_spec.model_dump(by_alias=True,mode="json",exclude_none=True)
    risk = {key:value for key,value in risk.items()
            if not (key in {"globalRules","strategyRules","assetRules"} and value == [])}
    preview = compile_spec_ownership_migration_preview({"schemaVersion":"workflow-spec-layering-input.v1",
        "workflowId":spec.metadata.workflow_id, "workflowVersion":1, "layeringMode":"legacy_v2",
        "riskSpec":risk, "eeSpec":spec.exit_engine_spec.model_dump(by_alias=True,mode="json",exclude_none=True),
        "riskMigrationSelections":[]})
    if preview.status != "READY":
        raise ValueError("ml_target_position_execution_projection_blocked")
    spec.spec_layering_mode = "strategy_v3"
    spec.strategy_v3_projection = preview.strategy_projection.model_dump(by_alias=True,mode="json")
    spec = StrategySpecDocument.model_validate(spec.model_dump(by_alias=True,mode="json"))
    spec.spec_hash = compute_strategy_spec_hash(spec)
    return spec


def target_position_workflow(*, model_strategy_id: str, symbol: str, timeframe: str):
    spec = target_position_spec(model_strategy_id=model_strategy_id, symbol=symbol, timeframe=timeframe)
    return _workflow_from_spec(spec, symbol=symbol, timeframe=timeframe, output_type="decision_result", publishable=False)
