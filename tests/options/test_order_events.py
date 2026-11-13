from itertools import permutations

import pytest
from pydantic import ValidationError

from ati_shared_sdk.common.options.errors import OptionDomainError
from ati_shared_sdk.common.options.models import ExecutionTarget
from ati_shared_sdk.common.options.order_events import BROKER_FACT, BrokerCorrelation, client_order_reference, project_group_progress


TARGET = ExecutionTarget(broker="IBKR", environment="PAPER", account_id="account", profile_id="profile", expected_generation=1)
CORRELATION = dict(client_order_ref="atiopt_fixture", broker_order_id=None, broker_order_session_key=None)
EXECUTION = dict(kind="EXECUTION", correlation=CORRELATION, broker_execution_id="native.001.01", contract_id="opt_" + "a" * 64,
    leg_id=None, revision=1, side="BUY", contracts=1, price="1.000000000001", multiplier=100, effective_at="2026-10-05T14:00:00Z", is_bust=False)


def test_client_reference_is_bounded_and_survives_reconnect_but_not_account_or_group_changes():
    first = client_order_reference(TARGET, "group")
    assert len(first) == 47
    assert first == client_order_reference(ExecutionTarget(**{**TARGET.model_dump(), "profile_id": "other", "expected_generation": 4}), "group")
    assert first != client_order_reference(TARGET, "other")
    assert first != client_order_reference(ExecutionTarget(**{**TARGET.model_dump(), "account_id": "other"}), "group")


@pytest.mark.parametrize("changes", [{"contracts": 1.0}, {"contracts": True}, {"contracts": 0}, {"contracts": None},
    {"price": 1.0}, {"price": "-1"}, {"price": "0.0000000000001"}, {"contract_id": "SPY"},
    {"revision": 0}, {"broker_execution_id": " native.001.01"}, {"effective_at": "2026-10-05T14:00:00+00:00"}, {"filled_groups": 1}])
def test_normalized_facts_reject_ambiguous_or_lossy_economic_evidence(changes):
    with pytest.raises((ValidationError, OptionDomainError)):
        BROKER_FACT.validate_python({**EXECUTION, **changes})


def test_sparse_bust_and_negative_fee_remain_independent_facts():
    value = BROKER_FACT.validate_python({**EXECUTION, "is_bust": True, "contracts": None, "price": None})
    assert value.is_bust and value.contracts is None
    value = BROKER_FACT.validate_python(dict(kind="FEE", correlation=CORRELATION, broker_execution_id="native.001.01",
        contract_id=EXECUTION["contract_id"], leg_id=None, revision=1, fee_cash="-0.123456789012", currency="USD", status="FINAL",
        effective_at=EXECUTION["effective_at"]))
    assert value.fee_cash == "-0.123456789012"


@pytest.mark.parametrize("correlation", [dict(client_order_ref=None, broker_order_id="1", broker_order_session_key=None),
    dict(client_order_ref=None, broker_order_id=None, broker_order_session_key="session"),
    dict(client_order_ref=None, broker_order_id=None, broker_order_session_key=None)])
def test_native_session_namespace_is_mandatory(correlation):
    with pytest.raises((ValidationError, OptionDomainError)):
        BrokerCorrelation(**correlation)


def test_parent_reported_filled_has_no_quantity_and_remains_allocation_pending_until_all_legs_exist():
    targets = {"long": 2, "short": 2}
    for actual, status in [({}, "ACKNOWLEDGED"), ({"long": 2}, "PARTIALLY_FILLED"), ({"long": 2, "short": 1}, "PARTIALLY_FILLED")]:
        state = project_group_progress("SUBMISSION_UNKNOWN", targets, actual, {"FILLED"})
        assert state.status == status and state.reasons == {"ALLOCATION_PENDING"}
    assert project_group_progress("ACKNOWLEDGED", targets, targets, {"FILLED"}).reasons == set()


