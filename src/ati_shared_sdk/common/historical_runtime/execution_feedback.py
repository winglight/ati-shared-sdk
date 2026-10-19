"""Historical-owner binding for the shared applied-entry feedback ledger."""
from __future__ import annotations

import hashlib
import json
from typing import Any

from ati_shared_sdk.common.execution_feedback import (
    ExecutionFeedbackLedger,
    ExecutionFeedbackScope,
    execution_feedback_workflow_hash,
)


def bind_execution_feedback(
    session: Any, workflow: Any, request: Any, run_id: str, *, runtime_mode: str = "backtest",
) -> None:
    """Bind once per batch; never hash a whole workflow on every decision bar."""
    enabled = any(
        getattr(node, "enabled", True) and getattr(node, "type", None) == "source.execution_feedback"
        for node in getattr(workflow, "nodes", ())
    )
    if not enabled:
        if session.execution_feedback is not None:
            raise ValueError("execution_feedback_workflow_changed")
        return
    config = getattr(workflow, "workflow_config", None)
    if getattr(config, "evaluation_mode", None) != "stateful_bar":
        raise ValueError("execution_feedback_requires_stateful_bar")
    if len(request.symbols) != 1:
        raise ValueError("execution_feedback_single_instrument_required")
    if getattr(request, "unified_runtime_shadow", None) is not None:
        raise ValueError("execution_feedback_runtime_unsupported:historical_shadow")
    payload = request.model_dump(mode="json", by_alias=True)
    source_identity = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    scope = ExecutionFeedbackScope(
        runtime_mode=runtime_mode, run_id=run_id,
        workflow_hash=execution_feedback_workflow_hash(workflow),
        symbol=request.symbols[0], timeframe=request.timeframe, source_identity=source_identity,
    )
    if session.execution_feedback is None:
        if session.processed_bars:
            raise ValueError("execution_feedback_partial_resume_unsupported")
        session.execution_feedback = ExecutionFeedbackLedger(scope)
    elif session.execution_feedback.scope != scope:
        raise ValueError("execution_feedback_scope_mismatch")
