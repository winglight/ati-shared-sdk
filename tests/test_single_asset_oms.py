from __future__ import annotations

from copy import deepcopy

import pytest

from ati_shared_sdk.common.schemas import (
    OrderIntentV2,
    RuntimeMarkObservationV1,
    UnifiedRuntimeContractError,
    compute_runtime_contract_hash,
)
from ati_shared_sdk.common.single_asset_oms import (
    SingleAssetOmsEventV1,
    SingleAssetPortfolioStateV1,
    apply_single_asset_oms_event,
    create_single_asset_portfolio_state,
    project_single_asset_portfolio_dtos,
    project_single_asset_oms_pnl_parity,
    project_single_asset_oms_parity_state,
    register_order_intent_v2,
    replay_single_asset_oms_lifecycle,
)

HASH_A = "a" * 64


def _state():
    return create_single_asset_portfolio_state(
        state_id="state:single:001",
        run_id="run:001",
        deployment_id="deployment:paper:001",
        position_group_id="position-group:paper:mnq",
        instrument_id="future:MNQ:202609:CME",
        execution_target_id="execution-target:paper:001",
        event_time="2026-08-02T00:00:00Z",
    )


def _intent(
    *,
    suffix: str,
    side: str,
    quantity: str,
    reduce_only: bool = False,
    available_at: str = "2026-08-02T00:00:01Z",
) -> OrderIntentV2:
    return OrderIntentV2.model_validate(
        {
            "schemaVersion": "order-intent.v2",
            "intentId": f"order-intent:{suffix}",
            "commandId": f"command:{suffix}",
            "clientOrderId": f"client-order:{suffix}",
            "strategyIntentId": f"strategy-intent:{suffix}",
            "positionGroupId": "position-group:paper:mnq",
            "instrumentId": "future:MNQ:202609:CME",
            "executionTargetId": "execution-target:paper:001",
            "side": side,
            "quantityDecimal": quantity,
            "orderType": "MARKET",
            "timeInForce": "DAY",
            "reduceOnly": reduce_only,
            "riskDecisionId": f"risk-decision:{suffix}",
            "riskReservationId": f"risk-reservation:{suffix}",
            "executionPolicyId": "execution-policy:paper:001",
            "effectiveRuntimePlanHash": HASH_A,
            "eventTime": available_at,
            "availableAt": available_at,
        }
    )


def _event(
    *,
    suffix: str,
    order_suffix: str,
    event_type: str,
    available_at: str,
    quantity: str | None = None,
    price: str | None = None,
    fee: str = "0",
    price_multiplier: str = "1",
) -> SingleAssetOmsEventV1:
    payload = {
        "schemaVersion": "single-asset-oms-event.v1",
        "eventId": f"event:{suffix}",
        "eventType": event_type,
        "commandId": f"command:{order_suffix}",
        "clientOrderId": f"client-order:{order_suffix}",
        "instrumentId": "future:MNQ:202609:CME",
        "executionTargetId": "execution-target:paper:001",
        "eventTime": available_at,
        "availableAt": available_at,
    }
    if event_type == "FILL":
        payload.update(
            {
                "fillId": f"fill:{suffix}",
                "fillQuantityDecimal": quantity,
                "fillPriceDecimal": price,
                "feeDecimal": fee,
                "priceMultiplierDecimal": price_multiplier,
            }
        )
    return SingleAssetOmsEventV1.model_validate(payload)


def test_order_registration_and_events_are_idempotent() -> None:
    state = _state()
    intent = _intent(suffix="entry", side="BUY", quantity="2")

    registered = register_order_intent_v2(state, intent)
    duplicate_command = register_order_intent_v2(registered, intent)
    accepted = apply_single_asset_oms_event(
        registered,
        _event(
            suffix="accepted",
            order_suffix="entry",
            event_type="ORDER_ACCEPTED",
            available_at="2026-08-02T00:00:02Z",
        ),
    )
    duplicate_event = apply_single_asset_oms_event(
        accepted,
        _event(
            suffix="accepted",
            order_suffix="entry",
            event_type="ORDER_ACCEPTED",
            available_at="2026-08-02T00:00:02Z",
        ),
    )

    assert duplicate_command.compute_state_hash() == registered.compute_state_hash()
    assert duplicate_event.compute_state_hash() == accepted.compute_state_hash()
    assert accepted.orders["client-order:entry"].status == "ACCEPTED"


