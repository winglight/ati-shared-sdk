from decimal import Decimal

import pytest

from ati_shared_sdk.common.accounting.performance import PerformanceLedger


def fill(identifier, side, effect=None, *, owner="owner-A", qty=1, links=(), **extra):
    return dict(
        adapter_execution_id=f"fill-{identifier}",
        order_id=str(identifier),
        adapter_id="ib",
        account="TEST",
        contract_fingerprint="conid:1",
        symbol="MNQ",
        sec_type="FUT",
        fill_time=f"2026-10-16T10:{identifier:02}:00Z",
        quantity=qty,
        price=100 + identifier,
        commission=0,
        currency="USD",
        commission_currency="USD",
        price_multiplier=2,
        side=side,
        position_effect=effect,
        metrics_owner_id=owner,
        entry_order_links=list(links),
        **extra,
    )


def link(order, qty=1):
    return {"order_id": str(order), "quantity": qty}


@pytest.mark.parametrize("opening_side,closing_side", [("BUY", "SELL"), ("SELL", "BUY")])
def test_explicit_open_survives_unresolved_history_without_false_entry_pnl(
    opening_side, closing_side
):
    rows = [
        fill(1, opening_side, "OPEN"),
        fill(2, closing_side, "CLOSE", links=[link(999)]),
        fill(3, closing_side, "OPEN", owner="owner-B"),
        fill(4, opening_side, "CLOSE", links=[link(3)], owner="owner-B"),
    ]
    ledger = PerformanceLedger(rows)
    entry = next(e for e in ledger.events if e["orderId"] == "3")
    assert entry["entryId"] is None and entry["gross"] == 0 and entry["owner"] == "owner-B"
    close = next(e for e in ledger.events if e["orderId"] == "4")
    assert close["entryId"] == "fill-3" and close["owner"] == "owner-B"
    assert {i["orderId"] for i in ledger.issues} == {"2"}
    assert {i["code"] for i in ledger.issues} == {"UNRESOLVED_ENTRY_LINK", "MISSING_OPENING_LOT"}
    remaining = {
        lot.fill["orderId"]: lot.remaining for lots in ledger.lots.values() for lot in lots
    }
    assert remaining == {"1": Decimal(1), "3": Decimal(0)}
    snapshot = ledger.snapshot()
    assert snapshot["quality"]["status"] == "INCOMPLETE"
    assert snapshot["metrics"]["netRealizedPnl"] is None
    assert PerformanceLedger(rows + rows).to_read_model() == ledger.to_read_model()


@pytest.mark.parametrize(
    "container,key",
    [
        ("root", "position_effect"),
        ("root", "positionEffect"),
        ("metadata", "position_effect"),
        ("metadata", "positionEffect"),
    ],
)
def test_authored_open_intent_wins_over_derived_close_and_stale_links(container, key):
    payload = {key: "OPEN"} if container == "root" else {"metadata": {key: "OPEN"}}
    payload.setdefault("metadata", {})["close_position"] = True
    row = fill(2, "SELL", "CLOSE", raw_payload=payload, links=[link(1)], owner="owner-B")
    ledger = PerformanceLedger([fill(1, "BUY", "OPEN"), row])
    assert len([lot for lots in ledger.lots.values() for lot in lots if lot.remaining == 1]) == 2
    assert all(e["entryId"] is None and e["gross"] == 0 for e in ledger.events)
    assert any(i["code"] == "OPEN_WITH_ENTRY_LINKS" for i in ledger.issues)


def test_explicit_open_partial_fills_and_strict_linked_close_conserve_inventory():
    rows = [
        fill(1, "BUY", "OPEN", owner="owner-A", qty=2),
        fill(2, "SELL", "OPEN", owner="owner-B"),
        fill(3, "SELL", "OPEN", owner="owner-B"),
        fill(4, "BUY", "CLOSE", links=[link(2), link(3)], owner="owner-B"),
        fill(5, "BUY", "CLOSE", links=[link(2), link(3)], owner="owner-B"),
    ]
    rows[2]["order_id"] = "2"
    rows[3]["entry_order_links"] = [link(2, 2)]
    rows[4]["entry_order_links"] = [link(2, 2)]
    rows[4]["order_id"] = "4"
    ledger = PerformanceLedger(rows)
    assert not ledger.issues
    assert [e["entryId"] for e in ledger.events if e["orderId"] == "4"] == ["fill-2", "fill-3"]
    assert sum(lot.remaining for lots in ledger.lots.values() for lot in lots) == 2
    assert all(e["owner"] == "owner-B" for e in ledger.events if e["orderId"] == "4")


@pytest.mark.parametrize("effect", [None, "", "UNKNOWN"])
def test_legacy_unknown_effect_keeps_reversal_netting(effect):
    ledger = PerformanceLedger([fill(1, "BUY", "OPEN"), fill(2, "SELL", effect, qty=2)])
    assert not ledger.issues
    closing = [e for e in ledger.events if e["entryId"] == "fill-1"]
    assert len(closing) == 1 and closing[0]["qty"] == 1
    assert sum(lot.remaining for lots in ledger.lots.values() for lot in lots) == 1


def test_explicit_close_unresolved_links_remain_strict_and_do_not_open_inventory():
    ledger = PerformanceLedger(
        [fill(1, "BUY", "OPEN"), fill(2, "SELL", "CLOSE", links=[link(999)])]
    )
    assert {i["code"] for i in ledger.issues} == {"UNRESOLVED_ENTRY_LINK", "MISSING_OPENING_LOT"}
    assert [
        (lot.fill["orderId"], lot.remaining) for lots in ledger.lots.values() for lot in lots
    ] == [("1", 1)]


