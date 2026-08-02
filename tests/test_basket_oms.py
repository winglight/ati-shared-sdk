from __future__ import annotations

import asyncio

import pytest

from ati_shared_sdk.common.basket_oms import (
    BasketOmsEventV1,
    apply_basket_oms_event,
    create_basket_portfolio_state,
    project_basket_parity_state,
    project_basket_position_group,
    register_basket_order_intents,
    replay_basket_oms_lifecycle,
)
from ati_shared_sdk.common.schemas.unified_runtime import (
    UnifiedRuntimeContractError,
    compute_runtime_contract_hash,
)
from ati_shared_sdk.common.schemas.unified_runtime_state import (
    OrderIntentV2,
    StrategyIntentV2,
    project_runtime_exit_order_intent,
)
from ati_shared_sdk.common.workflow_runtime.workflow_engine import (
    StrategyStudioWorkflowEngine,
)

PLAN_HASH = "a" * 64
T0 = "2026-08-02T01:00:00Z"


def _strategy(*, failure_policy: str = "unwind", max_skew_ms: int = 5000) -> StrategyIntentV2:
    return StrategyIntentV2(
        schemaVersion="strategy-intent.v2",
        strategyIntentId="strategy-intent:basket:1",
        workflowId="workflow:pairs:1",
        deploymentId="deployment:paper:1",
        operation="ENTER",
        positionGroupId="position-group:pairs:1",
        targets=[
            {"instrumentId": "instrument:MNQ", "targetQuantityDecimal": "1", "reason": "long"},
            {"instrumentId": "instrument:MES", "targetQuantityDecimal": "2", "reason": "short"},
        ],
        groupPolicy={
            "coordinated": True,
            "maxLegSkewMs": max_skew_ms,
            "failurePolicy": failure_policy,
        },
        eventTime=T0,
        availableAt=T0,
    )


def _order(*, leg: str, instrument: str, side: str, quantity: str) -> OrderIntentV2:
    suffix = leg.rsplit(":", 1)[-1]
    return OrderIntentV2(
        schemaVersion="order-intent.v2",
        intentId=f"order-intent:{suffix}:entry",
        commandId=f"command:{suffix}:entry",
        clientOrderId=f"client-order:{suffix}:entry",
        strategyIntentId="strategy-intent:basket:1",
        positionGroupId="position-group:pairs:1",
        legId=leg,
        instrumentId=instrument,
        executionTargetId="execution-target:paper",
        side=side,
        quantityDecimal=quantity,
        orderType="MARKET",
        timeInForce="DAY",
        reduceOnly=False,
        riskDecisionId=f"risk-decision:{suffix}:entry",
        executionPolicyId="execution-policy:pairs",
        effectiveRuntimePlanHash=PLAN_HASH,
        eventTime=T0,
        availableAt=T0,
    )


def _initial(*, failure_policy: str = "unwind", max_skew_ms: int = 5000):
    orders = [
        _order(leg="leg:mnq", instrument="instrument:MNQ", side="BUY", quantity="1"),
        _order(leg="leg:mes", instrument="instrument:MES", side="SELL", quantity="2"),
    ]
    state = create_basket_portfolio_state(
        state_id="basket-state:1",
        run_id="run:backtest:1",
        strategy_intent=_strategy(
            failure_policy=failure_policy,
            max_skew_ms=max_skew_ms,
        ),
        order_intents=orders,
    )
    return state, orders


def _event(
    event_id: str,
    event_type: str,
    order: OrderIntentV2,
    available_at: str,
    *,
    quantity: str | None = None,
    price: str | None = None,
    fee: str = "0",
) -> BasketOmsEventV1:
    return BasketOmsEventV1(
        schemaVersion="basket-oms-event.v1",
        eventId=event_id,
        eventType=event_type,
        commandId=order.command_id,
        clientOrderId=order.client_order_id,
        quantityDecimal=quantity,
        priceDecimal=price,
        feeDecimal=fee,
        priceMultiplierDecimal="2",
        eventTime=available_at,
        availableAt=available_at,
    )


def test_coordinated_fills_open_basket_and_project_position_group() -> None:
    state, orders = _initial()
    events = [
        _event("event:mnq:accepted", "ACCEPTED", orders[0], "2026-08-02T01:00:01Z"),
        _event("event:mes:accepted", "ACCEPTED", orders[1], "2026-08-02T01:00:02Z"),
        _event(
            "event:mnq:fill", "FILL", orders[0], "2026-08-02T01:00:03Z", quantity="1", price="20000"
        ),
        _event(
            "event:mes:fill", "FILL", orders[1], "2026-08-02T01:00:04Z", quantity="2", price="6000"
        ),
    ]

    final = replay_basket_oms_lifecycle(state, list(reversed(events)))

    assert final.status == "OPEN"
    assert [leg.net_quantity_decimal for leg in final.legs] == ["-2", "1"]
    group = project_basket_position_group(final)
    assert group.group_type == "basket"
    assert group.instrument_ids == ["instrument:MES", "instrument:MNQ"]
    assert group.status == "OPEN"


def test_partial_fill_then_other_leg_rejects_to_broken_hedge() -> None:
    state, orders = _initial(failure_policy="unwind")
    partial = _event(
        "event:mnq:partial",
        "FILL",
        orders[0],
        "2026-08-02T01:00:01Z",
        quantity="0.5",
        price="20000",
    )
    rejected = _event(
        "event:mes:reject", "REJECTED", orders[1], "2026-08-02T01:00:02Z"
    )

    final = replay_basket_oms_lifecycle(state, [partial, rejected])

    assert final.status == "BROKEN_HEDGE"
    assert final.recovery_action == "unwind"
    assert next(leg for leg in final.legs if leg.leg_id == "leg:mnq").status == "PARTIAL"