def test_partial_fills_and_close_compute_position_pnl_and_fees() -> None:
    state = register_order_intent_v2(_state(), _intent(suffix="entry", side="BUY", quantity="2"))
    state = apply_single_asset_oms_event(
        state,
        _event(
            suffix="fill-entry-1",
            order_suffix="entry",
            event_type="FILL",
            available_at="2026-08-02T00:00:02Z",
            quantity="1",
            price="100",
            fee="0.50",
        ),
    )
    state = apply_single_asset_oms_event(
        state,
        _event(
            suffix="fill-entry-2",
            order_suffix="entry",
            event_type="FILL",
            available_at="2026-08-02T00:00:03Z",
            quantity="1",
            price="102",
            fee="0.50",
        ),
    )
    state = register_order_intent_v2(
        state,
        _intent(
            suffix="exit",
            side="SELL",
            quantity="2",
            reduce_only=True,
            available_at="2026-08-02T00:00:04Z",
        ),
    )
    state = apply_single_asset_oms_event(
        state,
        _event(
            suffix="fill-exit",
            order_suffix="exit",
            event_type="FILL",
            available_at="2026-08-02T00:00:05Z",
            quantity="2",
            price="105",
            fee="1",
        ),
    )

    assert state.quantity_decimal == "0"
    assert state.average_price_decimal is None
    assert state.realized_pnl_decimal == "8"
    assert state.fees_decimal == "2"
    assert state.status == "FLAT"


def test_reversal_sets_new_average_to_reversal_fill_price() -> None:
    state = register_order_intent_v2(_state(), _intent(suffix="long", side="BUY", quantity="1"))
    state = apply_single_asset_oms_event(
        state,
        _event(
            suffix="fill-long",
            order_suffix="long",
            event_type="FILL",
            available_at="2026-08-02T00:00:02Z",
            quantity="1",
            price="100",
        ),
    )
    state = register_order_intent_v2(
        state,
        _intent(
            suffix="reverse",
            side="SELL",
            quantity="2",
            available_at="2026-08-02T00:00:03Z",
        ),
    )
    state = apply_single_asset_oms_event(
        state,
        _event(
            suffix="fill-reverse",
            order_suffix="reverse",
            event_type="FILL",
            available_at="2026-08-02T00:00:04Z",
            quantity="2",
            price="98",
        ),
    )

    assert state.quantity_decimal == "-1"
    assert state.average_price_decimal == "98"
    assert state.realized_pnl_decimal == "-2"


def test_futures_fill_applies_price_multiplier_to_realized_pnl() -> None:
    state = register_order_intent_v2(
        _state(),
        _intent(suffix="entry-mnq", side="BUY", quantity="1"),
    )
    state = apply_single_asset_oms_event(
        state,
        _event(
            suffix="fill-entry-mnq",
            order_suffix="entry-mnq",
            event_type="FILL",
            available_at="2026-08-02T00:00:02Z",
            quantity="1",
            price="100",
            price_multiplier="2",
        ),
    )
    state = register_order_intent_v2(
        state,
        _intent(
            suffix="exit-mnq",
            side="SELL",
            quantity="1",
            reduce_only=True,
            available_at="2026-08-02T00:00:03Z",
        ),
    )
    state = apply_single_asset_oms_event(
        state,
        _event(
            suffix="fill-exit-mnq",
            order_suffix="exit-mnq",
            event_type="FILL",
            available_at="2026-08-02T00:00:04Z",
            quantity="1",
            price="105",
            price_multiplier="2",
        ),
    )

    assert state.quantity_decimal == "0"
    assert state.realized_pnl_decimal == "10"


