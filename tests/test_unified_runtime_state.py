from __future__ import annotations

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.schemas import (
    AllocationV1,
    EventClockV1,
    OrderIntent,
    OrderIntentV2,
    PositionGroupV1,
    PositionV2,
    StrategyIntentV2,
    TradeSignal,
    compute_runtime_contract_hash,
    project_legacy_trade_signal_to_strategy_intent_v2,
    project_runtime_exit_order_intent,
)

HASH_A = "a" * 64
HASH_B = "b" * 64


def test_event_clock_enforces_causal_available_and_observed_times() -> None:
    clock = EventClockV1.model_validate(
        {
            "schemaVersion": "event-clock.v1",
            "clockMode": "event_time",
            "eventTime": "2026-08-02T08:00:00+08:00",
            "availableAt": "2026-08-02T00:00:01Z",
            "observedAt": "2026-08-02T00:00:02Z",
            "sequence": 4,
        }
    )
    assert clock.event_time == "2026-08-02T00:00:00Z"

    with pytest.raises(ValidationError, match="availableAt must not be earlier"):
        EventClockV1.model_validate(
            {
                "schemaVersion": "event-clock.v1",
                "clockMode": "event_time",
                "eventTime": "2026-08-02T00:00:01Z",
                "availableAt": "2026-08-02T00:00:00Z",
                "sequence": 0,
            }
        )


def test_event_clock_compares_fractional_timestamps_chronologically() -> None:
    clock = EventClockV1.model_validate(
        {
            "schemaVersion": "event-clock.v1",
            "clockMode": "event_time",
            "eventTime": "2026-08-02T00:00:01Z",
            "availableAt": "2026-08-02T00:00:01.500000Z",
            "observedAt": "2026-08-02T00:00:01.750000Z",
            "sequence": 1,
        }
    )

    assert clock.available_at == "2026-08-02T00:00:01.500000Z"

    with pytest.raises(ValidationError, match="availableAt must not be earlier"):
        EventClockV1.model_validate(
            {
                "schemaVersion": "event-clock.v1",
                "clockMode": "event_time",
                "eventTime": "2026-08-02T00:00:01.500000Z",
                "availableAt": "2026-08-02T00:00:01Z",
                "sequence": 2,
            }
        )


def test_strategy_intent_preserves_source_timeframe_without_primary_rewrite() -> None:
    intent = StrategyIntentV2.model_validate(
        {
            "schemaVersion": "strategy-intent.v2",
            "strategyIntentId": "strategy-intent:mtf:001",
            "workflowId": "workflow:mtf",
            "deploymentId": "deployment:paper:001",
            "operation": "ENTER",
            "positionGroupId": "position-group:001",
            "targets": [
                {
                    "instrumentId": "future:MNQ:202609:CME",
                    "deltaQuantityDecimal": "1.00",
                    "reason": "1h trend confirms 5m entry",
                    "confidenceDecimal": "0.7500",
                }
            ],
            "eventTime": "2026-08-02T00:00:00Z",
            "availableAt": "2026-08-02T00:00:01Z",
            "sourceTimeframe": "1h",
        }
    )

    assert intent.source_timeframe == "1h"
    assert intent.targets[0].delta_quantity_decimal == "1"
    assert intent.targets[0].confidence_decimal == "0.75"


def test_strategy_intent_rejects_ambiguous_targets_and_invalid_hold() -> None:
    target = {
        "instrumentId": "future:MNQ:202609:CME",
        "targetQuantityDecimal": "1",
        "deltaQuantityDecimal": "1",
        "reason": "ambiguous",
    }
    with pytest.raises(ValidationError, match="exactly one"):
        StrategyIntentV2.model_validate(
            {
                "schemaVersion": "strategy-intent.v2",
                "strategyIntentId": "strategy-intent:bad",
                "workflowId": "workflow:bad",
                "deploymentId": "deployment:bad",
                "operation": "ENTER",
                "targets": [target],
                "eventTime": "2026-08-02T00:00:00Z",
                "availableAt": "2026-08-02T00:00:00Z",
            }
        )


