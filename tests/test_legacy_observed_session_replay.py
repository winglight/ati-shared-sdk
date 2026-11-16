"""BUG715: ordinary EMA signals have no explicit exact-next-open clock."""
from copy import deepcopy
from datetime import datetime, timedelta, UTC
import asyncio
import json

import pytest

from ati_shared_sdk.common.historical_runtime import runner
from ati_shared_sdk.common.next_open_schedule import StrategyNextObservedOpen
from ati_shared_sdk.common.order_lifecycle import (
    advance_pending_entry_order, create_pending_entry_order,
)
from test_observed_session_entry_budget import POLICY


@pytest.mark.parametrize("metadata", [None, {}, {"source": "EMA"}])
def test_explicit_observed_revision_binds_unclocked_signal_without_future_time(metadata):
    signal = {"symbol": "MNQ", "action": "BUY", "quantity": 1}
    if metadata is not None:
        signal["metadata"] = metadata
    original = deepcopy(signal)
    policy = StrategyNextObservedOpen(schemaVersion="strategy-next-observed-open.v1")
    pending, _ = create_pending_entry_order(
        signal, order_spec={"orderType": "MKT"}, bar_index=3,
        timestamp="2025-01-02T22:55:00Z", next_open_schedule=policy,
    )
    assert signal == original
    assert pending.signal["metadata"]["nextBarOpenContract"] == "next_observed_open.v1"
    assert policy.bind(pending.signal, created_at=pending.created_at, symbol="MNQ") == pending.signal
    row = {"timestamp": "2025-01-02T23:00:00Z", "open": 103., "close": 105.}
    assert advance_pending_entry_order(pending, row, bar_index=3)[1] is None
    _, event = advance_pending_entry_order(pending, {**row, "timestamp": "2025-01-03T00:00:00Z"}, bar_index=4)
    assert event.price == 103. and event.timestamp == "2025-01-03T00:00:00Z"


@pytest.mark.parametrize("open_price", [None, True, float("nan"), float("inf")])
def test_unclocked_observed_order_still_requires_real_finite_open(open_price):
    pending, _ = create_pending_entry_order(
        {"symbol": "MNQ", "action": "BUY"}, order_spec={"orderType": "MKT"},
        bar_index=0, timestamp="2025-01-02T22:55:00Z",
        next_open_schedule=StrategyNextObservedOpen(schemaVersion="strategy-next-observed-open.v1"),
    )
    with pytest.raises(ValueError, match="requires_finite_open"):
        advance_pending_entry_order(pending, {
            "timestamp": "2025-01-02T23:00:00Z", "open": open_price, "close": 105.,
        }, bar_index=1)


def test_absent_revision_keeps_legacy_signal_unbound():
    pending, _ = create_pending_entry_order(
        {"symbol": "MNQ", "action": "BUY"}, order_spec={"orderType": "MKT"},
        bar_index=0, timestamp="2025-01-02T22:55:00Z",
    )
    assert "metadata" not in pending.signal


@pytest.mark.parametrize("split", [False, True])
def test_three_filled_entries_preserved_for_unclocked_one_contract_signals(split):
    from test_prepared_historical_replay import fixture
    args = fixture("reverse")
    workflow = json.loads(json.dumps(args["workflow"]).replace("QQQ", "MNQ"))
    workflow["workflowConfig"].update(stateful=False, evaluationMode="vectorized")
    start = datetime(2025, 1, 2, 23, tzinfo=UTC)
    rows = [dict(timestamp=start + timedelta(minutes=5*i), symbol="MNQ", timeframe="5m",
                 is_closed=True, open=100., high=101., low=99., close=100., volume=10.)
            for i in range(13)]
    signals = [dict(symbol="MNQ", timestamp=rows[i]["timestamp"], action=action,
                    intent="OPEN", quantity=1.) for i, action in [
                        (0, "BUY"), (2, "SELL"), (3, "BUY"), (5, "SELL"),
                        (6, "BUY"), (8, "SELL"), (9, "BUY"), (11, "SELL")]]
    native = runner.HistoricalReplayRunner(
        run_id="three-unclocked", workflow=workflow, signals=signals,
        execution={**args["execution"], "strategySessionEntryLimit": POLICY,
                   "strategyNextOpenSchedule": {"schemaVersion": "strategy-next-observed-open.v1"}},
        start=start, end=start + timedelta(minutes=65),
    )
    out = asyncio.run(native.run([rows[:5], rows[5:]] if split else [rows], total_bars=13))
    assert len(out["tradeEvents"]) == 3
    assert all(trade["quantity"] == 1 for trade in out["tradeEvents"])
    assert out["causalEvidence"]["status"] == "PASS"


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("new_period", [False, True])
@pytest.mark.parametrize("limit_kind", ["daily", "session"])
def test_unclocked_signal_checks_capacity_at_actual_fill(monkeypatch, split, new_period, limit_kind):
    import test_next_observed_open as gap_fixture
    original = runner.HistoricalReplayRunner

    class LegacySignalRunner(original):
        def __init__(self, **kwargs):
            kwargs = deepcopy(kwargs)
            for signal in kwargs["signals"]:
                signal["metadata"].pop("nextBarOpenContract")
                signal["metadata"].pop("expectedNextBarOpenEpoch")
            if limit_kind == "session":
                kwargs["execution"]["strategySessionEntryLimit"] = {
                    **POLICY, "maxFilledEntriesPerSession": 1,
                }
            super().__init__(**kwargs)

    monkeypatch.setattr(runner, "HistoricalReplayRunner", LegacySignalRunner)
    # Real shared runner: an exhausted same session rejects the second order;
    # a gap into the next actual fill session admits it. No bar is invented.
    gap_fixture.test_count_limit_checked_at_actual_open_not_signal_period(limit_kind, new_period, split)