def test_snapshot_bound_mark_applies_multiplier_to_unrealized_pnl() -> None:
    intent = _intent(suffix="entry", side="BUY", quantity="1")
    state = register_order_intent_v2(_state(), intent)
    state = apply_single_asset_oms_event(
        state,
        _event(
            suffix="accepted",
            order_suffix="entry",
            event_type="ORDER_ACCEPTED",
            available_at="2026-08-02T00:00:02Z",
        ),
    )
    state = apply_single_asset_oms_event(
        state,
        _event(
            suffix="fill",
            order_suffix="entry",
            event_type="FILL",
            available_at="2026-08-02T00:00:03Z",
            quantity="1",
            price="100",
            fee="0.25",
            price_multiplier="2",
        ),
    )
    parity_state = project_single_asset_oms_parity_state(state)
    mark = RuntimeMarkObservationV1(
        schemaVersion="runtime-mark-observation.v1",
        instrumentId=state.instrument_id,
        datasetSnapshotId="dataset:mnq:5m:20260802",
        markPriceDecimal="103",
        priceMultiplierDecimal="2",
        eventTime="2026-08-02T00:05:00Z",
        availableAt="2026-08-02T00:05:01Z",
    )

    pnl = project_single_asset_oms_pnl_parity(
        parity_state,
        mark_observation=mark,
        allowed_dataset_snapshot_ids=["dataset:mnq:5m:20260802"],
    )
    position, _allocation, _group = project_single_asset_portfolio_dtos(
        state,
        settlement_currency="USD",
        mark_price_decimal="103",
        price_multiplier_decimal="2",
    )

    assert position.unrealized_pnl_decimal == "6"
    assert pnl == {
        "instrumentId": state.instrument_id,
        "grossRealizedPnlDecimal": "0",
        "feesDecimal": "0.25",
        "netRealizedPnlDecimal": "-0.25",
        "datasetSnapshotId": "dataset:mnq:5m:20260802",
        "markPriceDecimal": "103",
        "priceMultiplierDecimal": "2",
        "markEventTime": "2026-08-02T00:05:00Z",
        "grossUnrealizedPnlDecimal": "6",
        "grossTotalPnlDecimal": "6",
        "netTotalPnlDecimal": "5.75",
    }


def test_mark_to_market_rejects_snapshot_outside_manifest() -> None:
    mark = {
        "schemaVersion": "runtime-mark-observation.v1",
        "instrumentId": _state().instrument_id,
        "datasetSnapshotId": "dataset:other",
        "markPriceDecimal": "103",
        "priceMultiplierDecimal": "2",
        "eventTime": "2026-08-02T00:05:00Z",
        "availableAt": "2026-08-02T00:05:01Z",
    }

    with pytest.raises(UnifiedRuntimeContractError, match="outside the RunManifest"):
        project_single_asset_oms_pnl_parity(
            project_single_asset_oms_parity_state(_state()),
            mark_observation=mark,
            allowed_dataset_snapshot_ids=["dataset:mnq:5m:20260802"],
        )


def test_replay_is_deterministic_and_projects_portfolio_dtos() -> None:
    intent = _intent(suffix="entry", side="BUY", quantity="1")
    events = [
        _event(
            suffix="accepted",
            order_suffix="entry",
            event_type="ORDER_ACCEPTED",
            available_at="2026-08-02T00:00:02Z",
        ),
        _event(
            suffix="fill",
            order_suffix="entry",
            event_type="FILL",
            available_at="2026-08-02T00:00:03Z",
            quantity="1",
            price="100",
            fee="0.25",
        ),
    ]

    def replay():
        state = register_order_intent_v2(_state(), intent)
        for event in events:
            state = apply_single_asset_oms_event(state, event)
        return state

    first = replay()
    second = replay()
    position, allocation, group = project_single_asset_portfolio_dtos(
        first,
        settlement_currency="USD",
        mark_price_decimal="103",
    )

    assert first.compute_state_hash() == second.compute_state_hash()
    assert position.unrealized_pnl_decimal == "3"
    assert allocation.cost_basis_decimal == "100"
    assert group.status == "OPEN"


