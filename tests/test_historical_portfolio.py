"""Execute actual native lots and a shared cash/equity ledger without services."""

from copy import deepcopy
from datetime import datetime, timedelta
import asyncio
import json

import pytest

from ati_shared_sdk.common.historical_runtime.runner import HistoricalReplayRunner
from test_historical_entry_capacity import spec
from test_prepared_historical_replay import fixture


def run_portfolio(
    maximum=2,
    *,
    actions=None,
    execution=None,
    page_size=50,
    kind="none",
    bar_updates=None,
    stop_points=50,
):
    data = json.loads(json.dumps(fixture(kind)).replace("QQQ", "MNQ"))
    if kind == "none":
        data["workflow"]["runtimeSpecs"]["eeSpec"]["rules"] = [
            {
                "ruleId": "far-stop",
                "layer": "risk",
                "semantic": "hard_stop.fixed_points",
                "enabled": True,
                "triggerParams": {"mode": "fixed_points", "value": stop_points},
            }
        ]
    workflow, bars = data["workflow"], data["bars"]
    workflow["executionProfile"]["symbol"] = "MNQ"
    for node in workflow["nodes"]:
        if node["type"] == "source.market_bars":
            node["config"]["symbol"] = "MNQ"
    start = datetime.fromisoformat(bars[0]["timestamp"])
    # Keep every price range below the independent stop/target thresholds.
    bars = [
        dict(b, open=100 + i, high=100 + i, low=100 + i, close=100 + i)
        for i, b in enumerate(bars[:12])
    ]
    for index, values in (bar_updates or {}).items():
        bars[index].update(values)
    signals = [
        dict(
            timestamp=bars[i]["timestamp"],
            action=action,
            intent="OPEN",
            side=action,
            quantity=1,
            symbol="MNQ",
            producerNodeId=f"producer-{i}",
            routeKey="source",
        )
        for i, action in enumerate(actions or ["BUY"] * 8)
    ]
    config = {
        "entryCapacitySpec": spec(maximum).model_dump(by_alias=True),
        "fillModel": {"type": "next_bar_open"},
        "commissionPerContract": 0.6,
        **(execution or {}),
    }
    snapshots = []
    runner = HistoricalReplayRunner(
        run_id="portfolio",
        workflow=workflow,
        execution=config,
        start=start,
        end=start + timedelta(minutes=5 * len(bars)),
        signals=signals,
        step_observer=lambda bar, state: snapshots.append(deepcopy(state)),
    )
    result = asyncio.run(
        runner.run(
            [bars[i : i + page_size] for i in range(0, len(bars), page_size)], total_bars=len(bars)
        )
    )
    return runner, result, snapshots


@pytest.mark.parametrize("maximum", [1, 2, 5])
def test_real_lots_reach_capacity_and_settle_independently(maximum):
    runner, result, snapshots = run_portfolio(maximum)
    assert max(len(s["positions"]) for s in snapshots) == maximum
    assert max(s["occupiedEntries"] for s in snapshots) == maximum
    trades = result["tradeEvents"]
    assert len(trades) == maximum
    assert all(t["quantity"] == 1 for t in trades)
    assert len({t["entryOrder"]["nativeLotId"] for t in trades}) == maximum
    assert len({t["entryPrice"] for t in trades}) == maximum
    assert all(t["commission"] == 1.2 for t in trades)
    assert sum(t["pnl"] for t in trades) + 100000 == pytest.approx(
        runner.state.equity_curve[-1]["value"]
    )
    assert result["causalEvidence"]["status"] == "PASS"


@pytest.mark.parametrize("maximum", [2, 5])
@pytest.mark.parametrize("size", [1, 2, 3, 7])
def test_paging_preserves_every_trade_fee_and_final_equity(maximum, size):
    whole, result, _ = run_portfolio(maximum)
    paged, actual, _ = run_portfolio(maximum, page_size=size)
    assert actual["tradeEvents"] == result["tradeEvents"]
    assert actual["orderEvents"] == result["orderEvents"]
    assert actual["tradeMetrics"] == result["tradeMetrics"]
    assert paged.state.account_equity_path == whole.state.account_equity_path
    assert paged.state.daily_equity == whole.state.daily_equity


