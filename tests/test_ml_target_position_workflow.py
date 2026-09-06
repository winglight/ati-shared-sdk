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
            "workflowId": "ml-target-position-test",
            "name": "ML Target Position",
            "executionProfile": {
                "mode": "paper",
                "symbol": "MNQ",
                "timeframe": "5m",
            },
            "outputContract": {"type": "decision_result", "publishable": False},
            "nodes": [
                {
                    "nodeId": "bars",
                    "type": "source.market_bars",
                    "title": "Bars",
                    "config": {"symbol": "MNQ", "timeframe": "5m", "lookbackBars": 1},
                },
                {
                    "nodeId": "target-position",
                    "type": "decision.ml_target_position",
                    "title": "ML Target Position",
                    "config": {
                        "version": "ml_target_position.v1",
                        "decisionContract": "TARGET_POSITION",
                    },
                },
            ],
            "edges": [
                {
                    "fromNodeId": "bars",
                    "toNodeId": "target-position",
                    "toInputKey": "bars",
                    "fromPath": "$.data.bars",
                }
            ],
            "outputNodeId": "target-position",
        }
    )


def _bars() -> list[dict[str, object]]:
    return [
        {
            "symbol": "MNQ",
            "timestamp": "2026-09-04T12:00:00Z",
            "end": "2026-09-04T12:05:00Z",
            "open": 100.0,
            "high": 102.0,
            "low": 99.0,
            "close": 101.0,
            "volume": 1000.0,
        }
    ]


def _receipt(target: int, decision: str) -> dict[str, object]:
    return {
        "schemaVersion": "ml-decision.v1",
        "packageHash": "a" * 64,
        "modelStrategyId": "mls-target-1",
        "decisionContract": "TARGET_POSITION",
        "executionMode": "SHADOW",
        "score": 0.82,
        "decision": decision,
        "targetPosition": target,
        "features": {"session_progress": 0.7},
        "latencyMs": 2.4,
    }


def test_target_position_node_records_proposal_without_order_authority() -> None:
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
                "__mlTargetPositionDecision__": _receipt(1, "LONG"),
            },
        )
    )

    assert run.status == "completed"
    assert run.output["data"]["targetPosition"] == 1
    assert run.output["data"]["action"] == "HOLD"
    assert run.output["meta"]["orderAuthority"] == "NONE"
    assert run.output["stats"]["signals"] == 0


def test_target_position_node_rejects_unverified_or_inconsistent_receipt() -> None:
    engine = StrategyStudioWorkflowEngine()

    missing = asyncio.run(
        engine.run(
            _workflow(),
            inputs={"bars": _bars()},
            variables={"runtimeMode": "backtest", "symbol": "MNQ"},
        )
    )
    inconsistent = asyncio.run(
        engine.run(
            _workflow(),
            inputs={"bars": _bars()},
            variables={
                "runtimeMode": "backtest",
                "symbol": "MNQ",
                "__mlTargetPositionDecision__": _receipt(-1, "LONG"),
            },
        )
    )

    assert missing.status == "failed"
    assert "verified inference receipt" in str(missing.error)
    assert inconsistent.status == "failed"
    assert "receipt identity is invalid" in str(inconsistent.error)