def test_duplicate_identity_with_different_content_fails_closed() -> None:
    intent = _intent(suffix="entry", side="BUY", quantity="1")
    state = register_order_intent_v2(_state(), intent)
    changed_payload = intent.model_dump(by_alias=True, mode="json")
    changed_payload["quantityDecimal"] = "2"
    changed = OrderIntentV2.model_validate(changed_payload)

    with pytest.raises(UnifiedRuntimeContractError, match="different content"):
        register_order_intent_v2(state, changed)

    event = _event(
        suffix="accepted",
        order_suffix="entry",
        event_type="ORDER_ACCEPTED",
        available_at="2026-08-02T00:00:02Z",
    )
    state = apply_single_asset_oms_event(state, event)
    changed_event_payload = deepcopy(event.model_dump(by_alias=True, mode="json"))
    changed_event_payload["eventType"] = "ORDER_REJECTED"
    changed_event = SingleAssetOmsEventV1.model_validate(changed_event_payload)
    with pytest.raises(UnifiedRuntimeContractError, match="different content"):
        apply_single_asset_oms_event(state, changed_event)


def test_duplicate_fill_id_is_idempotent_across_distinct_event_wrappers() -> None:
    state = register_order_intent_v2(_state(), _intent(suffix="entry", side="BUY", quantity="1"))
    fill = _event(
        suffix="fill-wrapper-1",
        order_suffix="entry",
        event_type="FILL",
        available_at="2026-08-02T00:00:02Z",
        quantity="1",
        price="100",
    )
    first = apply_single_asset_oms_event(state, fill)
    duplicate_payload = fill.model_dump(by_alias=True, mode="json")
    duplicate_payload["eventId"] = "event:fill-wrapper-2"
    duplicate = SingleAssetOmsEventV1.model_validate(duplicate_payload)

    second = apply_single_asset_oms_event(first, duplicate)

    assert second.compute_state_hash() == first.compute_state_hash()
    assert second.quantity_decimal == "1"


def test_reduce_only_order_cannot_reverse_or_over_reserve_position() -> None:
    state = register_order_intent_v2(_state(), _intent(suffix="entry", side="BUY", quantity="1"))
    state = apply_single_asset_oms_event(
        state,
        _event(
            suffix="fill-entry",
            order_suffix="entry",
            event_type="FILL",
            available_at="2026-08-02T00:00:02Z",
            quantity="1",
            price="100",
        ),
    )

    with pytest.raises(UnifiedRuntimeContractError, match="exceed"):
        register_order_intent_v2(
            state,
            _intent(
                suffix="oversized-exit",
                side="SELL",
                quantity="2",
                reduce_only=True,
                available_at="2026-08-02T00:00:03Z",
            ),
        )


def test_partial_reject_and_duplicate_replay_has_stable_parity_state() -> None:
    state = register_order_intent_v2(
        _state(),
        _intent(suffix="entry", side="BUY", quantity="2"),
    )
    accepted = _event(
        suffix="accept-entry",
        order_suffix="entry",
        event_type="ORDER_ACCEPTED",
        available_at="2026-08-02T00:00:01.500000Z",
    )
    state = apply_single_asset_oms_event(state, accepted)
    partial = _event(
        suffix="fill-entry-1",
        order_suffix="entry",
        event_type="FILL",
        available_at="2026-08-02T00:00:02Z",
        quantity="1",
        price="100.25",
        fee="0.50",
    )
    state = apply_single_asset_oms_event(state, partial)
    state = register_order_intent_v2(
        state,
        _intent(
            suffix="second",
            side="BUY",
            quantity="1",
            available_at="2026-08-02T00:00:03Z",
        ),
    )
    rejected = _event(
        suffix="reject-second",
        order_suffix="second",
        event_type="ORDER_REJECTED",
        available_at="2026-08-02T00:00:04Z",
    )
    state = apply_single_asset_oms_event(state, rejected)
    stable = state.compute_state_hash()

    state = apply_single_asset_oms_event(state, partial)
    state = apply_single_asset_oms_event(state, rejected)
    state = apply_single_asset_oms_event(state, accepted)
    projection = project_single_asset_oms_parity_state(state)

    assert state.compute_state_hash() == stable
    assert compute_runtime_contract_hash(projection) == (
        "b95d1ac992237b5ae971a8a1867f794d378e1a70c4a90998f2f2b95c63017003"
    )


