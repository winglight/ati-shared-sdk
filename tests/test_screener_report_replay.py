from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from ati_shared_sdk.common.screener_report_replay import (
    ScanEvidenceError, ScanPlan, ScanRow, archive_scan_revision,
    select_report_instances,
)

OPEN = datetime(2026, 10, 16, 13, 30, tzinfo=timezone.utc)
START = OPEN - timedelta(minutes=15)
CLOSE = OPEN + timedelta(minutes=40)
PLAN = ScanPlan(START, CLOSE, 300)


def row(symbol="AAA", rank=1, eligible=True):
    return ScanRow.from_values(instrument_id=f"conid:{symbol}", symbol=symbol,
                              rank=rank, eligible=eligible, fields={"price": 10},
                              contract={"conId": symbol})


def scan(index, rows=None, **overrides):
    stamp = START + timedelta(minutes=5 * index)
    values = dict(screener_id="s", definition_hash="frozen", logical_scan_id=f"scan:{index}",
                  revision=1, scheduled_at=stamp, observed_at=stamp,
                  available_at=stamp + timedelta(seconds=1), source_snapshot_id=f"source:{index}",
                  source_observed_at=stamp, source_valid_until=stamp + timedelta(minutes=5),
                  expected_row_count=1, rows=(row(),))
    if rows is not None:
        values.update(rows=tuple(rows), expected_row_count=len(rows))
    values.update(overrides)
    return archive_scan_revision(complete_replace=True, **values)


def select(scans, **kwargs):
    return select_report_instances(scans=scans, plan=PLAN, screener_id="s",
                                   definition_hash="frozen", session_open=OPEN,
                                   session_close=CLOSE, **kwargs)


def day(rows=None):
    return [scan(i, rows) for i in range(11)]


def test_full_empty_is_evidence_but_missing_rows_are_not_empty():
    empty = scan(0, [])
    assert empty.status == "COMPLETE_EMPTY"
    partial = scan(0, [], expected_row_count=1)
    assert partial.status == "PARTIAL"
    assert partial.reason == "SCAN_ROWS_INCOMPLETE"
    filtered = scan(0, [row(eligible=False)])
    assert filtered.status == "COMPLETE_EMPTY"


def test_pending_eligibility_cannot_be_sealed_complete():
    pending = scan(0, [row(eligible=None)])
    assert pending.status == "PARTIAL"
    with pytest.raises(ScanEvidenceError, match="SCAN_COMPLETION_UNPROVEN"):
        replace(pending, status="COMPLETE", reason=None)


def test_unknown_validity_is_not_invented():
    unknown = scan(0, source_valid_until=None)
    with pytest.raises(ScanEvidenceError, match="SCAN_SOURCE_VALIDITY_UNPROVEN"):
        select([unknown, *day()[1:]])


def test_three_appearances_select_once_at_first_checkpoint():
    result = select(day())
    assert len(result.selections) == 1
    item = result.selections[0]
    assert item.selected_at == OPEN
    assert item.appearances == 3
    assert item.slot == 1
    assert len(item.appearance_scan_hashes) == 3


def test_retry_duplicates_and_revisions_do_not_add_appearances():
    scans = day()
    scans[0] = scan(0, [])
    revised = replace(scans[1], revision=2, available_at=OPEN - timedelta(minutes=1))
    result = select([*scans, scans[1], scans[1], revised])
    assert result.selections[0].selected_at == OPEN + timedelta(minutes=20)
    assert result.selections[0].appearances == 6


def test_future_enrichment_is_not_backdated_into_first_checkpoint():
    scans = day()
    scans[0] = scan(0, [])
    future = replace(scans[0], revision=2, rows=(row(),), expected_row_count=1,
                     status="COMPLETE", available_at=OPEN + timedelta(minutes=1))
    result = select([*scans, future])
    assert result.selections[0].selected_at == OPEN + timedelta(minutes=20)


