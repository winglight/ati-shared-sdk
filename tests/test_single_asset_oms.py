from __future__ import annotations

from copy import deepcopy

import pytest

from ati_shared_sdk.common.schemas import OrderIntentV2, UnifiedRuntimeContractError
from ati_shared_sdk.common.single_asset_oms import (
    SingleAssetOmsEventV1,
    apply_single_asset_oms_event,
    create_single_asset_portfolio_state,
    project_single_asset_portfolio_dtos,
    register_order_intent_v2,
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
