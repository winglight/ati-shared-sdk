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
