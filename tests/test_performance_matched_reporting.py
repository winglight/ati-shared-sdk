from copy import deepcopy
from decimal import Decimal

import pytest

from ati_shared_sdk.common.accounting.performance import PerformanceLedger


def fill(identifier, side, effect=None, *, owner="owner-A", qty=1, links=(), **extra):
    return dict(
        adapter_execution_id=f"fill-{identifier}",
        order_id=str(identifier),
        adapter_id="ib",
        account="TEST",
        contract_fingerprint="conid:1",
        symbol="MNQ",
        sec_type="FUT",
        fill_time=f"2026-10-16T10:{identifier:02}:00Z",
        quantity=qty,
        price=100 + identifier,
        commission=0,
        currency="USD",
        commission_currency="USD",
        price_multiplier=2,
        side=side,
        position_effect=effect,
        metrics_owner_id=owner,
        entry_order_links=list(links),
        **extra,
    )


def link(order, qty=1):
    return {"order_id": str(order), "quantity": qty}


def report(rows, **filters):
    return PerformanceLedger(rows).snapshot(reporting_policy="paper_matched_only", **filters)


def test_matched_portions_keep_prorated_fees_and_leave_facts_unchanged():
    opening = fill(1, "BUY", "OPEN", qty=2)
    opening["commission"] = 4
    closing = fill(2, "SELL", "CLOSE", qty=3, links=[link(1, 2)])
    closing["commission"] = 6
    ledger = PerformanceLedger([opening, closing])
    original = deepcopy(ledger.to_read_model())
    actual = ledger.snapshot(reporting_policy="paper_matched_only")
    assert actual["quality"]["status"] == "PARTIAL"
    assert actual["quality"]["issues"] == []
    assert actual["metrics"]["grossRealizedPnl"] == "4"
    assert Decimal(actual["metrics"]["fees"]) == 8
    assert Decimal(actual["metrics"]["netRealizedPnl"]) == -4
    assert actual["reportingScope"]["matchedQuantity"] == "2"
    assert actual["reportingScope"]["excludedQuantity"] == "1"
    assert actual["reportingScope"]["excludedExecutionCount"] == 1
    assert ledger.to_read_model() == original
    assert ledger.snapshot()["quality"]["status"] == "INCOMPLETE"
    assert ledger.snapshot(reporting_policy="paper_matched_only") == actual


def test_unclosed_opening_remainder_not_charged_to_matched_pnl():
    opening = fill(1, "BUY", "OPEN", qty=3)
    opening["commission"] = 6
    closing = fill(2, "SELL", "CLOSE", links=[link(1)])
    closing["commission"] = 1
    actual = report([opening, closing])
    assert actual["quality"]["status"] == "PARTIAL"
    assert Decimal(actual["metrics"]["netRealizedPnl"]) == -1
    assert actual["reportingScope"]["excludedQuantity"] == "2"
    assert actual["reportingScope"]["exclusions"][0]["reason"] == "UNMATCHED_OPENING_REMAINDER"


@pytest.mark.parametrize("rows", [[fill(1, "BUY", "OPEN")], [fill(1, "SELL", "CLOSE")], []])
def test_no_matched_events_is_empty_with_null_metrics(rows):
    actual = report(rows)
    assert actual["quality"]["status"] == "EMPTY"
    assert actual["quality"]["metricStatus"] == "UNAVAILABLE"
    assert actual["reportingScope"]["hasMatchedTrades"] is False
    assert actual["metrics"]["netRealizedPnl"] is None
    assert actual["byDay"] == []


def test_explicit_open_prevents_orphan_cascade_and_keeps_valid_pair_visible():
    actual = report(
        [
            fill(1, "BUY", "OPEN"),
            fill(2, "SELL", "CLOSE", links=[link(999)]),
            fill(3, "SELL", "OPEN", owner="B"),
            fill(4, "BUY", "CLOSE", owner="B", links=[link(3)]),
        ]
    )
    assert actual["quality"]["status"] == "PARTIAL"
    assert Decimal(actual["metrics"]["netRealizedPnl"]) == -2
    assert actual["reportingScope"]["matchedExecutionCount"] == 1
    assert actual["reportingScope"]["excludedExecutionCount"] == 2


def test_hard_ambiguity_cannot_be_excluded():
    actual = report(
        [fill(1, "BUY", "OPEN"), fill(2, "SELL", "OPEN", qty=2, raw_payload={"position": 3})]
    )
    assert actual["quality"]["status"] == "INCOMPLETE"
    assert actual["quality"]["issues"][0]["code"] == "POSITION_EFFECT_EVIDENCE_CONFLICT"
    assert actual["metrics"]["netRealizedPnl"] is None