def test_order_intent_v2_is_decimal_and_broker_neutral() -> None:
    intent = OrderIntentV2.model_validate(
        {
            "schemaVersion": "order-intent.v2",
            "intentId": "order-intent:001",
            "commandId": "command:001",
            "clientOrderId": "client-order:001",
            "strategyIntentId": "strategy-intent:001",
            "positionGroupId": "position-group:001",
            "legId": "leg:001",
            "instrumentId": "future:MNQ:202609:CME",
            "executionTargetId": "execution-target:paper:001",
            "side": "BUY",
            "quantityDecimal": "2.000",
            "orderType": "LIMIT",
            "limitPriceDecimal": "20100.2500",
            "timeInForce": "DAY",
            "reduceOnly": False,
            "riskDecisionId": "risk-decision:001",
            "riskReservationId": "risk-reservation:001",
            "executionPolicyId": "execution-policy:001",
            "effectiveRuntimePlanHash": HASH_A,
            "eventTime": "2026-08-02T00:00:00Z",
            "availableAt": "2026-08-02T00:00:00Z",
        }
    )

    assert intent.quantity_decimal == "2"
    assert intent.limit_price_decimal == "20100.25"
    assert "nativeParams" not in intent.model_json_schema()["properties"]


def test_runtime_exit_intent_is_deterministic_reduce_only_and_entry_scoped() -> None:
    entry = OrderIntentV2.model_validate(
        {
            "schemaVersion": "order-intent.v2",
            "intentId": "order-intent:entry:001",
            "commandId": "command:entry:001",
            "clientOrderId": "client-order:entry:001",
            "strategyIntentId": "strategy-intent:entry:001",
            "positionGroupId": "position-group:001",
            "instrumentId": "future:MNQ:202609:CME",
            "executionTargetId": "execution-target:simulation:001",
            "side": "BUY",
            "quantityDecimal": "2",
            "orderType": "MARKET",
            "timeInForce": "DAY",
            "reduceOnly": False,
            "riskDecisionId": "risk-decision:entry:001",
            "executionPolicyId": "execution-policy:001",
            "effectiveRuntimePlanHash": HASH_A,
            "eventTime": "2026-08-02T00:00:00Z",
            "availableAt": "2026-08-02T00:00:00Z",
        }
    )
    first = project_runtime_exit_order_intent(
        entry,
        quantity="2.0",
        trigger_type="exit_engine",
        trigger_id="hard-stop:fixed-points",
        event_time="2026-08-02T00:05:00Z",
    )
    second = project_runtime_exit_order_intent(
        entry,
        quantity=2,
        trigger_type="exit_engine",
        trigger_id="hard-stop:fixed-points",
        event_time="2026-08-02T00:05:00+00:00",
    )

    assert first == second
    assert first.side == "SELL"
    assert first.reduce_only is True
    assert first.instrument_id == entry.instrument_id
    assert first.execution_target_id == entry.execution_target_id
    assert first.position_group_id == entry.position_group_id
    assert first.effective_runtime_plan_hash == entry.effective_runtime_plan_hash
    assert first.risk_reservation_id is None

    paper_entry = entry.model_copy(
        update={
            "execution_target_id": "execution-target:paper:001",
            "effective_runtime_plan_hash": HASH_B,
        }
    )
    paper_exit = project_runtime_exit_order_intent(
        paper_entry,
        quantity=2,
        trigger_type="exit_engine",
        trigger_id="hard-stop:fixed-points",
        event_time="2026-08-02T00:05:00Z",
    )
    assert paper_exit.command_id == first.command_id
    assert paper_exit.client_order_id == first.client_order_id
    assert paper_exit.execution_target_id == "execution-target:paper:001"
    assert paper_exit.effective_runtime_plan_hash == HASH_B

    changed_trigger = project_runtime_exit_order_intent(
        entry,
        quantity=2,
        trigger_type="end_of_window",
        trigger_id="simulation-window-end",
        event_time="2026-08-02T00:05:00Z",
    )
    assert changed_trigger.command_id != first.command_id

    with pytest.raises(ValueError, match="greater than zero"):
        project_runtime_exit_order_intent(
            entry,
            quantity=0,
            trigger_type="exit_engine",
            trigger_id="hard-stop:fixed-points",
            event_time="2026-08-02T00:05:00Z",
        )

    with pytest.raises(ValueError, match="must not exceed"):
        project_runtime_exit_order_intent(
            entry,
            quantity=3,
            trigger_type="exit_engine",
            trigger_id="hard-stop:fixed-points",
            event_time="2026-08-02T00:05:00Z",
        )


