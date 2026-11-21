from concurrent.futures import ThreadPoolExecutor
import pytest
from ati_shared_sdk.common.filled_entry_budget import FilledEntryBudget, trading_day_key
from ati_shared_sdk.common.risk_runtime import evaluate_daily_trade_limit_rule

T="2024-01-11T14:30:00Z"

def test_only_first_opening_fill_counts_and_partial_reports_are_idempotent():
    b=FilledEntryBudget()
    assert b.reserve("one",T,limit=5)
    assert b.counts()=={} and b.reserved_count()==1
    assert b.record_fill("one",T,quantity=20)
    assert not b.record_fill("one","2024-01-12T14:30:00Z",quantity=80)
    assert not b.record_fill("exit",T,quantity=100,entry=False)
    assert b.counts()=={"2024-01-11":1} and b.reserved_count()==0
    assert not b.release("one")
    assert b.counts()=={"2024-01-11":1}

@pytest.mark.parametrize("reason",["reject","cancel","not_filled","position_already_open"])
def test_unfilled_release_never_consumes_a_trade(reason):
    b=FilledEntryBudget()
    assert b.reserve(reason,T,limit=1)
    assert not b.reserve("next",T,limit=1)
    assert b.release(reason)
    assert not b.release(reason)
    assert b.counts()=={}
    assert b.reserve("next",T,limit=1)

def test_concurrent_pending_reservations_cannot_exceed_daily_capacity():
    b=FilledEntryBudget()
    with ThreadPoolExecutor(max_workers=8) as pool:
        accepted=list(pool.map(lambda i:b.reserve(str(i),T,limit=5),range(40)))
    assert sum(accepted)==5 and b.reserved_count()==5 and b.counts()=={}
    restored=FilledEntryBudget.restore(b.snapshot())
    assert restored.snapshot()==b.snapshot()
    assert not restored.reserve("40",T,limit=5)

def test_reservation_crosses_midnight_but_count_belongs_to_first_fill_day():
    b=FilledEntryBudget(timezone_name="America/New_York")
    assert b.reserve("one","2024-01-12T04:59:00Z",limit=1)
    assert not b.reserve("two","2024-01-12T05:01:00Z",limit=1)
    assert b.record_fill("one","2024-01-12T05:01:00Z",quantity=1)
    assert b.counts()=={"2024-01-12":1}
    assert b.reserve("two","2024-01-13T05:01:00Z",limit=1)
    assert trading_day_key(T,session_day="2024-01-12")=="2024-01-12"

def test_restored_daily_counts_drive_capacity_and_are_independent_snapshots():
    tomorrow = "2024-01-12T14:30:00Z"
    budget = FilledEntryBudget()
    assert budget.record_fill("first", T, quantity=1)
    assert budget.reserve("pending", T, limit=2)
    restored = FilledEntryBudget.restore(budget.snapshot())

    assert not restored.has_capacity(T, limit=2)
    assert restored.has_capacity(T, limit=2, exclude_order_id="pending")
    assert restored.has_capacity(T, limit=0)
    saved_counts = restored.counts()
    assert restored.record_fill("pending", tomorrow, quantity=1)
    assert not restored.record_fill("pending", T, quantity=1)
    assert restored.counts() == {"2024-01-11": 1, "2024-01-12": 1}
    assert saved_counts == {"2024-01-11": 1}
    assert not restored.has_capacity(tomorrow, limit=1)

def test_pending_capacity_has_a_distinct_reason_and_never_looks_like_a_fill():
    result=evaluate_daily_trade_limit_rule(rule_id="daily",rule_type="daily_trade_limit",
        scope="preEntry",signal={"timestamp":T},params={"maxTradesPerDay":5},
        trade_count_by_day={"2024-01-11":2},reserved_entry_count_by_day={"2024-01-11":3})
    assert result["decision"]=="block"
    assert result["reasonCode"]=="DAILY_ENTRY_CAPACITY_RESERVED"
    assert result["metrics"]["currentTradesForDay"]==2

@pytest.mark.parametrize("quantity",[True,float("nan"),float("inf"),"1"])
def test_invalid_fill_does_not_mutate_state(quantity):
    b=FilledEntryBudget()
    with pytest.raises(ValueError):b.record_fill("one",T,quantity=quantity)
    assert b.counts()=={}
