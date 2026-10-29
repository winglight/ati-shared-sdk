"""Native one-contract reservation ownership; no broker, data request or research job."""

from dataclasses import replace
from types import SimpleNamespace
import copy
import pickle

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.historical_runtime.entry_capacity import (
    EntryCapacityLedger,
    EntryCapacityScope,
    HistoricalEntryCapacitySpec,
)


def spec(maximum=2):
    return HistoricalEntryCapacitySpec(
        schemaVersion="historical-entry-capacity.v1",
        maxConcurrentEntries=maximum,
        perEntryQuantity=1,
        directionPolicy="single_direction",
        oppositeSignalPolicy="close_only_when_enabled",
    )


def ledger(maximum=2):
    contract = spec(maximum)
    scope = EntryCapacityScope("run", "a" * 64, "b" * 64, "MNQ", "5m", contract.content_hash(), "c"*64)
    return EntryCapacityLedger(scope, contract)


def reserve(book, identity, side="long"):
    pending = SimpleNamespace(
        order_id=identity, symbol="MNQ", quantity=1.0, side="BUY" if side == "long" else "SELL"
    )
    return book.reserve(identity, side=side, identity_hash=identity, pending_order=pending)


def position(side="LONG", context=None):
    return SimpleNamespace(
        symbol="MNQ", quantity=1.0, side=side, ee_context=context if context is not None else {}
    )


@pytest.mark.parametrize("maximum", [1, 2, 5])
def test_open_lots_and_pending_entries_share_the_same_capacity(maximum):
    book = ledger(maximum)
    for i in range(maximum):
        order = str(i)
        reserve(book, order)
        if i % 2 == 0:
            book.apply_fill(order, fill_ref="fill-" + order, position=position())
    assert book.occupied_entries == maximum
    assert len(book.open_positions) + len(book.pending_entries) == maximum
    before = pickle.dumps(book)
    with pytest.raises(ValueError, match="CAPACITY_FULL"):
        reserve(book, "overflow")
    assert pickle.dumps(book) == before
    assert all(p.quantity == 1 for p in book.open_positions)


@pytest.mark.parametrize("value", [True, False, 1.0, 2.0, "2", 0, 3, 100, None])
def test_contract_never_coerces_or_invents_capacity(value):
    body = spec().model_dump(by_alias=True)
    body["maxConcurrentEntries"] = value
    with pytest.raises(ValidationError):
        HistoricalEntryCapacitySpec.model_validate(body)


def test_duplicate_fill_after_close_cannot_reopen_or_consume_capacity():
    book = ledger()
    reserve(book, "one")
    p = position()
    book.apply_fill("one", fill_ref="fill-one", position=p)
    assert book.apply_fill("one", fill_ref="fill-one", position=p).position is p
    assert book.apply_closed_lot("one", exit_ref="close-one") is True
    assert book.apply_closed_lot("one", exit_ref="close-one") is False
    assert book.apply_fill("one", fill_ref="fill-one", position=p) is None
    assert reserve(book, "one") is None
    assert book.occupied_entries == 0


def test_pending_exit_keeps_its_slot_until_real_flattening():
    book = ledger(1)
    lot = reserve(book, "one")
    book.apply_fill("one", fill_ref="fill", position=position())
    lot.pending_exit_order = object()
    assert book.admission_reason("long") == "CAPACITY_FULL"
    assert book.release_pending("one", terminal_state="CANCELLED") is False
    assert book.occupied_entries == 1
    book.apply_closed_lot("one", exit_ref="actual-close")
    assert book.admission_reason("long") is None


def test_pending_cancel_is_idempotent_and_late_cancel_cannot_release_filled_lot():
    book = ledger()
    reserve(book, "one")
    assert book.release_pending("one", terminal_state="CANCELLED") is True
    assert book.release_pending("one", terminal_state="CANCELLED") is False
    reserve(book, "two")
    book.apply_fill("two", fill_ref="fill", position=position())
    assert book.release_pending("two", terminal_state="CANCELLED") is False
    assert book.occupied_entries == 1


