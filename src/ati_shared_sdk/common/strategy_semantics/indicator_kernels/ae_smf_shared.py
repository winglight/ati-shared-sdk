"""Shared AE-SMF primitive used by independent structure kernels."""

from __future__ import annotations

from typing import Any

from ati_shared_sdk.common.strategy_semantics.ae_smf import evaluate_ae_smf_liquidity_sweep

from .base import KernelExecutionContext


def ae_smf_rows(context: KernelExecutionContext) -> list[dict[str, Any]]:
    previous_count = context.replay_state.get("count",0) if context.replay_state is not None else 0
    def evaluate() -> list[dict[str, Any]]:
        symbol = str(context.variables.get("symbol") or "")
        result = evaluate_ae_smf_liquidity_sweep(
            context.rows,
            context.node_config,
            {"rules": [{"signal": "long", "all": ["barIndex < 0"]}]},
            symbol=symbol,
            replay_source="indicator_kernel_registry",
            state=context.replay_state,
            interval_seconds=context.variables.get("__replayIntervalSeconds__") if context.replay_state is not None else None,
        )
        aligned = [{} for _ in context.rows]
        for row in result.feature_rows:
            index = row.get("barIndex")
            if isinstance(index,int) and not isinstance(index,bool):
                index -= previous_count
            if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(aligned):
                aligned[index] = dict(row)
        return aligned

    return evaluate() if context.replay_state is not None else context.memoize(("ae_smf", "1.0.0"), evaluate)


__all__ = ["ae_smf_rows"]