def test_leg_skew_is_deterministically_broken() -> None:
    state, orders = _initial(max_skew_ms=1000)
    final = replay_basket_oms_lifecycle(
        state,
        [
            _event(
                "event:mnq:fill", "FILL", orders[0], "2026-08-02T01:00:01Z", quantity="1", price="20000"
            ),
            _event(
                "event:mes:fill", "FILL", orders[1], "2026-08-02T01:00:03Z", quantity="2", price="6000"
            ),
        ],
    )
    assert final.status == "BROKEN_HEDGE"
    assert final.recovery_action == "unwind"


def test_event_replay_is_idempotent_and_content_conflict_fails() -> None:
    state, orders = _initial()
    fill = _event(
        "event:mnq:fill", "FILL", orders[0], "2026-08-02T01:00:01Z", quantity="1", price="20000"
    )
    once = apply_basket_oms_event(state, fill)
    twice = apply_basket_oms_event(once, fill)
    assert twice is once
    assert twice.state_version == 1

    conflicting = fill.model_copy(update={"price_decimal": "20001"})
    with pytest.raises(UnifiedRuntimeContractError, match="different content"):
        apply_basket_oms_event(once, conflicting)


def test_restart_roundtrip_and_shuffled_replay_have_same_parity_hash() -> None:
    state, orders = _initial()
    events = [
        _event(
            "event:mnq:fill", "FILL", orders[0], "2026-08-02T01:00:01Z", quantity="1", price="20000"
        ),
        _event(
            "event:mes:fill", "FILL", orders[1], "2026-08-02T01:00:02Z", quantity="2", price="6000"
        ),
    ]
    expected = replay_basket_oms_lifecycle(state, events)
    restored = type(state).model_validate(state.model_dump(mode="json", by_alias=True))
    actual = replay_basket_oms_lifecycle(restored, list(reversed(events)))

    assert compute_runtime_contract_hash(project_basket_parity_state(actual)) == (
        compute_runtime_contract_hash(project_basket_parity_state(expected))
    )


def test_registered_reduce_only_exits_close_basket_and_realize_pnl() -> None:
    state, orders = _initial()
    opened = replay_basket_oms_lifecycle(
        state,
        [
            _event(
                "event:mnq:fill", "FILL", orders[0], "2026-08-02T01:00:01Z", quantity="1", price="20000"
            ),
            _event(
                "event:mes:fill", "FILL", orders[1], "2026-08-02T01:00:02Z", quantity="2", price="6000"
            ),
        ],
    )
    exits = [
        project_runtime_exit_order_intent(
            order,
            quantity=order.quantity_decimal,
            trigger_type="basket-exit",
            trigger_id=f"trigger:{order.leg_id}",
            event_time="2026-08-02T01:01:00Z",
        )
        for order in orders
    ]
    registered = register_basket_order_intents(opened, exits)
    final = replay_basket_oms_lifecycle(
        registered,
        [
            _event(
                "event:mnq:exit", "FILL", exits[0], "2026-08-02T01:01:01Z", quantity="1", price="20010", fee="1"
            ),
            _event(
                "event:mes:exit", "FILL", exits[1], "2026-08-02T01:01:02Z", quantity="2", price="5995", fee="1"
            ),
        ],
    )

    assert final.status == "CLOSED"
    legs = {leg.leg_id: leg for leg in final.legs}
    assert legs["leg:mnq"].realized_pnl_decimal == "20"
    assert legs["leg:mes"].realized_pnl_decimal == "20"
    assert sum(float(leg.realized_pnl_decimal) - float(leg.fee_decimal) for leg in final.legs) == 38


def test_basket_rejects_unregistered_or_mismatched_leg() -> None:
    state, orders = _initial()
    bad = orders[0].model_copy(
        update={
            "intent_id": "order-intent:bad",
            "command_id": "command:bad",
            "client_order_id": "client-order:bad",
            "leg_id": "leg:missing",
        }
    )
    with pytest.raises(UnifiedRuntimeContractError, match="registered leg"):
        register_basket_order_intents(state, [bad])


def test_position_group_state_machine_workflow_node_replays_basket() -> None:
    _state, orders = _initial()
    events = [
        _event(
            "event:mnq:fill",
            "FILL",
            orders[0],
            "2026-08-02T01:00:01Z",
            quantity="1",
            price="20000",
        ),
        _event(
            "event:mes:fill",
            "FILL",
            orders[1],
            "2026-08-02T01:00:02Z",
            quantity="2",
            price="6000",
        ),
    ]

    async def execute_node():
        return await StrategyStudioWorkflowEngine().debug_node(
            node_type="decision.position_group_state_machine",
            config={
                "version": "position_group_state_machine.v1",
                "stateId": "basket-state:workflow:1",
                "runId": "run:workflow:1",
            },
            resolved_inputs={
                "strategyIntent": _strategy().model_dump(
                    mode="json", by_alias=True, exclude_none=True
                ),
                "orderIntents": [
                    item.model_dump(mode="json", by_alias=True, exclude_none=True)
                    for item in orders
                ],
                "events": [
                    item.model_dump(mode="json", by_alias=True, exclude_none=True)
                    for item in events
                ],
            },
        )

    result = asyncio.run(execute_node())
    assert result.status == "completed"
    assert result.output["data"]["state"]["status"] == "OPEN"
    assert result.output["data"]["positionGroup"]["groupType"] == "basket"
    assert result.output["stats"] == {"legs": 2, "stateVersion": 2}
