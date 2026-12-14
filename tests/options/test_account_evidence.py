from decimal import localcontext

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.account_evidence import (
    BrokerAccountObservation, BrokerPositionEvidence, CashExecutionEvidence, LifecycleEvidence, OrdersOwnershipEvidence,
    OwnedLotEvidence, StockInventoryEvidence, StockPositionEvidence, account_key, normalize_position_cost, reconcile_account,
    project_account_evidence,
)
from ati_shared_sdk.common.options.canonical import digest
from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import CanonicalContract, ExecutionTarget


@pytest.fixture
def pair(golden):
    target = ExecutionTarget(account_id="a", broker="IBKR", environment="PAPER", profile_id="p", expected_generation=1)
    contract = CanonicalContract.model_validate(golden["selection"]["legs"][0]["contract"])
    pos = BrokerPositionEvidence(contract=contract, broker_binding_id="binding", broker_position_ref="raw-position",
        signed_contracts=2, cost_basis_cash="480", cost_basis_unit="CASH_TOTAL", average_premium_per_unit="2.4",
        deliverable_hash=digest("standard"), raw_cost_ref="raw-cost", broker_as_of="2026-10-05T14:00:00Z", received_at="2026-10-05T14:00:00Z")
    observation = BrokerAccountObservation(execution_target=target, snapshot_id="snapshot", as_of=pos.broker_as_of, received_at=pos.received_at,
        currency="USD", equity_cash="10000", cash_available="9000", option_buying_power="8000", raw_broker_buying_power={"AvailableFunds": "8000"},
        bp_semantics="AVAILABLE_FUNDS", source_checkpoint="broker-cursor", positions=[pos], unresolved_positions=[], open_order_refs=[], unowned_order_refs=[],
        lifecycle_events=[], positions_complete=True, orders_complete=True, executions_complete=True, lifecycle_complete=True, quality_reasons=[])
    ownership = OrdersOwnershipEvidence(execution_target=target, checkpoint="orders-cursor", as_of=pos.broker_as_of, complete=True,
        lots=[OwnedLotEvidence(lot_id="lot-a", basket_id="basket-a", round_id="round-a", contract_id=contract.contract_id,
            signed_remaining_contracts=2, source_ref="fill-a")], allocated_lifecycle_refs=[], unresolved_order_refs=[])
    return observation, ownership


def copy(model, **values):
    return type(model).model_validate({**model.model_dump(mode="json"), **values})


@pytest.mark.parametrize("unit,raw,qty,total,premium", [
    ("PREMIUM_PER_UNIT", "2.4", 2, "480", "2.4"),
    ("CASH_PER_CONTRACT", "240", 2, "480", "2.4"),
    ("CASH_TOTAL", "480", 2, "480", "2.4"),
    ("PREMIUM_PER_UNIT", "1.2", -3, "-360", "1.2"),
    ("CASH_TOTAL", "-360", -3, "-360", "1.2"),
    ("CASH_TOTAL", "1", 3, "1", None),
    ("CASH_TOTAL", "0", 0, "0", None),
    ("UNKNOWN", "240", 2, None, None),
    ("PREMIUM_PER_UNIT", None, 2, None, None),
])
def test_explicit_cost_units_and_no_rounding(unit, raw, qty, total, premium):
    with localcontext() as ctx:
        ctx.prec = 4
        assert normalize_position_cost(raw, unit=unit, signed_contracts=qty, multiplier=100) == (total, premium)


@pytest.mark.parametrize("unit,raw,qty", [("CASH_TOTAL", "100", -1), ("CASH_TOTAL", "1", 0), ("CASH_PER_CONTRACT", "-240", 1), ("GUESSED", "240", 1)])
def test_cost_does_not_guess_units_or_direction(unit, raw, qty):
    with pytest.raises(OptionDomainError):
        normalize_position_cost(raw, unit=unit, signed_contracts=qty, multiplier=100)


def test_exact_inventory_and_stable_account_key(pair):
    observation, ownership = pair
    evidence = reconcile_account(observation, ownership)
    assert evidence.complete and not evidence.blocking_reasons
    assert evidence.position_diffs[0].unallocated_signed_contracts == 0
    current = copy(observation, executions_complete=False, lifecycle_complete=False)
    assert reconcile_account(current, ownership).complete
    assert not current.executions_complete and not current.lifecycle_complete
    changed = copy(observation.execution_target, profile_id="other", expected_generation=2)
    assert account_key(changed) == account_key(observation.execution_target)
    with pytest.raises(OptionDomainError, match="EXECUTION_TARGET_CHANGED"):
        reconcile_account(observation, copy(ownership, execution_target=changed))