def test_daily_quota_is_three_ranked_instruments_and_stops_consuming_later_gaps():
    rows = [row("D", 4), row("B", 2), row("A", 1), row("C", 3)]
    result = select([scan(i, rows) for i in range(3)])
    assert [item.symbol for item in result.selections] == ["A", "B", "C"]
    assert [item.slot for item in result.selections] == [1, 2, 3]


def test_current_complete_empty_clears_prior_candidates():
    scans = day()
    scans[2] = scan(2, [])
    result = select(scans)
    assert result.selections[0].selected_at == OPEN + timedelta(minutes=20)


def test_complete_zero_selection_needs_every_relevant_slot():
    assert select(day([])).state == "COMPLETE_NO_SELECTION"
    with pytest.raises(ScanEvidenceError, match="SCAN_COVERAGE_GAP"):
        select([value for value in day([]) if value.logical_scan_id != "scan:4"])
    with pytest.raises(ScanEvidenceError, match="SCAN_COVERAGE_GAP"):
        select([])


def test_partial_and_failed_are_gaps_not_zero():
    for status, reason in [("PARTIAL", "FIELDS_PENDING"), ("FAILED", "SOURCE_ERROR")]:
        scans = day([])
        scans[1] = replace(scans[1], status=status, reason=reason)
        with pytest.raises(ScanEvidenceError, match=f"SCAN_{status}"):
            select(scans)


def test_refreshed_evaluation_does_not_refresh_source_freshness():
    scans = day()
    scans[2] = replace(scans[2], source_snapshot_id=scans[0].source_snapshot_id,
                       source_observed_at=scans[0].source_observed_at,
                       source_valid_until=scans[0].source_valid_until)
    with pytest.raises(ScanEvidenceError, match="SCAN_SOURCE_STALE"):
        select(scans)


def test_source_current_staleness_is_not_silently_extended_to_checkpoint():
    scans = day()
    scans[2] = replace(scans[2], source_valid_until=OPEN - timedelta(seconds=1))
    with pytest.raises(ScanEvidenceError, match="SCAN_CURRENT_STALE"):
        select(scans)


def test_frozen_definition_cannot_change_midday():
    scans = day()
    scans[0] = replace(scans[0], definition_hash="new")
    with pytest.raises(ScanEvidenceError, match="SCAN_DEFINITION_MISMATCH"):
        select(scans)


def test_immutable_revision_cannot_change_fields_on_retry():
    scans = day()
    changed = replace(scans[0], rows=(row("OTHER"),))
    with pytest.raises(ScanEvidenceError, match="SCAN_IMMUTABILITY_CONFLICT"):
        select([*scans, changed])


def test_future_plan_coverage_cannot_be_assumed():
    with pytest.raises(ScanEvidenceError, match="SCAN_COVERAGE_UNPROVEN"):
        select_report_instances(scans=day(), plan=ScanPlan(START, OPEN, 300),
                                screener_id="s", definition_hash="frozen",
                                session_open=OPEN, session_close=CLOSE)


def test_session_close_is_exclusive_and_supplied_calendar_can_be_half_day():
    result = select_report_instances(scans=[scan(i, []) for i in range(3)],
                                    plan=ScanPlan(START, OPEN + timedelta(minutes=20), 300),
                                    screener_id="s", definition_hash="frozen",
                                    session_open=OPEN, session_close=OPEN + timedelta(minutes=20))
    assert result.state == "COMPLETE_NO_SELECTION"


def test_json_rows_are_frozen_against_caller_mutation():
    fields = {"price": 10}
    item = ScanRow.from_values(instrument_id="conid:1", symbol="A", rank=1,
                               eligible=True, fields=fields, contract={"conId": 1})
    fields["price"] = 20
    assert item.fields_json == '{"price":10}'
    with pytest.raises(ValueError):
        ScanRow.from_values(instrument_id="conid:1", symbol="A", rank=1,
                             eligible=True, fields={"price": float("nan")}, contract={})