def test_status_event_order_does_not_revive_cancelled_order_and_full_late_fills_remain_real():
    targets = {"long": 2, "short": 2}
    for ordered in permutations(["ACKNOWLEDGED", "CANCEL_PENDING", "CANCELED"]):
        statuses, status = set(), "SENDING"
        for value in ordered:
            statuses.add(value)
            status = project_group_progress(status, targets, {"long": 1}, statuses).status
        assert status == "CANCELED"
        assert project_group_progress(status, targets, targets, statuses).status == "FILLED"
    assert project_group_progress("FILLED", targets, {"long": 1}, {"FILLED"}).reasons == {"ALLOCATION_PENDING"}
    assert project_group_progress("FILLED", targets, {"long": 3, "short": 2}, {"FILLED"}).reasons == {"ORDER_OVERFILLED"}
    assert project_group_progress("CANCELED", targets, {}, {"CANCELED", "REJECTED"}).status == "SUBMISSION_UNKNOWN"
    assert project_group_progress("SUBMISSION_UNKNOWN", targets, {}, set()).status == "SUBMISSION_UNKNOWN"


def test_exact_complete_leg_fills_settle_cancel_fill_race_in_every_status_order():
    targets = {"long": 2, "short": 2}
    for ordered in permutations(["ACKNOWLEDGED", "CANCEL_PENDING", "CANCELED", "FILLED"]):
        statuses, status = set(), "SENDING"
        for value in ordered:
            statuses.add(value)
            state = project_group_progress(status, targets, targets, statuses)
            status = state.status
        assert state.status == "FILLED"
        assert state.reasons == set()
        assert statuses == {"ACKNOWLEDGED", "CANCEL_PENDING", "CANCELED", "FILLED"}


@pytest.mark.parametrize("actual", [{}, {"long": 2}, {"long": 2, "short": 1}, {"long": 3, "short": 2}])
def test_cancel_fill_race_still_blocks_missing_partial_busted_and_overfilled_allocations(actual):
    state = project_group_progress("FILLED", {"long": 2, "short": 2}, actual, {"FILLED", "CANCELED"})
    assert "BROKER_TERMINAL_CONFLICT" in state.reasons
    assert ("ORDER_OVERFILLED" in state.reasons) == (actual.get("long", 0) > 2)


@pytest.mark.parametrize("other", ["REJECTED", "EXPIRED"])
def test_exact_fills_never_erase_other_conflicting_terminal_observations(other):
    targets = {"long": 2, "short": 2}
    for statuses in ({"FILLED", other}, {"FILLED", "CANCELED", other}, {"CANCELED", other}):
        state = project_group_progress("FILLED", targets, targets, statuses)
        assert "BROKER_TERMINAL_CONFLICT" in state.reasons


def test_fill_bust_reinstates_cancel_fill_conflict_without_reviving_a_working_order():
    targets = {"long": 1, "short": 1}
    statuses = {"FILLED", "CANCELED"}
    assert not project_group_progress("FILLED", targets, targets, statuses).reasons
    busted = project_group_progress("FILLED", targets, {"long": 1}, statuses)
    assert busted.status == "CANCELED"
    assert busted.reasons == {"BROKER_TERMINAL_CONFLICT", "ALLOCATION_PENDING"}


@pytest.mark.parametrize("facts", [[], [EXECUTION] * 17, [EXECUTION, EXECUTION],
    [dict(kind="BATCH", facts=[EXECUTION])],
    [dict(kind="STATUS", correlation=CORRELATION, status=status, effective_at=EXECUTION["effective_at"]) for status in ("FILLED", "CANCELED")]])
def test_batch_is_bounded_nonrecursive_and_has_only_one_parent_status(facts):
    with pytest.raises((ValidationError, OptionDomainError)):
        BROKER_FACT.validate_python(dict(kind="BATCH", facts=facts))


def test_child_link_has_canonical_contract_and_requires_parent_client_reference():
    fact = dict(kind="LEG_LINK", contract_id=EXECUTION["contract_id"],
        correlation=dict(client_order_ref="atiopt_parent", broker_order_id="child", broker_order_session_key="native-uuid"))
    assert BROKER_FACT.validate_python(fact).contract_id == EXECUTION["contract_id"]
    fact["correlation"]["client_order_ref"] = None
    with pytest.raises((ValidationError, OptionDomainError)): BROKER_FACT.validate_python(fact)