def test_scope_filters_and_trusted_policy_transit_preserve_strict_override():
    rows = [
        fill(1, "BUY", "OPEN"),
        fill(2, "SELL", "CLOSE", links=[link(1)]),
        fill(3, "SELL", "CLOSE", owner="B"),
    ]
    rows[2]["symbol"] = "NQ"
    ledger = PerformanceLedger(rows)
    ledger.reporting_policy = "paper_matched_only"
    restored = PerformanceLedger.from_read_model(ledger.to_read_model())
    actual = restored.snapshot(symbols={"MNQ"})
    assert actual["quality"]["status"] == "COMPLETE"
    assert actual["reportingScope"]["excludedQuantity"] == "0"
    assert restored.snapshot(reporting_policy="strict")["quality"]["status"] == "INCOMPLETE"
    assert restored.snapshot(owners={"B"})["quality"]["status"] == "EMPTY"


def test_same_execution_ids_in_distinct_adapters_keep_fee_and_count_identity():
    rows = []
    for adapter, opening_fee in [("one", 2), ("two", 6)]:
        opening = fill(1, "BUY", "OPEN", qty=2)
        closing = fill(2, "SELL", "CLOSE", links=[link(1)])
        opening["adapter_id"] = closing["adapter_id"] = adapter
        opening["commission"] = opening_fee
        rows.extend([opening, closing])
    actual = report(rows)
    assert actual["quality"]["status"] == "PARTIAL"
    assert Decimal(actual["metrics"]["fees"]) == 4
    assert Decimal(actual["metrics"]["netRealizedPnl"]) == 0
    assert actual["reportingScope"]["matchedExecutionCount"] == 2
    assert actual["reportingScope"]["excludedExecutionCount"] == 2
    assert actual["reportingScope"]["excludedQuantity"] == "2"


def test_complete_roundtrip_fees_and_duplicate_replay():
    opening = fill(1, "SELL", "OPEN")
    closing = fill(2, "BUY", "CLOSE", links=[link(1)])
    opening["commission"], closing["commission"] = 2, 3
    actual = report([opening, closing])
    assert actual["quality"]["status"] == "COMPLETE"
    assert actual["metrics"]["netRealizedPnl"] == "-7"
    assert actual["metrics"]["tradeCount"] == 1
    assert actual["reportingScope"]["excludedExecutionCount"] == 0
    assert report([opening, closing, opening, closing]) == actual


@pytest.mark.parametrize("fee", [None])
def test_unresolved_fee_is_hard_even_with_valid_matched_portion(fee):
    opening = fill(1, "BUY", "OPEN")
    opening["commission"] = fee
    actual = report([opening, fill(2, "SELL", "CLOSE", links=[link(1)])])
    assert actual["quality"]["status"] == "INCOMPLETE"
    assert actual["quality"]["metricStatus"] == "UNAVAILABLE"
    assert actual["metrics"]["netRealizedPnl"] is None


def test_partial_exits_allocate_entry_fees_once_across_windows():
    from datetime import datetime, timezone

    opening = fill(1, "BUY", "OPEN", qty=3)
    opening["commission"] = 6
    rows = [
        opening,
        fill(2, "SELL", "CLOSE", links=[link(1)]),
        fill(3, "SELL", "CLOSE", qty=2, links=[link(1, 2)]),
    ]
    boundary = datetime(2026, 10, 16, 10, 3, tzinfo=timezone.utc)
    first = report(rows, end=boundary)
    second = report(rows, start=boundary)
    whole = report(rows)
    assert Decimal(first["metrics"]["fees"]) == 2
    assert Decimal(second["metrics"]["fees"]) == 4
    assert Decimal(whole["metrics"]["fees"]) == 6
    assert Decimal(first["metrics"]["netRealizedPnl"]) + Decimal(
        second["metrics"]["netRealizedPnl"]
    ) == Decimal(whole["metrics"]["netRealizedPnl"])
    assert first["reportingScope"]["excludedQuantity"] == "2"
    assert second["reportingScope"]["excludedQuantity"] == "0"


def test_conflicting_execution_remains_hard_alongside_valid_pair():
    rows = [fill(1, "BUY", "OPEN"), fill(2, "SELL", "CLOSE", links=[link(1)])]
    conflict = dict(rows[0], price=999)
    actual = report(rows + [conflict])
    assert actual["quality"]["status"] == "INCOMPLETE"
    assert any(i["code"] == "CONFLICTING_EXECUTION_ID" for i in actual["quality"]["issues"])


