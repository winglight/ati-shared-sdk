from copy import deepcopy
from decimal import Decimal

from ati_shared_sdk.common.accounting.performance import PerformanceLedger
from test_performance_matched_reporting import fill, link


def snapshot(rows, **filters):
    return PerformanceLedger(rows).snapshot(reporting_policy="paper_matched_only", **filters)


def test_open_remainder_exposes_readable_execution_facts_without_account():
    row = fill(1, "BOT", "OPEN", qty=3, strategy_name="Momentum", package_version_id=7)
    row["price"] = "101.125"
    before = deepcopy(row)
    result = snapshot([row, fill(2, "SELL", "CLOSE", links=[link(1)])])
    item = result["reportingScope"]["exclusions"][0]
    assert item["fillId"] == "fill-1"
    assert item["orderId"] == "1"
    assert item["symbol"] == "MNQ"
    assert item["side"] == "BUY"
    assert item["at"] == "2026-10-16T10:01:00+00:00"
    assert item["price"] == "101.125"
    assert Decimal(item["fillQuantity"]) == 3
    assert Decimal(item["quantity"]) == 2
    assert item["strategyName"] == "Momentum"
    assert item["versionId"] == 7
    assert item["currency"] == "USD"
    assert "account" not in item
    assert "balance" not in item
    assert row == before


def test_closing_remainder_total_includes_all_matched_lot_slices():
    rows = [fill(1, "BUY", "OPEN", qty=2), fill(2, "BUY", "OPEN", qty=3),
            fill(3, "SLD", "CLOSE", qty=7, links=[link(1, 2), link(2, 3)])]
    result = snapshot(rows)
    item = result["reportingScope"]["exclusions"][0]
    assert item["fillId"] == "fill-3"
    assert item["reason"] == "UNMATCHED_CLOSING_REMAINDER"
    assert item["side"] == "SELL"
    assert item["price"] == "103"
    assert Decimal(item["fillQuantity"]) == 7
    assert Decimal(item["quantity"]) == 2
    assert item["strategyName"] is None
    assert item["versionId"] is None
    assert result["metrics"]["grossRealizedPnl"] == "14"


def test_metadata_and_quantities_survive_cached_read_model_and_filters():
    rows = [fill(1, "BUY", "OPEN", qty=3, strategy_name="A"),
            fill(2, "SELL", "CLOSE", qty=4, links=[link(1, 3)]),
            fill(3, "BUY", "OPEN", qty=8, owner="owner-B")]
    ledger = PerformanceLedger(rows)
    cached = PerformanceLedger.from_read_model(ledger.to_read_model())
    before = deepcopy(cached.to_read_model())
    original = ledger.snapshot(reporting_policy="paper_matched_only", owners={"owner-A"})
    actual = cached.snapshot(reporting_policy="paper_matched_only", owners={"owner-A"})
    assert actual == original
    assert len(actual["reportingScope"]["exclusions"]) == 1
    assert Decimal(actual["reportingScope"]["exclusions"][0]["fillQuantity"]) == 4
    assert cached.to_read_model() == before
