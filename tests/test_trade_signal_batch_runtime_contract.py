import asyncio

import pytest

from ati_shared_sdk.common.workflow_runtime.workflow_engine import StrategyStudioWorkflowEngine


@pytest.mark.parametrize("mode", ["research", "replay", "backtest", "paper", "live"])
@pytest.mark.parametrize("runtime_count", [0, 1, 2])
@pytest.mark.parametrize("data_only", [False, True])
def test_trade_batch_preserves_current_signals_without_promoting_history(mode, runtime_count, data_only):
    # Several entry/exit occurrences may belong to one historical bar. They
    # remain historical evidence, even when the latest bar emits nothing.
    history = [{"barIndex": i, "action": action, "price": 100,
                "timestamp": f"2026-10-01T14:{i:02d}:00Z"}
               for i in range(10) for action in ("BUY", "EXIT_SHORT")]
    current = history[-runtime_count:] if runtime_count else []
    data = {"action": "HOLD", "signals": history, "runtimeSignals": current,
            "latestSignal": current[-1] if current else None}
    decision = data if data_only else {"type": "decision_result", "data": data, **data}
    engine = StrategyStudioWorkflowEngine()
    run = asyncio.run(engine.debug_node(node_type="execution.trade_signal_batch",
        resolved_inputs={"decision": decision}, runtime_mode=mode))
    assert run.status == "completed", run.error
    output = run.output
    assert len(output["signals"]) == (20 if mode in {"research", "replay", "backtest"} else runtime_count)
    assert len(output["runtimeSignals"]) == (20 if mode == "backtest" else runtime_count)
    assert output["data"]["runtimeSignals"] == output["runtimeSignals"]
    if mode != "backtest":
        assert run.metrics["explain"]["runtimeSignals"] == runtime_count
        assert output["latestSignal"] == (output["runtimeSignals"][-1] if runtime_count else None)