@pytest.mark.parametrize("problem", ["closing_fee", "invalid_link"])
def test_other_hard_errors_remain_unavailable_alongside_pair(problem):
    rows = [fill(1, "BUY", "OPEN"), fill(2, "SELL", "CLOSE", links=[link(1)])]
    if problem == "closing_fee":
        rows[1]["commission"] = None
    else:
        rows.append(fill(3, "SELL", "CLOSE", links=[link(1, -1)]))
    actual = report(rows)
    assert actual["quality"]["status"] == "INCOMPLETE"
    assert actual["quality"]["metricStatus"] == "UNAVAILABLE"
    assert actual["metrics"]["netRealizedPnl"] is None
    assert actual["quality"]["issues"]
    assert all("account" not in item for item in actual["quality"]["issues"])
    assert all("account" not in item for item in actual["reportingScope"]["exclusions"])



def test_matched_snapshot_avoids_serialization_and_preserves_source(monkeypatch):
    rows = [fill(1, 'BUY', 'OPEN'), fill(2, 'SELL', 'CLOSE', links=[link(1)])]
    rows[0]['commission'] = '0.25'
    rows[1]['commission'] = '0.75'
    ledger = PerformanceLedger(rows)
    original = deepcopy(ledger.to_read_model())
    strict = ledger.snapshot()
    def forbidden():
        raise AssertionError('A scoped snapshot must not serialize the entire ledger')
    monkeypatch.setattr(ledger, 'to_read_model', forbidden)
    matched = ledger.snapshot(reporting_policy='paper_matched_only')
    # Matched scope counts only closing executions; financial totals and
    # complete round statistics remain identical for fully paired facts.
    for key in strict['metrics']:
        if key not in {'fillCount', 'filledOrderCount'}:
            assert matched['metrics'][key] == strict['metrics'][key]
    for cycle in matched['rounds']:
        cycle['net'] = 999999
    assert PerformanceLedger.to_read_model(ledger) == original
    assert ledger.snapshot() == strict


def test_orphan_eligibility_index_keeps_account_and_instrument_identity():
    orphan = fill(1, 'SELL', 'CLOSE', links=[link(999)])
    hard = fill(2, 'SELL', 'CLOSE', links=[{'order_id': '999', 'quantity': -1}])
    hard['commission'] = None
    ledger = PerformanceLedger([orphan, hard])
    result = ledger.snapshot(reporting_policy='paper_matched_only')
    assert result['quality']['status'] == 'INCOMPLETE'
    assert result['metrics']['netRealizedPnl'] is None
    assert 'INVALID_ENTRY_LINK' in {i['code'] for i in result['quality']['issues']}
    assert 'PENDING_FEES' in {i['code'] for i in result['quality']['issues']}


def test_fractional_partial_exit_counts_once_without_rounding_or_split_double_count():
    opening = fill(1, 'BUY', 'OPEN', qty='1.5')
    close_a = fill(2, 'SELL', 'CLOSE', qty='0.25', links=[link(1, '0.25')])
    close_b = fill(3, 'SELL', 'CLOSE', qty='0.25', links=[link(1, '0.25')])
    actual = report([opening, close_a, close_b])
    assert actual['metrics']['realizedTradeCount'] == 1
    assert actual['metrics']['completedTradeCount'] == 0
    assert Decimal(actual['metrics']['netRealizedPnl']) != 0
    assert actual['byDay'][0]['realizedTradeCount'] == 1
    assert actual['contributions'][0]['realizedTradeCount'] == 1
    # Finishing the remaining quantity completes the same cycle, not a second
    # realized trade; another newly opened/partially closed cycle counts again.
    final_close = fill(4, 'SELL', 'CLOSE', qty='1', links=[link(1, '1')])
    completed = report([opening, close_a, close_b, final_close])
    assert completed['metrics']['realizedTradeCount'] == 1
    assert completed['metrics']['completedTradeCount'] == 1
    second_open = fill(5, 'BUY', 'OPEN', qty='2')
    second_close = fill(6, 'SELL', 'CLOSE', qty='0.1', links=[link(5, '0.1')])
    twice = report([opening, close_a, close_b, final_close, second_open, second_close])
    assert twice['metrics']['realizedTradeCount'] == 2
    assert twice['metrics']['completedTradeCount'] == 1


def test_partial_exit_is_counted_in_each_selected_period_but_once_in_combined_scope():
    from datetime import datetime, timezone
    rows = [fill(1, 'BUY', 'OPEN', qty=3),
            fill(2, 'SELL', 'CLOSE', links=[link(1)]),
            fill(3, 'SELL', 'CLOSE', links=[link(1)])]
    rows[2]['fill_time'] = '2026-10-17T15:00:00Z'
    ledger = PerformanceLedger(rows)
    cutoff = datetime(2026,10,17,tzinfo=timezone.utc)
    assert ledger.snapshot(reporting_policy='paper_matched_only',end=cutoff)['metrics']['realizedTradeCount'] == 1
    assert ledger.snapshot(reporting_policy='paper_matched_only',start=cutoff)['metrics']['realizedTradeCount'] == 1
    assert ledger.snapshot(reporting_policy='paper_matched_only')['metrics']['realizedTradeCount'] == 1
