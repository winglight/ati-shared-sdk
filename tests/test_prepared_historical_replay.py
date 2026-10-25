"""Prepared replay exercises real SDK workflow, economics, and causal admission.

The normalized workflow fixture is frozen JSON; this suite has no Cloud imports.
All bars are synthetic and replay requires no clients or credentials.
"""

from __future__ import annotations

import asyncio
import copy
import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ati_shared_sdk.common.historical_runtime import prepared


def fixture(kind="atr"):
    workflow = json.loads(
        (Path(__file__).parent / "fixtures" / "prepared_qqq_workflow.json").read_text()
    )
    workflow["runtimeSpecs"]["riskSpec"] = {
        "schemaVersion": "strategy-risk-overlay.v3",
        "rules": [],
    }
    rules = []
    if kind in {"atr", "stop_reentry"}:
        rules.append(
            {
                "ruleId": "stop",
                "layer": "risk",
                "semantic": "hard_stop.atr_multiple",
                "enabled": True,
                "triggerParams": {
                    "atrPeriod": 14,
                    "mode": "atr_multiple",
                    "unit": "atr",
                    "value": 1.5,
                },
            }
        )
    if kind == "partial":
        rules.extend(
            [
                {
                    "ruleId": "stop",
                    "layer": "risk",
                    "semantic": "hard_stop.fixed_points",
                    "enabled": True,
                    "triggerParams": {"mode": "fixed_points", "value": 2},
                },
                {
                    "ruleId": "partial",
                    "layer": "profit",
                    "semantic": "partial_take_profit.rr_ladder",
                    "enabled": True,
                    "triggerParams": {"levels": [{"atRR": 1, "closePercent": 0.5}]},
                },
            ]
        )
    if kind == "reverse":
        decision = next(n for n in workflow["nodes"] if n["type"] == "decision.signal_rule_engine")
        decision["config"]["direction"] = "long_short"
        decision["config"]["entryRules"] = [
            {
                "id": "long",
                "side": "long",
                "left": {"type": "bar", "field": "close"},
                "operator": "gt",
                "right": {"type": "bar", "field": "open"},
            },
            {
                "id": "short",
                "side": "short",
                "left": {"type": "bar", "field": "close"},
                "operator": "lt",
                "right": {"type": "bar", "field": "open"},
            },
        ]
        rules.append(
            {
                "ruleId": "reverse",
                "layer": "state",
                "semantic": "reverse_signal.reduce_then_close",
                "enabled": True,
                "triggerParams": {"policy": "close_immediately"},
            }
        )
    workflow["runtimeSpecs"]["eeSpec"] = {
        "schemaVersion": "strategy-exit-lifecycle.v3",
        "rules": rules,
    }
    start = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)
    rows = [
        dict(
            timestamp=(start + timedelta(minutes=5 * i)).isoformat(),
            open=100.0,
            high=102.0,
            low=99.0,
            close=101.0,
            volume=100.0,
            is_closed=True,
            symbol="QQQ",
            timeframe="5m",
        )
        for i in range(78)
    ]
    warmup = [
        {**rows[0], "timestamp": (start - timedelta(minutes=5 * i)).isoformat()}
        for i in reversed(range(1, 501))
    ]
    if kind == "partial":
        for row in rows[2:]:
            row.update(open=103.0, high=104.0, low=102.5, close=103.5)
    if kind == "stop_reentry":
        rows[3].update(low=90.0)
        rows[7].update(low=90.0)
    if kind == "reverse":
        for i, row in enumerate(rows):
            row["close"] = 101.0 if (i // 5) % 2 == 0 else 99.0
    return dict(
        workflow=workflow,
        execution={
            "initialCash": 100000.0,
            "defaultQuantity": 10.0 if kind == "partial" else 1.0,
            "feeProfileId": "fee_profile.ibkr_default.v1",
            "commissionModel": "IBKR_DEFAULT",
            "fillModel": "next_bar_open",
            "flattenAtEnd": True,
        },
        instrument={
            "symbol": "QQQ",
            "instrumentId": "265598",
            "assetClass": "etf",
            "currency": "USD",
            "pointValue": 1,
            "tickSize": 0.01,
        },
        bars=rows,
        warmup_bars=warmup,
        selected_at=start.isoformat(),
        session={
            "sessionOpen": start.isoformat(),
            "sessionClose": (start + timedelta(minutes=390)).isoformat(),
            "timeZone": "America/New_York",
            "calendarHash": "f" * 64,
        },
    )


def run(args, **kwargs):
    return prepared.run_prepared(
        **args, expected_manifest=prepared.prepared_manifest(**args), **kwargs
    )


@pytest.mark.parametrize("kind", ["atr", "partial", "stop_reentry", "reverse"])
def test_real_workflow_rounds(kind):
    args = fixture(kind)
    result = run(args)
    assert result["trades"] and result["positionFlat"]
    groups = {}
    for trade in result["trades"]:
        groups.setdefault(trade["positionGroupId"], []).append(trade)
    assert result["roundCount"] == len(groups)
    assert result["closedLotCount"] == len(result["trades"])
    for trades in groups.values():
        assert sum(t["quantity"] for t in trades) == pytest.approx(trades[0]["filledEntryQuantity"])
        assert [t["finalClose"] for t in trades] == [False] * (len(trades) - 1) + [True]
    if kind == "partial":
        assert result["closedLotCount"] > result["roundCount"]
    if kind in {"stop_reentry", "reverse"}:
        assert result["roundCount"] > 1
    if kind == "reverse":
        assert {t["side"] for t in result["trades"]} == {"LONG", "SHORT"}


@pytest.mark.parametrize(
    "key,value",
    [
        ("initialCash", float("nan")),
        ("initialCash", 0),
        ("initialCash", True),
        ("defaultQuantity", -5),
        ("defaultQuantity", float("nan")),
        ("commissionModel", "INVALID"),
        ("commissionPerContract", -100),
        ("feeProfileId", "unknown_profile"),
        ("currency", "EUR"),
        ("flattenAtEnd", False),
        ("fillModel", "bar_close"),
        ("fillModel", {"type": "next_bar_open", "unimplementedOption": True}),
        ("maxHoldingMinutes", 10),
        ("unsupportedExecutionField", True),
        ("allowPyramiding", 1),
        ("allowPyramiding", "true"),
        ("slippageModel", {"type": "INVALID", "ticks": 2}),
        ("slippageModel", {"type": "bps", "value": 100}),
        ("slippageModel", {"type": "fixed_ticks", "ticks": float("inf")}),
    ],
)
def test_invalid_execution_fails_closed(key, value):
    args = fixture()
    args["execution"][key] = value
    assert not prepared.capability(args["workflow"], args["execution"])["available"]
    with pytest.raises(ValueError):
        run(args)


@pytest.mark.parametrize(
    "kind", ["time_window_gate", "daily_trade_limit", "regime_filter_gate", "NOT_IMPLEMENTED"]
)
def test_missing_or_wrong_risk_context_fails_closed(kind):
    args = fixture()
    args["workflow"]["runtimeSpecs"]["riskSpec"]["rules"] = [
        {
            "ruleId": "bad",
            "ruleType": kind,
            "subjectScope": "strategy_portfolio",
            "phase": "continuous",
            "hardConstraint": True,
            "action": "block",
            "params": {
                "maxTradesPerDay": 1,
                "timezone": "America/New_York",
                "windows": [{"start": "00:00", "end": "00:01"}],
            },
        }
    ]
    assert not prepared.capability(args["workflow"], args["execution"])["available"]
    with pytest.raises(ValueError):
        run(args)


@pytest.mark.parametrize(
    "field",
    [
        "end",
        "availableAt",
        "available_at",
        "eventTime",
        "revisionAvailableAt",
        "revision_available_at",
        "futureObservationAlias",
    ],
)
def test_future_bar_observation_is_rejected(field):
    args = fixture()
    for row in args["bars"]:
        row[field] = (datetime.fromisoformat(row["timestamp"]) + timedelta(days=1)).isoformat()
    with pytest.raises(ValueError):
        run(args)


@pytest.mark.parametrize(
    "change",
    [
        "symbol",
        "timeframe",
        "tick",
        "session_timezone",
        "calendar_hash",
        "missing_bar",
        "duplicate_bar",
        "warmup_overlap",
        "insufficient_warmup",
    ],
)
def test_invalid_input_identity_or_window_is_rejected(change):
    args = fixture()
    if change == "symbol":
        args["bars"][0]["symbol"] = "AAPL"
    elif change == "timeframe":
        args["bars"][0]["timeframe"] = "1h"
    elif change == "tick":
        args["instrument"]["tickSize"] = -0.25
    elif change == "session_timezone":
        args["session"]["timeZone"] = "Asia/Tokyo"
    elif change == "calendar_hash":
        args["session"]["calendarHash"] = "not-a-hash"
    elif change == "missing_bar":
        args["bars"].pop(3)
    elif change == "duplicate_bar":
        args["bars"].insert(3, copy.deepcopy(args["bars"][3]))
    elif change == "insufficient_warmup":
        args["warmup_bars"] = []
    else:
        args["warmup_bars"][-1]["timestamp"] = (
            datetime.fromisoformat(args["selected_at"]) - timedelta(seconds=1)
        ).isoformat()
    with pytest.raises(ValueError):
        run(args)


def test_manifest_tamper_rejected_and_inputs_remain_unchanged():
    args = fixture()
    before = copy.deepcopy(args)
    result = run(args)
    assert args == before
    manifest = prepared.prepared_manifest(**args)
    args["bars"][0]["volume"] += 1
    with pytest.raises(ValueError, match="prepared_manifest_mismatch"):
        prepared.run_prepared(**args, expected_manifest=manifest)
    assert result["preparedHash"] == manifest["preparedHash"]


def test_explicit_fees_and_slippage_change_real_economics():
    args = fixture()
    original = run(args)
    args["execution"].update(
        commissionPerContract=2,
        slippageModel={"type": "fixed_ticks", "ticks": 3, "tickSize": 0.01},
    )
    result = run(args)
    assert result["netPnl"] < original["netPnl"]
    assert result["trades"][0]["entryPrice"] > original["trades"][0]["entryPrice"]
    assert result["trades"][0]["exitPrice"] < original["trades"][0]["exitPrice"]


def test_session_boundaries_require_exact_minutes():
    args = fixture()
    for key in ("sessionOpen", "sessionClose"):
        args["session"][key] = (
            datetime.fromisoformat(args["session"][key]) + timedelta(seconds=1)
        ).isoformat()
    args["selected_at"] = args["session"]["sessionOpen"]
    for row in args["bars"] + args["warmup_bars"]:
        row["timestamp"] = (
            datetime.fromisoformat(row["timestamp"]) + timedelta(seconds=1)
        ).isoformat()
    with pytest.raises(ValueError):
        run(args)


@pytest.mark.parametrize("kind", ["time_window_gate", "daily_trade_limit"])
def test_supported_risk_rules_restrict_actual_fills(kind):
    args = fixture("stop_reentry")
    unrestricted = run(args)
    args["workflow"]["runtimeSpecs"]["riskSpec"]["rules"] = [
        {
            "ruleId": "limit",
            "ruleType": kind,
            "subjectScope": "strategy_portfolio",
            "phase": "pre_trade",
            "hardConstraint": True,
            "action": "block",
            "params": {"maxTradesPerDay": 1}
            if kind == "daily_trade_limit"
            else {"timezone": "America/New_York", "windows": [{"start": "00:00", "end": "00:01"}]},
        }
    ]
    assert prepared.capability(args["workflow"], args["execution"])["available"]
    restricted = run(args)
    assert unrestricted["roundCount"] > restricted["roundCount"]
    assert restricted["roundCount"] == (1 if kind == "daily_trade_limit" else 0)


def test_cancellation_during_active_replay_stops_worker(monkeypatch):
    args = fixture()
    cancellation, replay_started, release = threading.Event(), threading.Event(), threading.Event()
    original = prepared._PreparedOwner._check_cancel
    calls = 0

    def checkpoint(owner):
        nonlocal calls
        calls += 1
        if calls == 2:
            # Synchronize a real replay checkpoint, rather than racing against
            # a synthetic duration or cancelling before execution has begun.
            replay_started.set()
            assert release.wait(timeout=5)
        original(owner)

    monkeypatch.setattr(prepared._PreparedOwner, "_check_cancel", checkpoint)

    async def scenario():
        pending = asyncio.create_task(asyncio.to_thread(run, args, cancellation=cancellation))
        try:
            assert await asyncio.to_thread(replay_started.wait, 5)
            cancellation.set()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending

    asyncio.run(scenario())
    assert calls >= 2


def test_worker_thread_preserves_event_loop_responsiveness_and_cancel_before_run():
    args = fixture()
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(asyncio.CancelledError):
        run(args, cancellation=cancelled)

    async def scenario():
        # This is the production invocation shape: CPU replay in a worker thread.
        pending = asyncio.create_task(asyncio.to_thread(run, args))
        ticks = 0
        while not pending.done():
            ticks += 1
            await asyncio.sleep(0.001)
        result = await pending
        return ticks, result

    ticks, result = asyncio.run(scenario())
    assert ticks >= 2
    assert result["trades"]


def test_engine_digest_changes_with_numerical_dependency_version(monkeypatch):
    original = prepared.importlib.metadata.version
    prepared.engine_digest.cache_clear()
    before = prepared.engine_digest()
    monkeypatch.setattr(prepared.importlib.metadata, "version", lambda name: "test-upgrade" if name == "numpy" else original(name))
    prepared.engine_digest.cache_clear()
    try:
        assert prepared.engine_digest() != before
    finally:
        prepared.engine_digest.cache_clear()


def test_engine_digest_encodes_missing_optional_dependency(monkeypatch):
    original = prepared.importlib.metadata.version
    def version(name):
        if name == "numba":
            raise prepared.importlib.metadata.PackageNotFoundError(name)
        return original(name)
    monkeypatch.setattr(prepared.importlib.metadata, "version", version)
    prepared.engine_digest.cache_clear()
    try:
        absent = prepared.engine_digest()
        monkeypatch.setattr(prepared.importlib.metadata, "version", lambda name: "installed" if name == "numba" else version(name))
        prepared.engine_digest.cache_clear()
        assert prepared.engine_digest() != absent
    finally:
        prepared.engine_digest.cache_clear()


def test_engine_digest_fingerprints_selected_system_timezone(monkeypatch, tmp_path):
    timezone = tmp_path / "America/New_York"
    timezone.parent.mkdir()
    timezone.write_bytes(b"first-system-timezone")
    monkeypatch.setattr(prepared, "TZPATH", (str(tmp_path),))
    prepared.engine_digest.cache_clear()
    try:
        before = prepared.engine_digest()
        timezone.write_bytes(b"updated-system-timezone")
        prepared.engine_digest.cache_clear()
        assert prepared.engine_digest() != before
    finally:
        prepared.engine_digest.cache_clear()
