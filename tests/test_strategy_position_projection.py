"""Executable ownership starts at the current physical episode, not old PNL residue."""
import pytest
from ati_shared_sdk.common.accounting.performance import PerformanceLedger
from test_performance_explicit_open import fill, link


def active(ledger, quantity):
    return ledger.active_strategy_positions(account="TEST", instrument="conid:1", quantity=quantity)


def test_verified_flat_and_new_episode_exclude_unresolved_historical_lots():
    history = [fill(1, "BUY", "OPEN"), fill(2, "SELL", "CLOSE", links=[link(999)])]
    ledger = PerformanceLedger(history)
    assert ledger.open_strategy_positions()  # Historical evidence remains unchanged.
    assert active(ledger, 0) == []
    new = PerformanceLedger([*history, fill(3, "BUY", "OPEN", owner="owner-B", qty=2)])
    positions = active(new, 2)
    assert [(p["ownerId"], p["quantity"], p["issues"]) for p in positions] == [("owner-B", "2", [])]
    assert positions[0]["entryLinks"] == [{"order_id": "3", "quantity": "2"}]


def test_current_episode_keeps_both_owners_after_scale_in_and_partial_close():
    ledger = PerformanceLedger([fill(1, "BUY", "OPEN", owner="owner-A"),
        fill(2, "BUY", "OPEN", owner="owner-B", qty=2),
        fill(3, "BUY", "OPEN", owner="owner-A"),
        fill(4, "SELL", "REDUCE", owner="owner-B", qty=1, links=[link(2)])])
    rows = active(ledger, 3)
    assert {p["ownerId"]:p["quantity"] for p in rows} == {"owner-A":"2", "owner-B":"1"}
    assert all(not p["issues"] for p in rows)


def test_missing_execution_boundary_cannot_borrow_an_older_owner():
    with pytest.raises(ValueError, match="flat_boundary_unavailable"):
        active(PerformanceLedger([fill(1, "BUY", "OPEN")]), 2)


def test_conflicting_execution_is_preserved_inside_the_selected_episode():
    row = fill(1, "BUY", "OPEN")
    rows = active(PerformanceLedger([row, {**row,"price":999}]), 1)
    assert "CONFLICTING_EXECUTION_ID" in rows[0]["issues"]


def misattributed_manual_fill(identifier=3, *, raw_payload=None, native_effect="O", owner="MANUAL", **extra):
    row = fill(identifier, "SELL", "CLOSE", owner="spec-deployment:6",
        order_source="manual", strategy_name="Old Strategy", raw_payload=raw_payload or {},
        adapter_metadata={"native": {"openClose": native_effect}, "extensions": {"accounting": {
            "ownership": {"ownerId": owner, "deploymentId": None, "entryLinks": []},
            "executionEvidence": {"sourceExecutionId": f"fill-{identifier}", "account": "TEST", "contractId": 1},
        }}}, **extra)
    return {**row, "adapter_id": "ibkr_paper"}


def test_live_episode_recovers_manual_entry_from_frozen_execution_without_rewriting_history():
    entry = misattributed_manual_fill()
    next_fill = misattributed_manual_fill(4)
    next_fill["order_id"] = entry["order_id"]
    ledger = PerformanceLedger([{**fill(1, "BUY", "OPEN"), "adapter_id": "ibkr_paper"},
        {**fill(2, "SELL", "CLOSE", links=[link(999)]), "adapter_id": "ibkr_paper"}, entry, next_fill])
    history = ledger.to_read_model()

    [position] = active(ledger, -2)
    assert position["ownerId"] == "MANUAL" and position["strategyName"] == "Manual"
    assert position["side"] == "SHORT" and position["quantity"] == "2"
    assert position["issues"] == []
    assert position["entryLinks"] == [{"order_id": "3", "quantity": "2"}]
    [original] = active(PerformanceLedger([{**row, "position_effect": "OPEN"} for row in (entry, next_fill)]), -2)
    assert position["positionId"] == original["positionId"]
    assert ledger.to_read_model() == history


@pytest.mark.parametrize("overrides", [
    {"raw_payload": {"positionEffect": "CLOSE"}},
    {"raw_payload": {"metadata": {"close_position": True}}},
    {"native_effect": "C"},
    {"owner": "spec-deployment:6"},
    {"reduce_only": True},
])
def test_flat_boundary_cannot_override_explicit_close_or_unverified_manual_ownership(overrides):
    ledger = PerformanceLedger([misattributed_manual_fill(**overrides)])
    assert active(ledger, -1) == []
