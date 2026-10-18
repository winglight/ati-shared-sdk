from datetime import datetime, timezone
from decimal import Decimal

from ati_shared_sdk.common.accounting.performance import PerformanceLedger, period_bounds


def fill(identifier, order, side, qty, price, owner, fee, **extra):
    return dict(
        adapter_execution_id=identifier,
        order_id=order,
        adapter_id="ib",
        account="a",
        instrument_id="stock:X",
        symbol="X",
        sec_type="STK",
        currency="USD",
        commission_currency="USD",
        side=side,
        quantity=qty,
        price=price,
        metrics_owner_id=owner,
        commission=fee,
        fill_time="2026-10-01T14:00:00Z",
        **extra,
    )


def sample():
    return [
        fill("a", 1, "BUY", 10, 100, "A", 1),
        fill("b", 2, "BUY", 20, 110, "B", 2),
        fill(
            "c",
            3,
            "SELL",
            20,
            120,
            "RISK",
            3,
            entry_order_links=[{"order_id": 1, "quantity": 10}, {"order_id": 2, "quantity": 10}],
        ),
    ]


def test_different_cost_shared_close_and_opening_fees():
    ledger = PerformanceLedger(sample())
    assert Decimal(ledger.snapshot()["metrics"]["netRealizedPnl"]) == 294
    a = ledger.snapshot(owners={"A"})["metrics"]
    b = ledger.snapshot(owners={"B"})["metrics"]
    assert Decimal(a["netRealizedPnl"]) == Decimal("197.5")
    assert Decimal(b["netRealizedPnl"]) == Decimal("96.5")
    assert a["tradeCount"] == 1 and b["tradeCount"] == 0
    assert ledger.snapshot(owners={"RISK"})["metrics"]["netRealizedPnl"] == "0"


def test_pre_period_cost_and_fees_are_not_counted_twice():
    # Read window may exclude opening execution; the replay still includes it.
    rows = sample()
    rows[0]["fill_time"] = rows[1]["fill_time"] = "2026-09-30T14:00:00Z"
    snap = PerformanceLedger(rows).snapshot(start=datetime(2026, 10, 1, tzinfo=timezone.utc))
    assert Decimal(snap["metrics"]["netRealizedPnl"]) == 297
    assert snap["rounds"][0]["net"] == Decimal("197.5")


def test_duplicate_execution_is_idempotent_and_correction_rebuilds():
    rows = sample()
    assert (
        PerformanceLedger(rows + [rows[-1]]).revision == PerformanceLedger(reversed(rows)).revision
    )
    assert (
        PerformanceLedger(rows + [rows[-1]]).snapshot()["metrics"]["netRealizedPnl"]
        == PerformanceLedger(rows).snapshot()["metrics"]["netRealizedPnl"]
    )
    corrected = [*rows[:-1], {**rows[-1], "commission": 4}]
    assert Decimal(PerformanceLedger(corrected).snapshot()["metrics"]["netRealizedPnl"]) == 293
    conflicting = PerformanceLedger(rows + [corrected[-1]]).snapshot()
    assert conflicting["quality"]["status"] == "INCOMPLETE"
    assert conflicting["metrics"]["netRealizedPnl"] is None


def test_partial_fills_consume_order_links_only_once():
    rows = sample()
    close = rows.pop()
    rows.extend(
        [
            {**close, "adapter_execution_id": "c1", "quantity": 10, "commission": 1.5},
            {**close, "adapter_execution_id": "c2", "quantity": 10, "commission": 1.5},
        ]
    )
    snap = PerformanceLedger(rows).snapshot()
    assert snap["quality"]["status"] == "COMPLETE"
    assert Decimal(snap["metrics"]["netRealizedPnl"]) == 294


def test_partial_close_children_share_parent_link_consumption():
    rows = [fill("a", 1, "BUY", 20, 100, "A", 0), fill("b", 2, "BUY", 20, 110, "B", 0)]
    links = [{"order_id": 1, "quantity": 10}, {"order_id": 2, "quantity": 10}]
    rows += [
        fill("c1", 30, "SELL", 10, 120, "RISK", 0, parent_order_id=3, entry_order_links=links),
        fill("c2", 31, "SELL", 10, 120, "RISK", 0, parent_order_id=3, entry_order_links=links),
    ]
    ledger = PerformanceLedger(rows)
    assert ledger.snapshot()["quality"]["status"] == "COMPLETE"
    assert Decimal(ledger.snapshot(owners={"A"})["metrics"]["netRealizedPnl"]) == 200
    assert Decimal(ledger.snapshot(owners={"B"})["metrics"]["netRealizedPnl"]) == 100


