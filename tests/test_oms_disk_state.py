import sqlite3

import pytest
from ati_shared_sdk.common.oms_replay_state import (
    _Owner,
    stream_single_asset_oms_parity,
)
from ati_shared_sdk.common.single_asset_oms import (
    project_single_asset_oms_parity_state,
    register_order_intent_v2,
    replay_single_asset_oms_lifecycle,
)
from test_oms_external_replay import _event, _intent, _state


def fixture():
    intents = [
        _intent(suffix="a", side="BUY", quantity="2"),
        _intent(
            suffix="b",
            side="SELL",
            quantity="2",
            reduce_only=True,
            available_at="2026-08-02T00:00:05Z",
        ),
    ]
    events = [
        _event(
            suffix="a1",
            order_suffix="a",
            event_type="FILL",
            available_at="2026-08-02T00:00:02Z",
            quantity="1",
            price="100",
            fee="1",
        ),
        _event(
            suffix="a2",
            order_suffix="a",
            event_type="FILL",
            available_at="2026-08-02T00:00:03Z",
            quantity="1",
            price="102",
            fee="1",
        ),
        _event(
            suffix="b1",
            order_suffix="b",
            event_type="FILL",
            available_at="2026-08-02T00:00:06Z",
            quantity="2",
            price="105",
            fee="1",
        ),
    ]
    # Exact duplicate identities prove the full history remains available.
    events.insert(1, events[0])
    return intents, events


def test_disk_projection_exact_original_including_all_history(tmp_path):
    i, e = fixture()
    initial = _state()
    before = initial.model_dump()
    expected = project_single_asset_oms_parity_state(
        replay_single_asset_oms_lifecycle(initial, intents=i, events=e)
    )
    with stream_single_asset_oms_parity(
        initial, intents=iter(i), events=iter(e)
    ) as actual:
        material = {
            **actual,
            "orders": list(actual["orders"]),
            "processedCommandIds": list(actual["processedCommandIds"]),
        }
        assert material == expected
        assert list(actual["orders"]) == material["orders"]
    assert initial.model_dump() == before and list(tmp_path.iterdir()) == []


def test_transition_sql_failure_rolls_back_orders_hashes_and_scalars(monkeypatch):
    db = sqlite3.connect(":memory:")
    try:
        owner = _Owner(db, _state())
        state = owner.state
        original = owner.put

        def fail(field, key, value):
            if field == "command_hashes":
                raise RuntimeError("storage failed")
            return original(field, key, value)

        monkeypatch.setattr(owner, "put", fail)
        with pytest.raises(RuntimeError):
            register_order_intent_v2(
                state, _intent(suffix="a", side="BUY", quantity="1")
            )
        assert (
            owner.state is state
            and len(state.orders) == len(state.command_hashes) == 0
            and state.state_version == 0
        )
        monkeypatch.setattr(owner, "put", original)
        updated = register_order_intent_v2(
            state, _intent(suffix="a", side="BUY", quantity="1")
        )
        assert updated.state_version == 1 and len(updated.orders) == 1
    finally:
        db.close()


def test_conflicting_duplicate_fails_and_cleans_all_storage(tmp_path):
    i, e = fixture()
    e.append(e[-1].model_copy(update={"fill_price_decimal": "999"}))
    with (
        pytest.raises(ValueError, match="different content"),
        stream_single_asset_oms_parity(_state(), intents=i, events=e),
    ):
        pytest.fail("must not expose partial projection")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "kind", ["ORDER_ACCEPTED", "ORDER_REJECTED", "ORDER_CANCELLED", "FILL"]
)
def test_all_event_types_preserve_original_projection(kind):
    i = [_intent(suffix="a", side="BUY", quantity="2")]
    kw = {"quantity": "1", "price": "99", "fee": "0.3"} if kind == "FILL" else {}
    e = [
        _event(
            suffix="a",
            order_suffix="a",
            event_type=kind,
            available_at="2026-08-02T00:00:02Z",
            **kw,
        )
    ]
    expected = project_single_asset_oms_parity_state(
        replay_single_asset_oms_lifecycle(_state(), intents=i, events=e)
    )
    with stream_single_asset_oms_parity(_state(), intents=i, events=e) as actual:
        assert {
            **actual,
            "orders": list(actual["orders"]),
            "processedCommandIds": list(actual["processedCommandIds"]),
        } == expected


@pytest.mark.parametrize(
    "case", ["overfill", "reduce_flat", "wrong_owner", "unknown_order"]
)
def test_original_validation_still_rejects(case, tmp_path):
    i = [_intent(suffix="a", side="BUY", quantity="1")]
    e = [
        _event(
            suffix="a",
            order_suffix="a",
            event_type="FILL",
            available_at="2026-08-02T00:00:02Z",
            quantity="2" if case == "overfill" else "1",
            price="99",
        )
    ]
    if case == "reduce_flat":
        i[0] = i[0].model_copy(update={"reduce_only": True})
    if case == "wrong_owner":
        i[0] = i[0].model_copy(update={"position_group_id": "other"})
    if case == "unknown_order":
        e[0] = e[0].model_copy(update={"client_order_id": "other"})
    with pytest.raises(ValueError) as original:
        replay_single_asset_oms_lifecycle(_state(), intents=i, events=e)
    with (
        pytest.raises(ValueError) as streamed,
        stream_single_asset_oms_parity(_state(), intents=i, events=e),
    ):
        pytest.fail("partial")
    assert str(streamed.value) == str(original.value)
    assert list(tmp_path.iterdir()) == []


def test_reversal_and_nonempty_initial_snapshot_preserve_all_prior_history():
    i = [_intent(suffix="a", side="BUY", quantity="1")]
    e = [
        _event(
            suffix="a",
            order_suffix="a",
            event_type="FILL",
            available_at="2026-08-02T00:00:02Z",
            quantity="1",
            price="100",
            fee="1",
        )
    ]
    initial = replay_single_asset_oms_lifecycle(_state(), intents=i, events=e)
    before = initial.model_dump()
    later = [
        _intent(
            suffix="b", side="SELL", quantity="3", available_at="2026-08-02T00:00:03Z"
        )
    ]
    fills = [
        _event(
            suffix="b",
            order_suffix="b",
            event_type="FILL",
            available_at="2026-08-02T00:00:04Z",
            quantity="3",
            price="110",
            fee="2",
        )
    ]
    expected = project_single_asset_oms_parity_state(
        replay_single_asset_oms_lifecycle(initial, intents=later, events=fills)
    )
    with stream_single_asset_oms_parity(initial, intents=later, events=fills) as p:
        assert {
            **p,
            "orders": list(p["orders"]),
            "processedCommandIds": list(p["processedCommandIds"]),
        } == expected
        assert p["processedFillCount"] == 2 and len(p["orders"]) == 2
    assert initial.model_dump() == before


def test_stream_consumer_cancellation_cleans_state_and_sort_stores(tmp_path):
    import asyncio

    i, e = fixture()
    with (
        pytest.raises(asyncio.CancelledError),
        stream_single_asset_oms_parity(_state(), intents=i, events=e) as p,
    ):
        assert next(iter(p["orders"]))
        raise asyncio.CancelledError()
    assert list(tmp_path.iterdir()) == []


@pytest.fixture(autouse=True)
def disk_root(monkeypatch, tmp_path):
    import ati_shared_sdk.common.oms_replay_order as order
    import ati_shared_sdk.common.oms_replay_state as state

    monkeypatch.setattr(order, "_event_temp_root", lambda: str(tmp_path))
    monkeypatch.setattr(state, "_event_temp_root", lambda: str(tmp_path))