def test_bad_clocks_ambiguous_rows_and_unversioned_archives_are_rejected():
    with pytest.raises(ScanEvidenceError, match="SCAN_TIMESTAMP_INVALID"):
        scan(0, observed_at=START.replace(tzinfo=None))
    with pytest.raises(ScanEvidenceError, match="SCAN_CAUSAL_CLOCK_INVALID"):
        scan(0, source_observed_at=OPEN, source_valid_until=OPEN + timedelta(minutes=5))
    with pytest.raises(ScanEvidenceError, match="SCAN_ROWS_DUPLICATED"):
        scan(0, [row(), row()])
    with pytest.raises(ScanEvidenceError, match="SCAN_ARCHIVE_VERSION_UNSUPPORTED"):
        scan(0, archive_version="legacy")


def test_opening_checkpoint_does_not_wait_for_scan_scheduled_at_that_instant():
    shifted = [replace(scan(i), scheduled_at=OPEN + timedelta(minutes=5 * i),
                       observed_at=OPEN + timedelta(minutes=5 * i),
                       available_at=OPEN + timedelta(minutes=5 * i, seconds=1),
                       source_observed_at=OPEN + timedelta(minutes=5 * i),
                       source_valid_until=OPEN + timedelta(minutes=5 * (i + 1))) for i in range(8)]
    result = select_report_instances(scans=shifted, plan=ScanPlan(OPEN, CLOSE, 300),
                                    screener_id="s", definition_hash="frozen",
                                    session_open=OPEN, session_close=CLOSE)
    assert result.selections[0].selected_at == OPEN + timedelta(minutes=20)


def test_cached_source_can_repeat_only_with_explicit_original_validity():
    original = scan(0)
    scans = [replace(value, source_snapshot_id=original.source_snapshot_id,
                     source_observed_at=original.source_observed_at,
                     source_valid_until=CLOSE) for value in day()]
    assert select(scans).selections[0].appearances == 3


def test_http_revision_roundtrip_preserves_hash_and_rejects_modified_evidence():
    from ati_shared_sdk.common.screener_report_replay import scan_revision_to_payload, scan_revision_from_payload
    original = scan(0)
    payload = scan_revision_to_payload(original)
    assert scan_revision_from_payload(payload) == original
    payload['sourceSnapshotId'] = 'different-provider-snapshot'
    with pytest.raises(ScanEvidenceError, match='HASH_MISMATCH'):
        scan_revision_from_payload(payload)


def test_shared_frozen_plan_roundtrip_checks_definition_grid_and_source_policy():
    from ati_shared_sdk.common.screener_report_replay import ReportScanPlan, payload_hash, validate_scan_plan
    definition = {'id': 's', 'runtime': {'timezone': 'America/New_York', 'sessionStart': '09:00',
                                        'sessionEnd': '16:00', 'scanIntervalSeconds': 300}}
    plan = ReportScanPlan.freeze(definition, definition_hash=payload_hash(definition), session_date=OPEN.date())
    assert ReportScanPlan.from_payload(plan.to_payload()).content_hash == plan.content_hash
    stamp = plan.schedule.scan_start
    item = replace(scan(0), definition_hash=plan.definition_hash,
                   scheduled_at=stamp, observed_at=stamp, available_at=stamp,
                   source_observed_at=stamp, source_valid_until=stamp+timedelta(minutes=5),
                   logical_scan_id=plan.logical_scan_id(stamp))
    validate_scan_plan(plan, item)
    with pytest.raises(ScanEvidenceError, match='POLICY_VIOLATION'):
        validate_scan_plan(plan, replace(item, source_valid_until=stamp+timedelta(minutes=6)))
    payload = plan.to_payload()
    payload['definition']['runtime']['scanIntervalSeconds'] = 600
    with pytest.raises(ScanEvidenceError, match='DEFINITION_MISMATCH'):
        ReportScanPlan.from_payload(payload)
