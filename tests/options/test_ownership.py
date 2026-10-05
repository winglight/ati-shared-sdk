from copy import deepcopy

import pytest

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ClosingLotAllocation, ExecutionTarget, Fill, OrderGroup
from ati_shared_sdk.common.options.ownership import owned_lot_id, project_owned_lots


def objects(golden):
    groups = {value["order_group_id"]: OrderGroup.model_validate(value) for value in golden["order_groups"]}
    target = next(iter(groups.values())).execution_target
    fills = [Fill.model_validate(value) for value in golden["fills"]]
    allocations = {golden["order_groups"][1]["order_group_id"]: [ClosingLotAllocation(lot_id=owned_lot_id(target, fill.fill_id), leg_id=fill.leg_id, contracts=2) for fill in fills[:2]]}
    return target, groups, fills, allocations


def test_complete_round_replays_unique_actual_quantities_without_parent_summary(golden):
    target, groups, fills, allocations = objects(golden)
    result = project_owned_lots(target, groups, fills, allocations=allocations)
    assert len(result.lots) == 2 and not result.reasons
    assert all(lot.open_contracts == lot.closed_contracts == 2 and lot.signed_remaining == lot.reserved_contracts == 0 for lot in result.lots.values())
    assert project_owned_lots(target, groups, list(reversed(fills)), allocations=allocations) == result


def test_bust_and_excess_close_preserve_opposite_exposure_and_reservation_deficits(golden):
    target, groups, fills, allocations = objects(golden)
    fills[0] = Fill.model_validate({**fills[0].model_dump(), "is_bust": True, "revision": 2})
    fills[2] = Fill.model_validate({**fills[2].model_dump(), "contracts": 3, "revision": 2})
    result = project_owned_lots(target, groups, fills, allocations=allocations)
    lot = result.lots[owned_lot_id(target, fills[0].fill_id)]
    assert (lot.open_contracts, lot.closed_contracts, lot.signed_remaining) == (0, 3, -3)
    assert result.reasons >= {"OWNED_LOT_OVERCLOSED", "ORDER_OVERFILLED"}
    fills[2] = Fill.model_validate({**fills[2].model_dump(), "is_bust": True, "revision": 3})
    result = project_owned_lots(target, groups, fills, allocations=allocations)
    lot = result.lots[lot.lot_id]
    assert (lot.closed_contracts, lot.reserved_contracts, lot.signed_remaining) == (0, 2, 0)
    assert "CLOSE_RESERVATION_DEFICIT" in result.reasons


def test_multi_lot_close_allocation_is_deterministic_and_never_clips_an_overfill(golden):
    target, groups, fills, allocations = objects(golden)
    fills = [Fill.model_validate({**fill.model_dump(), "contracts": 1}) for fill in fills[:2]] + fills[2:]
    additional = Fill.model_validate({**fills[0].model_dump(), "fill_id": "second-long", "broker_execution_id": "second-native-long"})
    fills.append(additional)
    close_id = golden["order_groups"][1]["order_group_id"]
    allocations[close_id][0] = ClosingLotAllocation(lot_id=owned_lot_id(target, fills[0].fill_id), leg_id=fills[0].leg_id, contracts=1)
    allocations[close_id].append(ClosingLotAllocation(lot_id=owned_lot_id(target, additional.fill_id), leg_id=additional.leg_id, contracts=1))
    fills[2] = Fill.model_validate({**fills[2].model_dump(), "contracts": 3})
    result = project_owned_lots(target, groups, fills, allocations=allocations)
    reversed_result = project_owned_lots(target, groups, list(reversed(fills)), allocations={close_id: list(reversed(allocations[close_id]))})
    assert result == reversed_result
    assert sorted(lot.closed_contracts for lot in result.lots.values() if lot.direction == 1) == [1, 2]
    assert sum(lot.signed_remaining for lot in result.lots.values() if lot.direction == 1) == -1


def test_missing_journal_or_lot_is_not_invented_from_a_broker_position(golden):
    target, groups, fills, allocations = objects(golden)
    result = project_owned_lots(target, groups, fills[2:], allocations=allocations)
    assert not result.lots and "CLOSE_LOT_MISSING" in result.reasons
    result = project_owned_lots(target, {}, fills, allocations={})
    assert not result.lots and result.reasons == {"UNJOURNALED_EXECUTION"}


def test_duplicate_native_execution_or_unreduced_revisions_are_rejected(golden):
    target, groups, fills, allocations = objects(golden)
    for extra in (fills[0], Fill.model_validate({**fills[0].model_dump(), "revision": 2}),
                  Fill.model_validate({**fills[0].model_dump(), "fill_id": "different-domain-id"})):
        with pytest.raises(OptionDomainError, match="FILL_IDENTITY_CONFLICT"):
            project_owned_lots(target, groups, fills + [extra], allocations=allocations)


def test_financial_lot_identity_survives_profile_switch_and_zero_net_does_not_hide_other_basket(golden):
    target, groups, fills, allocations = objects(golden)
    switched = ExecutionTarget.model_validate({**target.model_dump(), "profile_id": "replacement", "expected_generation": 99})
    assert owned_lot_id(target, fills[0].fill_id) == owned_lot_id(switched, fills[0].fill_id)
    opening = golden["order_groups"][0]
    other = deepcopy(opening)
    other.update(order_group_id="other", command_id="other-command", basket_id="other-basket", round_id="other-round")
    other["legs"][0].update(side="SELL", position_intent="SELL_TO_OPEN")
    other["legs"][1].update(side="BUY", position_intent="BUY_TO_OPEN")
    groups["other"] = OrderGroup.model_validate(other)
    opposite = Fill.model_validate({**fills[0].model_dump(), "fill_id": "opposite", "broker_execution_id": "opposite-native", "order_group_id": "other", "side": "SELL"})
    result = project_owned_lots(switched, groups, [fills[0], opposite], allocations={})
    assert sum(lot.signed_remaining for lot in result.lots.values()) == 0
    assert "CROSS_BASKET_OPPOSITE_EXPOSURE" in result.reasons


def test_released_quantity_can_receive_late_facts_but_never_looks_clean(golden):
    target, groups, fills, allocations = objects(golden)
    result = project_owned_lots(target, groups, fills, allocations=allocations, released_groups=frozenset(allocations))
    assert all(lot.signed_remaining == 0 for lot in result.lots.values())
    assert "EXECUTION_AFTER_ALLOCATION_RELEASE" in result.reasons
