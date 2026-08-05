from ati_shared_sdk.common.order_lifecycle import (
    advance_pending_entry_order,
    advance_pending_exit_order,
    create_pending_entry_order,
    create_pending_exit_order,
)


def test_pending_entry_ids_and_rejection_are_deterministic() -> None:
    signal = {"symbol": "ABC", "action": "BUY", "quantity": 2}
    first, _ = create_pending_entry_order(
        signal,
        order_spec={"defaults": {"orderType": "MKT"}},
        bar_index=3,
        timestamp="2026-01-01T10:00:00Z",
    )
    second, _ = create_pending_entry_order(
        signal,
        order_spec={"defaults": {"orderType": "MKT"}},
        bar_index=3,
        timestamp="2026-01-01T10:00:00Z",
    )

    assert first.order_id == second.order_id
    first, event = advance_pending_entry_order(
        first,
        {"timestamp": "2026-01-01T10:01:00Z", "open": 100},
        bar_index=4,
        risk_decisions=[{"action": "REJECT_PENDING_ORDER", "reason": "fixture reject"}],
    )
    assert first.state == "REJECTED"
    assert event is not None and event.reason == "fixture reject"


def test_pending_exit_partial_fill_preserves_owner_until_full_fill() -> None:
    position = {
        "symbol": "ABC",
        "side": "LONG",
        "quantity": 2,
        "ownerRouteKey": "A",
        "entryRouteEpisodeId": "episode-a",
    }
    pending, _ = create_pending_exit_order(
        position,
        {"action": "SELL", "intent": "EXIT"},
        order_spec={"defaults": {"orderType": "MKT"}},
        bar_index=5,
        timestamp="2026-01-01T10:05:00Z",
    )

    pending, partial = advance_pending_exit_order(
        pending,
        {"timestamp": "2026-01-01T10:06:00Z", "open": 101},
        bar_index=6,
        fill_quantity=1,
    )
    assert pending.state == "PARTIALLY_FILLED"
    assert pending.remaining_quantity == 1
    assert pending.owner_route_key == "A"
    assert partial is not None and partial.trace["remainingQuantity"] == 1

    pending, filled = advance_pending_exit_order(
        pending,
        {"timestamp": "2026-01-01T10:07:00Z", "open": 102},
        bar_index=7,
    )
    assert pending.state == "FILLED"
    assert pending.remaining_quantity == 0
    assert filled is not None and filled.trace["remainingQuantity"] == 0


def test_pending_exit_rejection_keeps_owner_metadata() -> None:
    pending, _ = create_pending_exit_order(
        {
            "symbol": "ABC",
            "side": "SHORT",
            "quantity": 1,
            "ownerRouteKey": "B",
            "entryRouteEpisodeId": "episode-b",
        },
        {"action": "BUY", "intent": "EXIT"},
        order_spec={"defaults": {"orderType": "MKT"}},
        bar_index=1,
        timestamp="2026-01-01T10:00:00Z",
    )
    pending, event = advance_pending_exit_order(
        pending,
        {"timestamp": "2026-01-01T10:01:00Z", "open": 99},
        bar_index=2,
        risk_decisions=[{"action": "REJECT_ORDER"}],
    )
    assert pending.state == "REJECTED"
    assert pending.owner_route_key == "B"
    assert event is not None and event.type == "order.exit.rejected"
