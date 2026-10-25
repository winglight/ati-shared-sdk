"""Causal, fail-closed inputs for isolated Screener × strategy report replays.

This module neither schedules work nor runs a strategy. Producers must archive
whole immutable scan revisions, including empty scans, and their planned slots.
Consumers must not reconstruct these inputs from latest per-symbol projections.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

ARCHIVE_VERSION = "screener-report-archive.v1"
SELECTION_VERSION = "screener-combination.v1"
CONFIRMED_SELECTION_VERSION = "screener-observed-candidates.v2"
_COMPLETE = frozenset({"COMPLETE", "COMPLETE_EMPTY"})


class ScanEvidenceError(ValueError):
    """Evidence cannot support a complete report day; no zero PnL is implied."""

    def __init__(self, code: str, *, checkpoint: datetime | None = None):
        self.code = code
        self.checkpoint = checkpoint
        super().__init__(code)


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ScanEvidenceError("SCAN_TIMESTAMP_INVALID")
    return value.astimezone(timezone.utc)


def _json(value: Any) -> str:
    # Reject NaN/Infinity and non-JSON objects instead of hiding them with str().
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False)


@dataclass(frozen=True)
class ScanRow:
    instrument_id: str
    symbol: str
    rank: int
    eligible: bool | None
    fields_json: str = "{}"
    contract_json: str = "{}"

    def __post_init__(self):
        if not self.instrument_id.strip() or not self.symbol.strip():
            raise ScanEvidenceError("SCAN_INSTRUMENT_MISSING")
        if isinstance(self.rank, bool) or not isinstance(self.rank, int) or self.rank < 1:
            raise ScanEvidenceError("SCAN_RANK_INVALID")
        if self.eligible is not None and type(self.eligible) is not bool:
            raise ScanEvidenceError("SCAN_ELIGIBILITY_INVALID")
        for name in ("fields_json", "contract_json"):
            value = json.loads(getattr(self, name))
            if not isinstance(value, dict):
                raise ScanEvidenceError("SCAN_ROW_PAYLOAD_INVALID")
            object.__setattr__(self, name, _json(value))

    @classmethod
    def from_values(cls, *, instrument_id: str, symbol: str, rank: int,
                    eligible: bool | None, fields: Mapping[str, Any],
                    contract: Mapping[str, Any]) -> ScanRow:
        return cls(instrument_id, symbol, rank, eligible, _json(fields), _json(contract))


@dataclass(frozen=True)
class ScanRevision:
    screener_id: str
    definition_hash: str
    logical_scan_id: str
    revision: int
    scheduled_at: datetime
    observed_at: datetime
    available_at: datetime
    source_snapshot_id: str
    source_observed_at: datetime
    source_valid_until: datetime | None
    expected_row_count: int
    rows: tuple[ScanRow, ...]
    status: str
    reason: str | None = None
    archive_version: str = ARCHIVE_VERSION

    def __post_init__(self):
        if self.archive_version != ARCHIVE_VERSION:
            raise ScanEvidenceError("SCAN_ARCHIVE_VERSION_UNSUPPORTED")
        if not all(isinstance(value, str) and value.strip() for value in
                   (self.screener_id, self.definition_hash, self.logical_scan_id,
                    self.source_snapshot_id)):
            raise ScanEvidenceError("SCAN_IDENTITY_MISSING")
        if type(self.revision) is not int or self.revision < 1:
            raise ScanEvidenceError("SCAN_REVISION_INVALID")
        if type(self.expected_row_count) is not int or self.expected_row_count < 0:
            raise ScanEvidenceError("SCAN_ROW_COUNT_INVALID")
        for name in ("scheduled_at", "observed_at", "available_at", "source_observed_at"):
            object.__setattr__(self, name, _utc(getattr(self, name)))
        if self.source_valid_until is not None:
            object.__setattr__(self, "source_valid_until", _utc(self.source_valid_until))
            if self.source_valid_until < self.source_observed_at:
                raise ScanEvidenceError("SCAN_SOURCE_VALIDITY_INVALID")
        if not self.source_observed_at <= self.observed_at <= self.available_at:
            raise ScanEvidenceError("SCAN_CAUSAL_CLOCK_INVALID")
        if self.scheduled_at > self.observed_at:
            raise ScanEvidenceError("SCAN_CAUSAL_CLOCK_INVALID")
        object.__setattr__(self, "rows", tuple(sorted(self.rows, key=lambda row: row.rank)))
        identities = [row.instrument_id for row in self.rows]
        ranks = [row.rank for row in self.rows]
        if len(identities) != len(set(identities)) or len(ranks) != len(set(ranks)):
            raise ScanEvidenceError("SCAN_ROWS_DUPLICATED")
        if len(self.rows) > self.expected_row_count:
            raise ScanEvidenceError("SCAN_ROW_COUNT_INVALID")
        if self.status not in {*_COMPLETE, "PARTIAL", "FAILED"}:
            raise ScanEvidenceError("SCAN_STATUS_INVALID")
        if self.status in _COMPLETE:
            if len(self.rows) != self.expected_row_count or any(row.eligible is None for row in self.rows):
                raise ScanEvidenceError("SCAN_COMPLETION_UNPROVEN")
            expected = "COMPLETE" if any(row.eligible for row in self.rows) else "COMPLETE_EMPTY"
            if self.status != expected or self.reason is not None:
                raise ScanEvidenceError("SCAN_COMPLETION_UNPROVEN")
        elif not self.reason:
            raise ScanEvidenceError("SCAN_INCOMPLETE_REASON_MISSING")

    @property
    def content_hash(self) -> str:
        data = asdict(self)
        for name in ("scheduled_at", "observed_at", "available_at", "source_observed_at", "source_valid_until"):
            data[name] = getattr(self, name).isoformat() if getattr(self, name) is not None else None
        return hashlib.sha256(_json(data).encode()).hexdigest()


def archive_scan_revision(*, complete_replace: bool, failure_code: str | None = None,
                          **values: Any) -> ScanRevision:
    """Seal one full revision; explicit missing rows/eligibility stay incomplete.

    source_observed_at/source_snapshot_id must come from the original provider
    snapshot, never the scheduled re-evaluation's refreshed received_at. An
    unknown source validity remains unknown and is rejected by the selector.
    """
    rows = tuple(values["rows"])
    if failure_code:
        status, reason = "FAILED", failure_code
    elif not complete_replace:
        status, reason = "PARTIAL", "SCAN_REPLACE_UNPROVEN"
    elif len(rows) != values["expected_row_count"]:
        status, reason = "PARTIAL", "SCAN_ROWS_INCOMPLETE"
    elif any(row.eligible is None for row in rows):
        status, reason = "PARTIAL", "SCAN_ELIGIBILITY_PENDING"
    else:
        status = "COMPLETE" if any(row.eligible for row in rows) else "COMPLETE_EMPTY"
        reason = None
    return ScanRevision(**{**values, "rows": rows}, status=status, reason=reason)


@dataclass(frozen=True)
class ScanPlan:
    """An archived schedule, not a schedule inferred from rows that happened to exist."""
    scan_start: datetime
    covered_until: datetime
    cadence_seconds: int

    def __post_init__(self):
        object.__setattr__(self, "scan_start", _utc(self.scan_start))
        object.__setattr__(self, "covered_until", _utc(self.covered_until))
        if self.covered_until <= self.scan_start or type(self.cadence_seconds) is not int or self.cadence_seconds < 1:
            raise ScanEvidenceError("SCAN_PLAN_INVALID")

    def required_slots(self, checkpoint: datetime) -> tuple[datetime, ...]:
        if self.covered_until < checkpoint:
            raise ScanEvidenceError("SCAN_COVERAGE_UNPROVEN", checkpoint=checkpoint)
        # A scan scheduled exactly at the checkpoint may still be completing.
        # It can participate if available, but its absence is not a missing past scan.
        result = []
        slot = self.scan_start
        while slot < checkpoint:
            result.append(slot)
            slot += timedelta(seconds=self.cadence_seconds)
        return tuple(result)


@dataclass(frozen=True)
class SelectedInstance:
    slot: int
    instrument_id: str
    symbol: str
    selected_at: datetime
    rank: int
    appearances: int
    logical_scan_id: str
    scan_revision: int
    scan_hash: str
    appearance_scan_hashes: tuple[str, ...]
    contract_json: str


@dataclass(frozen=True)
class DaySelection:
    selections: tuple[SelectedInstance, ...]
    state: str
    selection_version: str = SELECTION_VERSION


CANDIDATE_ARCHIVE_VERSION = "screener-candidate-history.v1"


def select_candidate_events(*, events: Sequence[Mapping[str, Any]],
                            session_open: datetime, session_close: datetime) -> DaySelection:
    """Replay the historical CANDIDATE projection displayed by Screeners.

    Each distinct cycle counts once. At every 20-minute checkpoint only records
    committed by that time can participate, including the later FILTERED record
    that removes a pending candidate. Supplemental readiness does not gate the
    primary candidate list. The three daily slots are never released/reused.
    """
    opened, closed = _utc(session_open), _utc(session_close)
    if not opened < closed:
        raise ScanEvidenceError("SCAN_SESSION_BOUNDS_INVALID")
    ordered = []
    for event in events:
        content = {k: v for k, v in event.items() if k != "contentHash"}
        if payload_hash(content) != event.get("contentHash"):
            raise ScanEvidenceError("SCAN_HASH_MISMATCH")
        available = parse_timestamp(event["availableAt"])
        cycle_at = parse_timestamp(event["cycleAt"])
        if cycle_at > available:
            raise ScanEvidenceError("SCAN_CAUSAL_CLOCK_INVALID")
        if type(event["rank"]) is not int or event["rank"] < 1:
            raise ScanEvidenceError("SCAN_RANK_INVALID")
        ordered.append((available, int(event["eventId"]), event))
    ordered.sort(key=lambda item: item[:2])
    selected, used, latest = [], set(), {}
    index, checkpoint = 0, opened
    visible_statuses = {"PENDING_FIELDS", "PENDING", "PARTIAL_DATA", "WATCHING", "ERROR"}
    while checkpoint < closed:
        while index < len(ordered) and ordered[index][0] <= checkpoint:
            event = ordered[index][2]
            latest[(event["cycleId"], event["instrumentId"])] = event
            index += 1
        if latest:
            # The latest cycle replaces the displayed list, including an empty
            # visible list after FILTERED updates. Do not resurrect an older one.
            current_cycle = max(latest.values(), key=lambda e: (parse_timestamp(e["cycleAt"]), e["cycleId"]))["cycleId"]
            visible = [e for e in latest.values() if e["summaryVisible"] is True and e["status"] in visible_statuses]
            appearances = {}
            for event in visible:
                appearances.setdefault(event["instrumentId"], []).append(event["contentHash"])
            for event in sorted((e for e in visible if e["cycleId"] == current_cycle), key=lambda e: (e["rank"], e["instrumentId"])):
                evidence = appearances[event["instrumentId"]]
                if event["instrumentId"] in used or len(evidence) < 3:
                    continue
                selected.append(SelectedInstance(
                    len(selected) + 1, event["instrumentId"], event["symbol"], checkpoint,
                    event["rank"], len(evidence), event["cycleId"], int(event["eventId"]), event["contentHash"],
                    tuple(sorted(evidence)), canonical_json(event["contract"])))
                used.add(event["instrumentId"])
                if len(selected) == 3:
                    return DaySelection(tuple(selected), "SELECTED", CONFIRMED_SELECTION_VERSION)
        checkpoint += timedelta(minutes=20)
    return DaySelection(tuple(selected), "SELECTED" if selected else "COMPLETE_NO_SELECTION", CONFIRMED_SELECTION_VERSION)


def select_report_instances(*, scans: Sequence[ScanRevision], plan: ScanPlan,
                            screener_id: str, definition_hash: str,
                            session_open: datetime, session_close: datetime) -> DaySelection:
    """Replay frozen v1 rules: 20-minute checks, three scans, three daily slots.

    A gap raises an evidence error before publishing anything. Callers must
    preserve the previous active revision and never persist partial selections
    as a complete or zero-PnL day. This function does not execute strategies.
    """
    opened, closed = _utc(session_open), _utc(session_close)
    if not opened < closed or plan.scan_start > opened:
        raise ScanEvidenceError("SCAN_SESSION_BOUNDS_INVALID")
    revisions: dict[tuple[str, int], ScanRevision] = {}
    logical_slots: dict[str, datetime] = {}
    slot_ids: dict[datetime, str] = {}
    for scan in scans:
        if scan.screener_id != screener_id or scan.definition_hash != definition_hash:
            raise ScanEvidenceError("SCAN_DEFINITION_MISMATCH")
        if scan.scheduled_at < plan.scan_start or scan.scheduled_at >= closed:
            raise ScanEvidenceError("SCAN_OUTSIDE_PLAN")
        offset = (scan.scheduled_at - plan.scan_start).total_seconds()
        if offset % plan.cadence_seconds:
            raise ScanEvidenceError("SCAN_OUTSIDE_PLAN")
        key = (scan.logical_scan_id, scan.revision)
        prior = revisions.get(key)
        if prior is not None and prior.content_hash != scan.content_hash:
            raise ScanEvidenceError("SCAN_IMMUTABILITY_CONFLICT")
        revisions[key] = scan  # Exact retry duplicates never count twice.
        if scan.logical_scan_id in logical_slots and logical_slots[scan.logical_scan_id] != scan.scheduled_at:
            raise ScanEvidenceError("SCAN_LOGICAL_ID_CONFLICT")
        logical_slots[scan.logical_scan_id] = scan.scheduled_at
        if scan.scheduled_at in slot_ids and slot_ids[scan.scheduled_at] != scan.logical_scan_id:
            raise ScanEvidenceError("SCAN_SLOT_CONFLICT")
        slot_ids[scan.scheduled_at] = scan.logical_scan_id
    by_logical: dict[str, list[ScanRevision]] = {}
    for scan in revisions.values():
        by_logical.setdefault(scan.logical_scan_id, []).append(scan)
    for values in by_logical.values():
        ordered = sorted(values, key=lambda value: value.revision)
        if any(right.available_at <= left.available_at for left, right in zip(ordered, ordered[1:])):
            raise ScanEvidenceError("SCAN_REVISION_CLOCK_INVALID")
    selected: list[SelectedInstance] = []
    used: set[str] = set()
    checkpoint = opened
    while checkpoint < closed:
        required = plan.required_slots(checkpoint)
        visible = []
        for values in by_logical.values():
            available = [scan for scan in values if scan.available_at <= checkpoint]
            if available:
                visible.append(max(available, key=lambda scan: scan.revision))
        slots = {scan.scheduled_at: scan for scan in visible}
        if not required and not visible:
            # When the frozen scan window opens exactly at this checkpoint,
            # there is no past planned scan to wait for. A first scan finishing
            # seconds later cannot be backdated into the opening selection.
            checkpoint += timedelta(minutes=20)
            continue
        if any(slot not in slots for slot in required) or not visible:
            raise ScanEvidenceError("SCAN_COVERAGE_GAP", checkpoint=checkpoint)
        for scan in visible:
            if scan.status not in _COMPLETE:
                raise ScanEvidenceError(f"SCAN_{scan.status}", checkpoint=checkpoint)
            if scan.source_valid_until is None:
                raise ScanEvidenceError("SCAN_SOURCE_VALIDITY_UNPROVEN", checkpoint=checkpoint)
            if scan.source_valid_until < scan.observed_at:
                raise ScanEvidenceError("SCAN_SOURCE_STALE", checkpoint=checkpoint)
        current = max(visible, key=lambda scan: (scan.scheduled_at, scan.available_at))
        if current.source_valid_until < checkpoint:
            raise ScanEvidenceError("SCAN_CURRENT_STALE", checkpoint=checkpoint)
        appearances: dict[str, list[str]] = {}
        for scan in visible:
            for row in scan.rows:
                if row.eligible:
                    appearances.setdefault(row.instrument_id, []).append(scan.content_hash)
        for row in current.rows:
            evidence = appearances.get(row.instrument_id, [])
            if not row.eligible or row.instrument_id in used or len(evidence) < 3:
                continue
            selected.append(SelectedInstance(
                len(selected) + 1, row.instrument_id, row.symbol, checkpoint, row.rank,
                len(evidence), current.logical_scan_id, current.revision, current.content_hash,
                tuple(sorted(evidence)), row.contract_json,
            ))
            used.add(row.instrument_id)
            if len(selected) == 3:
                return DaySelection(tuple(selected), "SELECTED")
        checkpoint += timedelta(minutes=20)
    return DaySelection(tuple(selected), "SELECTED" if selected else "COMPLETE_NO_SELECTION")


def scan_revision_to_payload(scan: ScanRevision) -> dict[str, Any]:
    """The HTTP/storage contract shared by Screeners and SPEC."""
    result = {
        "archiveVersion": scan.archive_version, "screenerId": scan.screener_id,
        "definitionHash": scan.definition_hash, "logicalScanId": scan.logical_scan_id,
        "revision": scan.revision, "scheduledAt": scan.scheduled_at.isoformat(),
        "observedAt": scan.observed_at.isoformat(), "availableAt": scan.available_at.isoformat(),
        "sourceSnapshotId": scan.source_snapshot_id,
        "sourceObservedAt": scan.source_observed_at.isoformat(),
        "sourceValidUntil": scan.source_valid_until.isoformat() if scan.source_valid_until else None,
        "expectedRowCount": scan.expected_row_count, "status": scan.status, "reason": scan.reason,
        "rows": [{"instrumentId": row.instrument_id, "symbol": row.symbol,
                  "rank": row.rank, "eligible": row.eligible,
                  "fields": json.loads(row.fields_json), "contract": json.loads(row.contract_json)}
                 for row in scan.rows],
    }
    result["contentHash"] = scan.content_hash
    return result


def scan_revision_from_payload(payload: Mapping[str, Any]) -> ScanRevision:
    def stamp(name: str) -> datetime:
        value = payload[name]
        if not isinstance(value, str):
            raise ScanEvidenceError("SCAN_TIMESTAMP_INVALID")
        return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    scan = ScanRevision(
        screener_id=payload["screenerId"], definition_hash=payload["definitionHash"],
        logical_scan_id=payload["logicalScanId"], revision=payload["revision"],
        scheduled_at=stamp("scheduledAt"), observed_at=stamp("observedAt"),
        available_at=stamp("availableAt"), source_snapshot_id=payload["sourceSnapshotId"],
        source_observed_at=stamp("sourceObservedAt"),
        source_valid_until=stamp("sourceValidUntil") if payload.get("sourceValidUntil") is not None else None,
        expected_row_count=payload["expectedRowCount"],
        rows=tuple(ScanRow.from_values(instrument_id=row["instrumentId"], symbol=row["symbol"],
                                      rank=row["rank"], eligible=row["eligible"],
                                      fields=row["fields"], contract=row["contract"])
                   for row in payload["rows"]),
        status=payload["status"], reason=payload.get("reason"),
        archive_version=payload["archiveVersion"],
    )
    if payload.get("contentHash") != scan.content_hash:
        raise ScanEvidenceError("SCAN_HASH_MISMATCH")
    return scan


SOURCE_VALIDITY_POLICY = "scan-cadence.v1"


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def payload_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def parse_timestamp(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None or result.utcoffset() is None:
        raise ScanEvidenceError("SCAN_TIMESTAMP_INVALID")
    return result.astimezone(timezone.utc)


@dataclass(frozen=True)
class ReportScanPlan:
    screener_id: str
    definition_hash: str
    session_date: date
    timezone_name: str
    schedule: ScanPlan
    definition_json: str
    source_validity_policy: str = SOURCE_VALIDITY_POLICY

    def __post_init__(self) -> None:
        if not self.screener_id or not self.definition_hash:
            raise ScanEvidenceError("SCAN_IDENTITY_MISSING")
        ZoneInfo(self.timezone_name)
        definition = json.loads(self.definition_json)
        if payload_hash(definition) != self.definition_hash:
            raise ScanEvidenceError("SCAN_DEFINITION_MISMATCH")
        if self.source_validity_policy != SOURCE_VALIDITY_POLICY:
            raise ScanEvidenceError("SCAN_SOURCE_POLICY_UNSUPPORTED")
        runtime = definition["runtime"]
        zone = ZoneInfo(self.timezone_name)
        start = datetime.combine(self.session_date, time.fromisoformat(runtime["sessionStart"]), zone)
        end = datetime.combine(self.session_date, time.fromisoformat(runtime["sessionEnd"]), zone)
        if (definition.get("id") != self.screener_id or runtime["timezone"] != self.timezone_name
                or start != self.schedule.scan_start or end != self.schedule.covered_until
                or runtime["scanIntervalSeconds"] != self.schedule.cadence_seconds):
            raise ScanEvidenceError("SCAN_PLAN_DEFINITION_MISMATCH")
        object.__setattr__(self, "definition_json", canonical_json(definition))

    @classmethod
    def freeze(cls, definition: Mapping[str, Any], *, definition_hash: str,
               session_date: date) -> ReportScanPlan:
        runtime = definition["runtime"]
        zone = ZoneInfo(runtime["timezone"])
        start = datetime.combine(session_date, time.fromisoformat(runtime["sessionStart"]), zone)
        end = datetime.combine(session_date, time.fromisoformat(runtime["sessionEnd"]), zone)
        return cls(str(definition["id"]), definition_hash, session_date, runtime["timezone"],
                   ScanPlan(start, end, runtime["scanIntervalSeconds"]), canonical_json(definition))

    @property
    def day_key(self) -> str:
        return payload_hash([self.screener_id, self.definition_hash, self.session_date.isoformat()])

    @property
    def content_hash(self) -> str:
        return payload_hash(self.to_payload())

    def slot_at(self, observed_at: datetime) -> datetime:
        if observed_at.tzinfo is None or observed_at.utcoffset() is None:
            raise ScanEvidenceError("SCAN_TIMESTAMP_INVALID")
        if not self.schedule.scan_start <= observed_at < self.schedule.covered_until:
            raise ScanEvidenceError("SCAN_OUTSIDE_PLAN")
        offset = (observed_at - self.schedule.scan_start).total_seconds()
        return self.schedule.scan_start + timedelta(
            seconds=int(offset // self.schedule.cadence_seconds) * self.schedule.cadence_seconds)

    def logical_scan_id(self, slot: datetime) -> str:
        return payload_hash([self.day_key, slot.astimezone(timezone.utc).isoformat()])

    def to_payload(self) -> dict[str, Any]:
        return {"archiveVersion": ARCHIVE_VERSION, "screenerId": self.screener_id,
                "definitionHash": self.definition_hash, "sessionDate": self.session_date.isoformat(),
                "timeZone": self.timezone_name, "scanStart": self.schedule.scan_start.isoformat(),
                "coveredUntil": self.schedule.covered_until.isoformat(),
                "cadenceSeconds": self.schedule.cadence_seconds,
                "sourceValidityPolicy": self.source_validity_policy,
                "definition": json.loads(self.definition_json)}

    @classmethod
    def from_payload(cls, value: Mapping[str, Any]) -> ReportScanPlan:
        if value["archiveVersion"] != ARCHIVE_VERSION:
            raise ScanEvidenceError("SCAN_ARCHIVE_VERSION_UNSUPPORTED")
        return cls(value["screenerId"], value["definitionHash"], date.fromisoformat(value["sessionDate"]),
                   value["timeZone"], ScanPlan(parse_timestamp(value["scanStart"]),
                   parse_timestamp(value["coveredUntil"]), value["cadenceSeconds"]),
                   canonical_json(value["definition"]), value["sourceValidityPolicy"])


def validate_scan_plan(plan: ReportScanPlan, scan: ScanRevision) -> None:
    if (scan.screener_id != plan.screener_id or scan.definition_hash != plan.definition_hash
            or plan.slot_at(scan.scheduled_at) != scan.scheduled_at):
        raise ScanEvidenceError("SCAN_OUTSIDE_PLAN")
    if scan.logical_scan_id != plan.logical_scan_id(scan.scheduled_at):
        raise ScanEvidenceError("SCAN_LOGICAL_ID_CONFLICT")
    if scan.source_valid_until is not None and scan.source_valid_until > (
            scan.source_observed_at + timedelta(seconds=plan.schedule.cadence_seconds)):
        raise ScanEvidenceError("SCAN_SOURCE_POLICY_VIOLATION")