def test_native_stock_inventory_preserves_unknown_empty_and_signed_quantity(pair):
    observation,_ = pair
    assert observation.stock_inventory is None and 'stock_inventory' not in observation.model_dump(mode='json')
    empty=StockInventoryEvidence(source='IB_POSITION_MULTI',positions=[],complete=True,reason_codes=[],
        as_of=observation.as_of,received_at=observation.received_at,raw_ref='e'*64)
    assert copy(observation,stock_inventory=empty.model_dump(mode='json')).stock_inventory.positions == []
    position=StockPositionEvidence(instrument_id='IBKR:100',symbol='SPY',signed_quantity='-100.125',currency='USD',
        raw_ref='f'*64,broker_as_of=observation.as_of,received_at=observation.received_at)
    stock=copy(empty,positions=[position.model_dump(mode='json')])
    assert copy(observation,stock_inventory=stock.model_dump(mode='json')).stock_inventory.positions[0].signed_quantity == '-100.125'
    for values in (dict(positions=[position.model_dump(mode='json')]*2),dict(reason_codes=['UNRESOLVED'])):
        with pytest.raises(ValidationError,match='STOCK_INVENTORY_INVALID'):
            copy(empty,**values)
    with pytest.raises(ValidationError,match='STOCK_INVENTORY_INVALID'):
        copy(observation,stock_inventory=copy(empty,provider_id='another-provider').model_dump(mode='json'))


@pytest.mark.parametrize('source', ['IB_POSITION_SUBSCRIPTION', 'IB_ACCOUNT_PORTFOLIO_STREAM'])
def test_subscription_projection_preserves_source_facts_and_blocks_unknown_ownership(pair, source):
    observation, ownership = pair
    subscribed = StockInventoryEvidence(source=source, provider_id="IBKR", positions=[],
        complete=True, reason_codes=[], as_of=observation.as_of, received_at=observation.received_at, raw_ref="e" * 64)
    current = copy(observation, stock_inventory=subscribed.model_dump(mode="json"),
                   orders_complete=False, open_order_refs=["callback-reference"])
    evidence = project_account_evidence(current, copy(ownership, lots=[]))
    assert evidence.complete and not evidence.position_diffs
    assert evidence.observation.positions == observation.positions
    assert evidence.observation.open_order_refs == ["callback-reference"]
    unresolved = project_account_evidence(current, copy(ownership, complete=False))
    assert not unresolved.complete and "OWNERSHIP_INCOMPLETE" in unresolved.blocking_reasons


def test_alpaca_callback_account_preserves_unknown_coverage_without_comparing_ledgers(pair):
    observation, ownership = pair
    source = 'ALPACA_TRADE_UPDATES'
    target = copy(observation.execution_target, broker='ALPACA')
    partial = dict(result_source=source, positions_complete=False, orders_complete=False,
                   executions_complete=False, lifecycle_complete=False)
    callback = copy(observation, execution_target=target, **partial)
    current_orders = copy(ownership, execution_target=target, lots=[])
    projected = project_account_evidence(callback, current_orders)
    assert projected.observation.positions == observation.positions
    assert projected.observation.model_dump(mode='json')['result_source'] == source
    assert projected.blocking_reasons == ['POSITIONS_INCOMPLETE'] and not projected.complete
    assert not projected.position_diffs
    with pytest.raises(ValidationError, match='ACCOUNT_SOURCE_IDENTITY_MISMATCH'):
        copy(observation, **partial)
    with pytest.raises(ValidationError, match='ACCOUNT_SOURCE_IDENTITY_MISMATCH'):
        copy(callback, positions_complete=True)


def test_external_inventory_is_not_auto_assigned(pair):
    observation, ownership = pair
    evidence = reconcile_account(observation, copy(ownership, lots=[]))
    assert not evidence.complete
    assert evidence.position_diffs[0].owned_lot_refs == []
    assert evidence.position_diffs[0].unallocated_signed_contracts == 2


def test_opposite_baskets_cannot_disappear_by_netting(pair):
    observation, ownership = pair
    positive = ownership.lots[0]
    negative = copy(positive, lot_id="lot-b", basket_id="basket-b", signed_remaining_contracts=-2)
    evidence = reconcile_account(copy(observation, positions=[]), copy(ownership, lots=[positive, negative]))
    assert evidence.position_diffs[0].unallocated_signed_contracts == 0
    assert not evidence.complete and "OPPOSING_OWNED_LOTS" in evidence.blocking_reasons


def test_missing_page_does_not_imply_zero_broker_inventory(pair):
    observation, ownership = pair
    evidence = reconcile_account(copy(observation, positions=[], positions_complete=False), ownership)
    assert evidence.position_diffs[0].broker_signed_contracts is None
    assert evidence.position_diffs[0].unallocated_signed_contracts is None
    assert "BROKER_QUANTITY_UNKNOWN" in evidence.blocking_reasons


def test_expiry_does_not_clear_a_position_without_broker_facts(pair):
    observation, ownership = pair
    expired = copy(observation, as_of="2027-10-05T14:00:00Z", received_at="2027-10-05T14:00:00Z")
    evidence = reconcile_account(expired, ownership)
    assert evidence.position_diffs[0].broker_signed_contracts == 2