def test_single_asset_oms_pnl_projection_is_decimal_safe() -> None:
    projection = project_single_asset_oms_pnl_parity(
        {
            "instrumentId": "future:MNQ:202609:CME",
            "realizedPnlDecimal": "10.00",
            "feesDecimal": "1.240",
        }
    )

    assert projection == {
        "instrumentId": "future:MNQ:202609:CME",
        "grossRealizedPnlDecimal": "10",
        "feesDecimal": "1.24",
        "netRealizedPnlDecimal": "8.76",
    }


def test_lifecycle_replay_orders_intents_and_events_by_available_at() -> None:
    entry = _intent(suffix="entry", side="BUY", quantity="1")
    second = _intent(
        suffix="second",
        side="BUY",
        quantity="1",
        available_at="2026-08-02T00:00:03Z",
    )
    fill = _event(
        suffix="fill-entry",
        order_suffix="entry",
        event_type="FILL",
        available_at="2026-08-02T00:00:02Z",
        quantity="1",
        price="100",
    )
    rejection = _event(
        suffix="reject-second",
        order_suffix="second",
        event_type="ORDER_REJECTED",
        available_at="2026-08-02T00:00:04Z",
    )

    state = replay_single_asset_oms_lifecycle(
        _state(),
        intents=[second, entry],
        events=[rejection, fill],
    )

    assert state.quantity_decimal == "1"
    assert state.orders["client-order:entry"].status == "FILLED"
    assert state.orders["client-order:second"].status == "REJECTED"


def test_partial_cancel_restart_and_late_event_recovery_is_deterministic() -> None:
    intent = _intent(suffix="recover", side="BUY", quantity="2")
    accepted = _event(
        suffix="accept-recover",
        order_suffix="recover",
        event_type="ORDER_ACCEPTED",
        available_at="2026-08-02T00:00:02Z",
    )
    partial = _event(
        suffix="fill-recover-1",
        order_suffix="recover",
        event_type="FILL",
        available_at="2026-08-02T00:00:03Z",
        quantity="1",
        price="100",
        fee="0.25",
    )
    cancelled = _event(
        suffix="cancel-recover",
        order_suffix="recover",
        event_type="ORDER_CANCELLED",
        available_at="2026-08-02T00:00:04Z",
    )
    state = replay_single_asset_oms_lifecycle(
        _state(),
        intents=[intent],
        events=[cancelled, partial, accepted],
    )
    recovered = SingleAssetPortfolioStateV1.model_validate_json(
        state.model_dump_json(by_alias=True)
    )

    duplicate = apply_single_asset_oms_event(recovered, cancelled)

    assert duplicate.compute_state_hash() == state.compute_state_hash()
    assert duplicate.quantity_decimal == "1"
    assert duplicate.orders["client-order:recover"].status == "CANCELLED"
    assert duplicate.status == "OPEN"

    late_new_event = _event(
        suffix="late-new-wrapper",
        order_suffix="recover",
        event_type="ORDER_ACCEPTED",
        available_at="2026-08-02T00:00:03.500000Z",
    )
    with pytest.raises(UnifiedRuntimeContractError, match="earlier than current state"):
        apply_single_asset_oms_event(duplicate, late_new_event)
