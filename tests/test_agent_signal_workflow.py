from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from ati_shared_sdk.common.workflow_runtime import StrategyStudioWorkflowEngine


def _config() -> dict[str, Any]:
    return {
        "version": "agent_signal.v1",
        "prompt": "Use the supplied closed bars to return a typed trading decision.",
        "decisionContract": "decision.agent_signal.v1",
        "lookbackBars": 3,
    }


def _bars() -> list[dict[str, Any]]:
    start = datetime(2026, 9, 8, 13, 30, tzinfo=UTC)
    return [
        {
            "symbol": "MNQ",
            "timeframe": "5m",
            "timestamp": (start + timedelta(minutes=5 * index)).isoformat(),
            "open": 100 + index,
            "high": 101 + index,
            "low": 99 + index,
            "close": 100.5 + index,
            "volume": 10,
        }
        for index in range(3)
    ]


def test_agent_signal_calls_injected_executor_and_returns_typed_decision() -> None:
    captured: dict[str, Any] = {}

    async def decide(*, config: dict[str, Any], runtime: dict[str, Any]) -> dict[str, Any]:
        captured.update({"config": config, "runtime": runtime})
        return {
            "action": "OPEN_LONG",
            "confidence": 0.82,
            "reasonCodes": ["trend_confirmed"],
            "evidenceRefs": [runtime["bars"][-1]["evidenceId"]],
            "asOf": runtime["asOf"],
            "validUntil": (
                datetime.fromisoformat(runtime["asOf"]) + timedelta(minutes=5)
            ).isoformat(),
        }

    run = asyncio.run(
        StrategyStudioWorkflowEngine(agent_decision_executor=decide).debug_node(
            node_type="decision.agent_signal",
            config=_config(),
            resolved_inputs={"bars": _bars(), "position": {}},
        )
    )

    assert run.status == "completed", run.error
    assert run.output["type"] == "decision_result"
    assert run.output["data"]["action"] == "BUY"
    assert run.output["data"]["intent"] == "OPEN_LONG"
    assert run.output["data"]["source"] == "agent_strategy"
    assert len(captured["runtime"]["bars"]) == 3
    assert all("evidenceId" in item for item in captured["runtime"]["bars"])


def test_agent_signal_invalid_response_fails_closed_without_trade_signal() -> None:
    async def invalid(**_: Any) -> dict[str, Any]:
        return {
            "action": "OPEN_LONG",
            "confidence": 1.2,
            "reasonCodes": [],
            "evidenceRefs": ["future:bar"],
            "asOf": "2099-01-01T00:00:00Z",
            "validUntil": "2099-01-01T00:05:00Z",
            "order": {"quantity": 100},
        }

    run = asyncio.run(
        StrategyStudioWorkflowEngine(agent_decision_executor=invalid).debug_node(
            node_type="decision.agent_signal",
            config=_config(),
            resolved_inputs={"bars": _bars()},
        )
    )

    assert run.status == "completed", run.error
    assert run.output["data"]["action"] == "HOLD"
    assert run.output["data"]["reasonCodes"] == ["agent_decision_invalid"]
    assert run.output["signals"] == []


def test_agent_signal_without_provider_fails_closed() -> None:
    run = asyncio.run(
        StrategyStudioWorkflowEngine().debug_node(
            node_type="decision.agent_signal",
            config=_config(),
            resolved_inputs={"bars": _bars()},
        )
    )

    assert run.status == "completed", run.error
    assert run.output["data"]["action"] == "HOLD"
    assert run.output["data"]["reasonCodes"] == ["local_llm_provider_not_configured"]