def test_opposing_reservation_is_rejected_without_netting_existing_lots():
    book = ledger(5)
    reserve(book, "one")
    book.apply_fill("one", fill_ref="fill", position=position())
    before = pickle.dumps(book)
    with pytest.raises(ValueError, match="DIRECTION_CONFLICT"):
        reserve(book, "opposite", "short")
    assert pickle.dumps(book) == before
    book.apply_closed_lot("one", exit_ref="close")
    reserve(book, "opposite", "short")
    assert book.direction == "short"


def test_lots_never_share_mutable_exit_engine_context():
    book = ledger()
    context = {"stop": 10}
    reserve(book, "one")
    reserve(book, "two")
    book.apply_fill("one", fill_ref="fill-one", position=position(context=context))
    with pytest.raises(ValueError, match="shared_ee_context"):
        book.apply_fill("two", fill_ref="fill-two", position=position(context=context))
    assert len(book.open_positions) == 1 and len(book.pending_entries) == 1
    book.apply_fill("two", fill_ref="fill-two", position=position(context={"stop": 20}))
    book.open_positions[0].ee_context["stop"] = 99
    assert book.open_positions[1].ee_context["stop"] == 20


@pytest.mark.parametrize("quantity", [0, 0.5, 2, True])
def test_one_contract_is_not_a_scaled_or_fractional_position(quantity):
    book = ledger()
    reserve(book, "one")
    p = position()
    p.quantity = quantity
    before = pickle.dumps(book)
    with pytest.raises(ValueError, match="one_contract_fill"):
        book.apply_fill("one", fill_ref="fill", position=p)
    assert pickle.dumps(book) == before


def test_checkpoint_preserves_all_lots_pending_exits_and_deduplication():
    book = ledger(5)
    for i in range(5):
        reserve(book, str(i))
    book.apply_fill("0", fill_ref="fill-0", position=position())
    book.lots["0"].pending_exit_order = {"orderId": "exit-0"}
    restored = pickle.loads(pickle.dumps(book))
    restored.validate_scope(book.scope, book.spec)
    assert restored.occupied_entries == 5 and len(restored.pending_entries) == 4
    assert restored.lots["0"].pending_exit_order == {"orderId": "exit-0"}
    assert restored.apply_fill("0", fill_ref="fill-0", position=position()).position.quantity == 1
    assert restored.occupied_entries == 5
    for changes in (
        {"run_id": "other"},
        {"workflow_hash": "c" * 64},
        {"request_hash": "c" * 64},
        {"symbol": "MES"},
        {"timeframe": "1m"},
    ):
        with pytest.raises(ValueError, match="checkpoint_scope_mismatch"):
            restored.validate_scope(replace(book.scope, **changes), book.spec)


def test_conflicting_order_or_fill_identity_cannot_reassign_another_lot():
    book = ledger()
    reserve(book, "one")
    reserve(book, "two")
    with pytest.raises(ValueError, match="order_identity_conflict"):
        book.reserve("one", side="short", identity_hash="one", pending_order=object())
    book.apply_fill("one", fill_ref="fill", position=position())
    before = copy.deepcopy(book)
    with pytest.raises(ValueError, match="fill_identity_conflict"):
        book.apply_fill("two", fill_ref="fill", position=position())
    assert book == before


def test_execution_contract_preserves_absence_and_freezes_explicit_capacity():
    from ati_shared_sdk.common.historical_runtime.models import HistoricalExecutionConfig
    old = HistoricalExecutionConfig(defaultQuantity=100)
    assert 'entryCapacitySpec' not in old.model_dump(mode='json', by_alias=True)
    assert 'entryCapacitySpec' not in old.model_dump(mode='json')
    configured=HistoricalExecutionConfig(defaultQuantity=1,entryCapacitySpec=spec(5))
    assert configured.model_dump(mode='json',by_alias=True)['entryCapacitySpec']==spec(5).model_dump(by_alias=True)
    for changes in ({'defaultQuantity':5},{'allowPyramiding':True}):
        with pytest.raises(ValidationError):
            HistoricalExecutionConfig(entryCapacitySpec=spec(5),**changes)
