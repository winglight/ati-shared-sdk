from __future__ import annotations

import asyncio

from ati_shared_sdk.common.workflow_runtime.schemas import (
    StrategyStudioWorkflowDefinition,
)
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
)


def _workflow() -> StrategyStudioWorkflowDefinition:
    return StrategyStudioWorkflowDefinition.model_validate(
        {
            "workflowId": "ml-signal-score-test",
            "name": "ML Signal Score",
            "executionProfile": {
                "mode": "paper",
                "symbol": "MNQ",
                "timeframe": "5m",
            },
            "outputContract": {"type": "trade_signal_batch", "publishable": True},
            "nodes": [
                {
                    "nodeId": "bars",
                    "type": "source.market_bars",
                    "title": "Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 1},
                },
                {
                    "nodeId": "model-decision",
                    "type": "decision.ml_signal_score",
                    "title": "ML Signal Score",
                    "config": {
                        "version": "ml_signal_score.v1",
                        "decisionContract": "SIGNAL_SCORE",
                    },
                },
                {
                    "nodeId": "signals",
                    "type": "execution.trade_signal_batch",
                    "title": "Signals",
                    "config": {},
                },
            ],
            "edges": [
                {
                    "fromNodeId": "bars",
                    "toNodeId": "model-decision",
                    "toInputKey": "bars",
                    "fromPath": "$.data.bars",
                },
                {
                    "fromNodeId": "model-decision",
                    "toNodeId": "signals",
                    "toInputKey": "decision",
                    "fromPath": "$",
                },
            ],
            "outputNodeId": "signals",
        }
    )


def _bars() -> list[dict[str, object]]:
    return [
        {
            "symbol": "MNQ",
            "timestamp": "2026-09-04T12:05:00Z",
            "end": "2026-09-04T12:05:00Z",
            "open": 100.0,
            "high": 102.0,
            "low": 99.0,
            "close": 101.0,
            "volume": 1000.0,
        }
    ]


def _receipt(decision: str, score: float) -> dict[str, object]:
    return {
        "schemaVersion": "ml-decision.v1",
        "packageHash": "a" * 64,
        "modelStrategyId": "mls-signal-1",
        "decisionContract": "SIGNAL_SCORE",
        "executionMode": "SHADOW",
        "score": score,
        "decision": decision,
        "features": {"session_progress": 0.7},
        "latencyMs": 2.4,
    }


def test_ml_signal_score_node_projects_verified_receipt_to_trade_signal() -> None:
    engine = StrategyStudioWorkflowEngine()
    workflow = _workflow()

    assert not [issue for issue in engine.validate(workflow) if issue.severity == "error"]
    run = asyncio.run(
        engine.run(
            workflow,
            inputs={"bars": _bars()},
            variables={
                "runtimeMode": "backtest",
                "symbol": "MNQ",
                "__mlSignalScoreDecision__": _receipt("BUY", 0.73),
            },
        )
    )

    assert run.status == "completed"
    assert run.output["latestSignal"]["action"] == "BUY"
    assert run.output["latestSignal"]["entryPrice"] == 101.0
    assert run.output["latestSignal"]["reason"] == "verified_ml_signal_score"


def test_ml_signal_score_node_returns_no_signal_inside_neutral_band() -> None:
    run = asyncio.run(
        StrategyStudioWorkflowEngine().run(
            _workflow(),
            inputs={"bars": _bars()},
            variables={
                "runtimeMode": "backtest",
                "symbol": "MNQ",
                "__mlSignalScoreDecision__": _receipt("NO_SCORE", 0.5),
            },
        )
    )

    assert run.status == "completed"
    assert run.output["runtimeSignals"] == []
    assert run.output["latestSignal"] is None


def test_ml_signal_score_node_fails_without_runtime_verified_receipt() -> None:
    run = asyncio.run(
        StrategyStudioWorkflowEngine().run(
            _workflow(),
            inputs={"bars": _bars()},
            variables={"runtimeMode": "backtest", "symbol": "MNQ"},
        )
    )

    assert run.status == "failed"
    assert "verified inference receipt" in str(run.error)
