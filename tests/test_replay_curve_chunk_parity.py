"""Real shared replay sampling must keep one global clock across batch splits."""

import copy
from types import SimpleNamespace
import pytest
from test_prepared_historical_replay import fixture, run
from ati_shared_sdk.common.historical_runtime import prepared
from ati_shared_sdk.common.historical_runtime.warmup import ExecutionBars


@pytest.mark.parametrize("boundaries", [(11, 34, 57, 78), (1, 2, 7, 21, 22, 65, 78)])
def test_real_economic_curves_and_fees_match_arbitrary_chunk_boundaries(monkeypatch, boundaries):
    args = fixture("reverse")
    original = copy.deepcopy(args)
    monkeypatch.setattr(prepared._PreparedOwner, "_report_series_interval", lambda self, *args: 7)
    whole = run(args)
    replay = prepared.replay_history_batch

    async def split(owner, run_id, workflow, market, ee, *, policies, **kwargs):
        bars = list(market.primary_bars)
        continuation = None
        first = 0
        for end in boundaries:
            selected = bars[first:end]
            cutoff = selected[-1]["timestamp"]
            sources = {
                key: [row for row in values if row["timestamp"] <= cutoff]
                for key, values in market.bars_by_subscription.items()
            }
            chunk = SimpleNamespace(**vars(market))
            chunk.primary_bars = ExecutionBars(
                selected, history_context=next(iter(sources.values()))
            )
            chunk.bars_by_subscription = sources
            continuation = await replay(
                owner,
                run_id,
                workflow,
                chunk,
                ee,
                continuation,
                policies=policies,
                total_bars=len(bars),
                final_chunk=end == len(bars),
            )
            first = end
        return continuation

    monkeypatch.setattr(prepared, "replay_history_batch", split)
    chunked = run(args)
    assert whole["trades"] and all(t["commission"] > 0 for t in whole["trades"])
    for key in (
        "trades",
        "endingCash",
        "netPnl",
        "netRealizedPnl",
        "processedBars",
        "accountRiskTransitions",
    ):
        assert whole[key] == chunked[key], key
    assert whole["equityCurve"] == chunked["equityCurve"]
    assert args == original