@pytest.mark.parametrize("unknown", ["AUTO", "UNKNOWN", ""])
def test_unrecognized_payload_effect_cannot_mask_declared_close(unknown):
    ledger = PerformanceLedger([fill(1, "SELL", "CLOSE", raw_payload={"positionEffect": unknown})])
    assert [i["code"] for i in ledger.issues] == ["MISSING_OPENING_LOT"]
    assert not any(lots for lots in ledger.lots.values())
    assert ledger.snapshot()["quality"]["status"] == "INCOMPLETE"


def test_unrecognized_outer_effect_does_not_mask_authored_metadata_open():
    ledger = PerformanceLedger(
        [
            fill(1, "BUY", "OPEN"),
            fill(
                2,
                "SELL",
                "CLOSE",
                raw_payload={"positionEffect": "AUTO", "metadata": {"positionEffect": "OPEN"}},
            ),
        ]
    )
    assert not ledger.issues
    assert all(e["entryId"] is None and e["gross"] == 0 for e in ledger.events)
    assert sum(lot.remaining for lots in ledger.lots.values() for lot in lots) == 2


@pytest.mark.parametrize(
    "opening_side,closing_side,position", [("BUY", "SELL", 2), ("SELL", "BUY", -2)]
)
@pytest.mark.parametrize("qty", [1, 2, 3])
def test_authored_open_with_opposing_prefill_evidence_preserves_execution_netting(
    opening_side, closing_side, position, qty
):
    rows = [
        fill(1, opening_side, "OPEN", qty=2),
        fill(
            2,
            closing_side,
            "CLOSE",
            qty=qty,
            raw_payload={"positionEffect": "OPEN", "current_position": position},
        ),
    ]
    ledger = PerformanceLedger(rows)
    assert not ledger.issues
    closed = [e for e in ledger.events if e["entryId"] == "fill-1"]
    assert len(closed) == 1 and closed[0]["qty"] == min(2, qty)
    assert closed[0]["gross"] == (2 if position > 0 else -2) * min(2, qty)
    assert sum(lot.remaining for lots in ledger.lots.values() for lot in lots) == abs(2 - qty)


@pytest.mark.parametrize("hint", [None, 0, -1, "NaN", "Infinity", "-Infinity"])
def test_no_usable_opposite_hint_keeps_explicit_open_protection(hint):
    ledger = PerformanceLedger(
        [fill(1, "BUY", "OPEN"), fill(2, "SELL", "OPEN", raw_payload={"current_position": hint})]
    )
    assert not ledger.issues
    assert all(e["entryId"] is None for e in ledger.events)
    assert sum(lot.remaining for lots in ledger.lots.values() for lot in lots) == 2


def test_authored_reverse_precedes_derived_close():
    ledger = PerformanceLedger(
        [
            fill(1, "BUY", "OPEN"),
            fill(2, "SELL", "CLOSE", qty=2, raw_payload={"positionEffect": "REVERSE"}),
        ]
    )
    assert not ledger.issues
    assert [e["qty"] for e in ledger.events if e["entryId"] == "fill-1"] == [1]
    assert sum(lot.remaining for lots in ledger.lots.values() for lot in lots) == 1


def test_opposing_prefill_hint_does_not_bypass_strict_entry_links():
    ledger = PerformanceLedger(
        [
            fill(1, "BUY", "OPEN"),
            fill(2, "SELL", "OPEN", links=[link(999)], raw_payload={"current_position": 1}),
        ]
    )
    assert {i["code"] for i in ledger.issues} == {"UNRESOLVED_ENTRY_LINK", "MISSING_OPENING_LOT"}
    assert [
        (lot.fill["orderId"], lot.remaining) for lots in ledger.lots.values() for lot in lots
    ] == [("1", 1)]


def test_stale_opposite_hint_is_hard_ambiguity_not_fabricated_reversal():
    ledger = PerformanceLedger(
        [fill(1, "BUY", "OPEN"), fill(2, "SELL", "OPEN", qty=2, raw_payload={"position": 3})]
    )
    assert {i["code"] for i in ledger.issues} == {"POSITION_EFFECT_EVIDENCE_CONFLICT"}
    assert sum(lot.remaining for lots in ledger.lots.values() for lot in lots) == 1
    assert ledger.snapshot()["quality"]["status"] == "INCOMPLETE"


def test_opposing_prefill_evidence_tracks_multiple_execution_fills_once():
    rows = [
        fill(1, "BUY", "OPEN", qty=2),
        fill(2, "SELL", "OPEN", raw_payload={"position": 2}),
        fill(3, "SELL", "OPEN", qty=2, raw_payload={"position": 2}),
    ]
    rows[2]["order_id"] = "2"
    ledger = PerformanceLedger(rows)
    assert not ledger.issues
    assert sum(e["qty"] for e in ledger.events if e["entryId"] == "fill-1") == 2
    assert sum(lot.remaining for lots in ledger.lots.values() for lot in lots) == 1


def test_hint_consumption_isolated_across_accounts_with_same_root_order():
    rows = []
    for account, offset in [("A", 0), ("B", 10)]:
        opening = fill(1 + offset, "BUY", "OPEN", qty=2)
        closing = fill(2 + offset, "SELL", "OPEN", raw_payload={"position": 2})
        opening["account"] = closing["account"] = account
        closing["order_id"] = "shared-root"
        rows.extend([opening, closing])
    ledger = PerformanceLedger(rows)
    assert not ledger.issues
    assert sum(e["qty"] for e in ledger.events if e["entryId"]) == 2