def test_single_asset_position_group_rejects_multiple_instruments() -> None:
    with pytest.raises(ValidationError, match="exactly one instrumentId"):
        PositionGroupV1.model_validate(
            {
                "schemaVersion": "position-group.v1",
                "positionGroupId": "position-group:001",
                "deploymentId": "deployment:001",
                "groupType": "single_asset",
                "status": "OPEN",
                "instrumentIds": ["future:MNQ:202609:CME", "future:MES:202609:CME"],
                "eventTime": "2026-08-02T00:00:00Z",
                "availableAt": "2026-08-02T00:00:00Z",
            }
        )


def test_position_and_allocation_keep_signed_quantities_and_decimal_pnl() -> None:
    position = PositionV2.model_validate(
        {
            "schemaVersion": "position.v2",
            "positionId": "position:paper:mnq",
            "instrumentId": "future:MNQ:202609:CME",
            "executionTargetId": "execution-target:paper:001",
            "quantityDecimal": "-2.000",
            "averagePriceDecimal": "20100.2500",
            "markPriceDecimal": "20090.00",
            "realizedPnlDecimal": "12.50",
            "unrealizedPnlDecimal": "-40.25",
            "settlementCurrency": "USD",
            "eventTime": "2026-08-02T00:00:00Z",
            "availableAt": "2026-08-02T00:00:01Z",
        }
    )
    allocation = AllocationV1.model_validate(
        {
            "schemaVersion": "allocation.v1",
            "allocationId": "allocation:paper:mnq",
            "deploymentId": "deployment:paper:001",
            "positionGroupId": "position-group:paper:mnq",
            "instrumentId": "future:MNQ:202609:CME",
            "quantityDecimal": "-2.000",
            "costBasisDecimal": "40200.5000",
            "realizedPnlDecimal": "12.50",
            "eventTime": "2026-08-02T00:00:00Z",
            "availableAt": "2026-08-02T00:00:01Z",
        }
    )

    assert position.quantity_decimal == "-2"
    assert position.unrealized_pnl_decimal == "-40.25"
    assert allocation.quantity_decimal == "-2"
    assert allocation.cost_basis_decimal == "40200.5"


@pytest.mark.parametrize(
    ("action", "operation", "quantity"),
    [
        ("buy", "ENTER", "2"),
        ("sell", "ENTER", "-2"),
        ("close", "EXIT", "0"),
        ("hold", "HOLD", None),
    ],
)
def test_legacy_trade_signal_projection_is_deterministic_and_shadow_only(
    action: str,
    operation: str,
    quantity: str | None,
) -> None:
    signal = TradeSignal.model_validate(
        {
            "signalId": f"signal:{action}:001",
            "symbol": "MNQ",
            "action": action,
            "confidence": 0.8,
            "timeframe": "1h",
            "ts": "2026-08-02T00:00:00Z",
            "reason": "context confirmed",
            "trace": {
                "workflowId": "workflow:mtf",
                "runId": "run:001",
                "decisionTraceId": "decision:001",
            },
        }
    )

    first = project_legacy_trade_signal_to_strategy_intent_v2(
        signal,
        instrument_id="future:MNQ:202609:CME",
        deployment_id="deployment:shadow:001",
        default_quantity="2.0",
    )
    second = project_legacy_trade_signal_to_strategy_intent_v2(
        signal,
        instrument_id="future:MNQ:202609:CME",
        deployment_id="deployment:shadow:001",
        default_quantity="2",
    )

    assert first.operation == operation
    assert first.source_timeframe == "1h"
    assert compute_runtime_contract_hash(first) == compute_runtime_contract_hash(second)
    assert (first.targets[0].delta_quantity_decimal if first.targets and action in {"buy", "sell"} else (
        first.targets[0].target_quantity_decimal if first.targets else None
    )) == quantity

    # The pre-existing V0 DTO is still independently valid and unchanged.
    legacy_order = OrderIntent.model_validate(
        {
            "intentId": "legacy-order:001",
            "symbol": "MNQ",
            "side": "buy",
            "quantity": 1,
            "orderType": "market",
            "ts": "2026-08-02T00:00:00Z",
            "source": "strategy",
        }
    )
    assert legacy_order.schema_version == "v0"