def test_confirmed_commission_rebate_retains_sign():
    rows = [fill("a", 1, "BUY", 1, 100, "A", -0.1), fill("b", 2, "SELL", 1, 110, "A", 0.2)]
    snap = PerformanceLedger(rows).snapshot()
    assert Decimal(snap["metrics"]["fees"]) == Decimal("0.1")
    assert Decimal(snap["metrics"]["netRealizedPnl"]) == Decimal("9.9")


def test_captured_fill_ownership_wins_over_later_order_annotations():
    rows = sample()
    for row in rows:
        row["adapter_metadata"] = {
            "extensions": {
                "accounting": {
                    "ownership": {
                        "ownerId": row["metrics_owner_id"],
                        "packageId": 1,
                        "versionId": 2,
                        "entryLinks": row.get("entry_order_links", []),
                    }
                }
            }
        }
        row.update(
            metrics_owner_id="CHANGED", package_id=99, package_version_id=99, entry_order_links=[]
        )
    ledger = PerformanceLedger(rows)
    snap = ledger.snapshot(package_id=1, version_id=2)
    assert snap["quality"]["status"] == "COMPLETE"
    assert Decimal(snap["metrics"]["netRealizedPnl"]) == 294
    assert Decimal(ledger.snapshot(owners={"A"})["metrics"]["netRealizedPnl"]) == Decimal("197.5")


def test_missing_cost_and_unknown_fee_never_become_zero():
    close = sample()[-1]
    assert PerformanceLedger([close]).snapshot()["metrics"]["netRealizedPnl"] is None
    rows = sample()
    rows[0]["commission"] = None
    assert PerformanceLedger(rows).snapshot()["metrics"]["netRealizedPnl"] is None


def test_scope_isolation_short_and_reversal():
    rows = [fill("1", 1, "SELL", 2, 110, "A", 1), fill("2", 2, "BUY", 3, 100, "B", 3)]
    snap = PerformanceLedger(rows).snapshot()
    assert Decimal(snap["metrics"]["netRealizedPnl"]) == 16
    assert snap["metrics"]["tradeCount"] == 1
    assert (
        Decimal(PerformanceLedger(rows).snapshot(owners={"B"})["metrics"]["netRealizedPnl"]) == -1
    )
    rows[1]["account"] = "other"
    assert PerformanceLedger(rows).snapshot()["metrics"]["grossRealizedPnl"] == "0"


def test_day_and_dst_boundaries():
    from datetime import date

    start, end = period_bounds("day", date(2026, 11, 1))
    assert (end - start).total_seconds() == 25 * 3600
    rows = [fill("1", 1, "BUY", 1, 100, "A", 1)]
    rows[0]["fill_time"] = "2026-10-04T01:00:00Z"  # Saturday ET stays Saturday
    assert PerformanceLedger(rows).snapshot()["byDay"][0]["date"] == "2026-10-03"


def test_http_read_model_preserves_scoped_snapshots_and_incomplete_evidence():
    import json

    for rows in (sample(), [*sample(), {**sample()[-1], 'commission': 4}],
                 [{**sample()[0], 'commission': None}, *sample()[1:]]):
        ledger = PerformanceLedger(rows)
        restored = PerformanceLedger.from_read_model(json.loads(json.dumps(ledger.to_read_model())))
        for filters in ({}, {'owners': {'A'}}, {'owners': {'B'}},
                        {'start': datetime(2026, 10, 1, 15, tzinfo=timezone.utc)},
                        {'package_id': 999}, {'version_id': 999}, {'symbol': 'X'}):
            assert restored.snapshot(**filters) == ledger.snapshot(**filters)


def test_http_read_model_rejects_incompatible_calculation_version():
    import pytest

    payload = PerformanceLedger(sample()).to_read_model()
    payload['calculationVersion'] = 'unknown'
    with pytest.raises(ValueError, match='Unsupported'):
        PerformanceLedger.from_read_model(payload)