def test_opposite_entry_without_enabled_ee_cannot_hedge_or_reverse():
    _, result, snapshots = run_portfolio(5, actions=["BUY", "BUY", "SELL", "SELL", "BUY"])
    assert len(result["tradeEvents"]) == 3
    assert all(t["side"] == "LONG" for t in result["tradeEvents"])
    assert all(len({p["side"] for p in s["positions"]}) <= 1 for s in snapshots)


def test_enabled_reverse_ee_closes_each_lot_without_same_event_reverse_entry():
    _, result, snapshots = run_portfolio(5, actions=["BUY", "BUY", "SELL"], kind="reverse")
    trades = result["tradeEvents"]
    assert len(trades) == 2
    assert all(t["side"] == "LONG" for t in trades)
    assert len({t["exitTime"] for t in trades}) == 1
    assert all(t["exitReason"] != "flatten_at_end" for t in trades)
    assert snapshots[2]["pendingExit"] is True
    assert snapshots[2]["occupiedEntries"] == 2
    assert snapshots[3]["occupiedEntries"] == 0


def test_explicit_max_one_preserves_legacy_single_entry_economics():
    current, actual, _ = run_portfolio(1)
    baseline, expected, _ = run_portfolio(1, execution={"entryCapacitySpec": None})
    assert actual["tradeMetrics"] == expected["tradeMetrics"]
    assert actual["orderEvents"] == expected["orderEvents"]
    assert current.state.account_equity_path == baseline.state.account_equity_path
    assert current.state.daily_equity == baseline.state.daily_equity
    for observed, original in zip(actual["tradeEvents"], expected["tradeEvents"], strict=True):
        observed = deepcopy(observed)
        observed["entryOrder"].pop("nativeLotId")
        assert observed == original


def test_frozen_gross_leverage_counts_all_existing_lots_at_actual_fill():
    _, result, snapshots = run_portfolio(5, execution={"hardLimits": {"maxGrossLeverage": 0.005}})
    # MNQ point value is 2: two ~200-notional contracts fit a $500 cap.
    assert max(len(s["positions"]) for s in snapshots) == 2
    assert len(result["tradeEvents"]) == 2
    assert all(t["quantity"] == 1 for t in result["tradeEvents"])


def test_final_unfilled_entry_releases_its_reservation_without_a_synthetic_trade():
    _, result, snapshots = run_portfolio(5, actions=["HOLD"] * 11 + ["BUY"])
    assert result["tradeEvents"] == []
    # The observed final decision did reserve a slot. Native end-of-window
    # cancellation releases it; no next-bar fill or fee is invented.
    assert snapshots[-1]["pendingEntry"] is True
    assert result["orderEvents"][0]["historicalExecution"] == {
        "state": "CANCELLED",
        "reason": "end_of_window",
    }


def test_each_lot_uses_its_own_stop_price_and_closing_fee():
    _, result, snapshots = run_portfolio(
        2, actions=["BUY", "BUY"], stop_points=2, bar_updates={2: {"low": 100.0}}
    )
    trades = result["tradeEvents"]
    assert len(trades) == 2
    early = next(t for t in trades if t["entryPrice"] == 102.0)
    held = next(t for t in trades if t["entryPrice"] == 101.0)
    assert early["exitPrice"] == 100.0 and early["pnl"] == -5.2
    assert early["exitTime"] < held["exitTime"]
    assert held["exitReason"] == "flatten_at_end"
    assert early["commission"] == held["commission"] == 1.2
    assert snapshots[2]["positions"][0]["entryPrice"] == 101.0


@pytest.mark.parametrize("loss,expected", [
    (7., {102.: (100., "hard_stop"), 101.: (99.5, "account")}),
    (3., {102.: (100.75, "account"), 101.: (100.75, "account")}),
])
def test_nearer_independent_stop_precedes_only_a_more_distant_account_limit(loss, expected):
    _, result, _ = run_portfolio(2, actions=["BUY", "BUY"], stop_points=2,
        bar_updates={2: {"low": 98.}}, execution={"commissionPerContract": 0.,
            "hardLimits": {"maxDailyLossFraction": loss/100000}})
    assert len(result["tradeEvents"]) == 2
    for trade in result["tradeEvents"]:
        price, owner = expected[trade["entryPrice"]]
        assert trade["exitPrice"] == price
        if owner == "account":
            assert trade["eeRuleId"] == "optional.daily_loss_limit"
        else:
            assert trade["exitReason"] == "stop_loss"
    assert sum(t["pnl"] for t in result["tradeEvents"]) == -loss
