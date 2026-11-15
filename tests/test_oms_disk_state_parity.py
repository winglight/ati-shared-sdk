import random
import sqlite3

import pytest
from ati_shared_sdk.common.oms_replay_state import (
    _Owner,
    stream_single_asset_oms_parity,
)
from ati_shared_sdk.common.runtime_parity_stream import StreamedRuntimeParityPayload
from ati_shared_sdk.common.single_asset_oms import (
    project_single_asset_oms_parity_state,
    register_order_intent_v2,
    replay_single_asset_oms_lifecycle,
)
from test_oms_external_replay import _event, _intent, _state


@pytest.mark.parametrize("seed", range(8))
def test_independent_random_partial_fills_and_full_history(seed, tmp_path, monkeypatch):
    import ati_shared_sdk.common.oms_replay_order as order
    import ati_shared_sdk.common.oms_replay_state as storage

    monkeypatch.setattr(storage, "_event_temp_root", lambda: str(tmp_path))
    monkeypatch.setattr(order, "_event_temp_root", lambda: str(tmp_path))
    rng = random.Random(seed)
    intents = []
    events = []
    for n in range(5):
        base = n * 10
        clock = lambda t: f"2026-08-02T00:00:{t:02d}Z"
        for side, offset, reduce in [("BUY", 0, False), ("SELL", 4, True)]:
            suffix = f"{n}-{side}"
            intents.append(
                _intent(
                    suffix=suffix,
                    side=side,
                    quantity="2",
                    reduce_only=reduce,
                    available_at=clock(base + offset),
                )
            )
            for j in (1, 2):
                e = _event(
                    suffix=f"{suffix}-{j}",
                    order_suffix=suffix,
                    event_type="FILL",
                    quantity="1",
                    price=str(rng.randint(90, 110)),
                    fee="0.1",
                    available_at=clock(base + offset + j),
                )
                events.extend([e, e])
    rng.shuffle(intents)
    rng.shuffle(events)
    expected = project_single_asset_oms_parity_state(
        replay_single_asset_oms_lifecycle(_state(), intents=intents, events=events)
    )
    with stream_single_asset_oms_parity(
        _state(), intents=intents, events=events
    ) as projection:
        actual = StreamedRuntimeParityPayload(projection)
        assert actual == StreamedRuntimeParityPayload(expected)
        assert len(projection["orders"]) == 10
        assert projection["processedFillCount"] == 20
        lazy = projection["orders"]
    assert list(tmp_path.iterdir()) == []
    with pytest.raises(sqlite3.ProgrammingError):
        list(lazy)


def test_stale_state_cannot_write_shared_owner():
    db = sqlite3.connect(":memory:")
    try:
        owner = _Owner(db, _state())
        old = owner.state
        register_order_intent_v2(old, _intent(suffix="a", side="BUY", quantity="1"))
        with pytest.raises(ValueError, match="stale"):
            register_order_intent_v2(old, _intent(suffix="b", side="BUY", quantity="1"))
        assert list(owner.state.orders) == ["client-order:a"]
    finally:
        db.close()