def test_unknown_cost_units_and_bp_are_blocking_not_zero(pair):
    observation, ownership = pair
    pos = copy(observation.positions[0], cost_basis_unit="UNKNOWN", cost_basis_cash=None, average_premium_per_unit=None)
    evidence = reconcile_account(copy(observation, positions=[pos], bp_semantics="UNKNOWN", option_buying_power=None), ownership)
    assert {"COST_BASIS_UNIT_UNKNOWN", "BP_SEMANTICS_UNKNOWN"} <= set(evidence.blocking_reasons)
    with pytest.raises(ValidationError, match="COST_BASIS_UNIT_UNKNOWN"):
        copy(pos, cost_basis_cash="0")
    with pytest.raises(ValidationError):
        copy(observation, option_buying_power=123.45)


def test_execution_quantities_do_not_require_broker_cost_display_metadata(pair):
    observation, ownership = pair
    pos = copy(observation.positions[0], cost_basis_unit='UNKNOWN', cost_basis_cash=None, average_premium_per_unit=None)
    evidence = reconcile_account(copy(observation, positions=[pos], position_cost_required=False,
        quality_reasons=[], advisory_quality_reasons=['POSITION_COST_UNIT_UNVERIFIED']), ownership)
    assert evidence.complete and evidence.position_diffs[0].unallocated_signed_contracts == 0
    assert evidence.observation.positions[0].cost_basis_cash is None
    mismatch = copy(pos, signed_contracts=3)
    assert not reconcile_account(copy(observation, positions=[mismatch], position_cost_required=False), ownership).complete


def test_lifecycle_revision_needs_exact_current_orders_allocation(pair):
    observation, ownership = pair
    event = LifecycleEvidence(source="ib-activities", activity_id="assignment", revision=1, kind="ASSIGNMENT",
        contract_id=observation.positions[0].contract.contract_id, signed_option_contracts_delta=1,
        underlying="SPY", delivered_shares=-100, cash_delta="60000", currency="USD", effective_at=observation.as_of,
        correction_of_revision=None, raw_ref="raw-assignment-1")
    observation = copy(observation, lifecycle_events=[event], lifecycle_complete=False, executions_complete=False)
    assert reconcile_account(observation, ownership).unallocated_lifecycle == [event.revision_ref]
    owned = copy(ownership, allocated_lifecycle_refs=[event.revision_ref])
    assert reconcile_account(observation, owned).complete
    revision = copy(event, revision=2, correction_of_revision=1, cash_delta="59999", raw_ref="raw-assignment-2")
    assert not reconcile_account(copy(observation, lifecycle_events=[event, revision]), owned).complete
    with pytest.raises(OptionDomainError, match="LIFECYCLE_REVISION_CONFLICT"):
        reconcile_account(copy(observation, lifecycle_events=[event, copy(event, cash_delta="1")]), owned)


@pytest.mark.parametrize("environment", ["PAPER", "LIVE"])
def test_normalized_account_facts_accept_new_provider_without_native_format_knowledge(pair, environment):
    observation, _ = pair
    provider = "provider-v3"
    target = copy(observation.execution_target, broker=provider, environment=environment)
    instrument = provider + ":opaque-equity-ref"
    stock = StockPositionEvidence(instrument_id=instrument, symbol="QQQ", signed_quantity="-1.25", currency="USD",
        raw_ref="a"*64, broker_as_of=observation.as_of, received_at=observation.received_at)
    inventory = StockInventoryEvidence(source="native-stock-snapshot", provider_id=provider, positions=[stock],
        complete=True, reason_codes=[], as_of=observation.as_of, received_at=observation.received_at, raw_ref="b"*64)
    execution = CashExecutionEvidence(source="native-booked-execution", provider_id=provider, activity_id="full::activity-1",
        execution_id="opaque-execution-1", broker_order_id="opaque-order-1", instrument_id=instrument, symbol="QQQ",
        side="BUY", quantity="1", price="20", currency="USD", effective_at=observation.as_of,
        activity_ref="c"*64, order_ref="d"*64)
    actual = copy(observation, execution_target=target.model_dump(mode="json"),
        cash_executions=[execution.model_dump(mode="json")], stock_inventory=inventory.model_dump(mode="json"))
    assert actual.cash_executions[0].execution_id == "opaque-execution-1"
    assert actual.stock_inventory.positions[0].signed_quantity == "-1.25"
    with pytest.raises(ValidationError, match="EXPOSURE_FILLS_INVALID"):
        copy(actual, cash_executions=[{**execution.model_dump(mode="json"), "provider_id":"wrong-provider"}])
    with pytest.raises(ValidationError, match="STOCK_INVENTORY_INVALID"):
        copy(actual, stock_inventory={**inventory.model_dump(mode="json"), "provider_id":"wrong-provider"})
