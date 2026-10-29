"""Bounded observations of already executed feature outputs; never evaluates DSL.

Counts describe output values, not attempted orders or conjunction subexpressions.
Missing/non-boolean values remain distinct from false. No prices, raw rows,
machine variables, expression text, or execution context are retained.
"""
from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from datetime import datetime
from dataclasses import dataclass, field

FEATURE_OBSERVATION_MESSAGE = "Stateful feature observation summary."
FEATURE_OBSERVATION_VERSION = "stateful_feature_observation.v1"
MAX_NODES = 64
MAX_FIELDS = 64
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,191}\Z")


def observation_timestamp(row):
    value = row.get("timestamp") or row.get("time") or row.get("start") or row.get("end")
    if isinstance(value, datetime):
        value = value.isoformat()
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.isoformat() if parsed.tzinfo is not None else None
    except ValueError:
        return None


def observe_prefix(existing, node_id, output):
    """Accumulate actual emitted closed prefix rows, including paged continuations."""
    if not isinstance(node_id, str) or not _IDENTIFIER.fullmatch(node_id):
        return
    if node_id not in existing and len(existing) >= MAX_NODES:
        return
    data = output.get("data", output)
    rows = data.get("featureRows", data.get("bars", [])) if isinstance(data, Mapping) else []
    entry = existing.setdefault(node_id, {"nodeId": node_id, "rowCount": 0,
                                         "firstTimestamp": None, "lastTimestamp": None})
    previous_last = entry["lastTimestamp"]
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        stamp = observation_timestamp(row)
        # Incremental output includes its prior carry row; it was already counted.
        if previous_last is not None and stamp is not None and datetime.fromisoformat(stamp) <= datetime.fromisoformat(previous_last):
            continue
        if entry["rowCount"] == 0:
            entry["firstTimestamp"] = stamp
        elif stamp is not None and entry["firstTimestamp"] is not None and datetime.fromisoformat(stamp) < datetime.fromisoformat(entry["firstTimestamp"]):
            entry["firstTimestamp"] = stamp
        if entry["lastTimestamp"] is None or stamp is None or datetime.fromisoformat(stamp) > datetime.fromisoformat(entry["lastTimestamp"]):
            entry["lastTimestamp"] = stamp
        entry["rowCount"] += 1


@dataclass
class FeatureObservation:
    """One run's scoring-only, cumulative output-field counts, carried across chunks."""

    nodes: dict = field(default_factory=dict)
    truncated: bool = False

    def observe(self, node_id, row, field_names, *, scoring_bar=None):
        if not isinstance(row, Mapping) or not isinstance(node_id, str) or not _IDENTIFIER.fullmatch(node_id):
            return
        if node_id not in self.nodes:
            if len(self.nodes) >= MAX_NODES:
                self.truncated = True
                return
            names = sorted({name for name in field_names if isinstance(name, str) and _IDENTIFIER.fullmatch(name)})
            self.truncated |= len(names) > MAX_FIELDS
            first = {}
            days = row.get("observedRthDays")
            # The canonical DSL represents numeric variables as float too.
            first["observedRthDays"] = (int(days) if type(days) in (int, float)
                and 0 <= days < 2**53 and int(days) == days else None)
            ready = row.get("regimeReady")
            first["regimeReady"] = ready if type(ready) is bool else None
            self.nodes[node_id] = {"nodeId": node_id, "scoredRowCount": 0,
                "firstScoredTimestamp": observation_timestamp(scoring_bar) if isinstance(scoring_bar, Mapping) else None,
                "firstFeatureTimestamp": observation_timestamp(row), "firstScoredState": first,
                "gates": [{"name": name, "trueCount": 0, "falseCount": 0,
                           "nullCount": 0, "otherCount": 0} for name in names[:MAX_FIELDS]]}
        entry = self.nodes[node_id]
        entry["scoredRowCount"] += 1
        for counts in entry["gates"]:
            value = row.get(counts["name"])
            key = ("trueCount" if value is True else "falseCount" if value is False
                   else "nullCount" if value is None else "otherCount")
            counts[key] += 1

    def diagnostics(self):
        return {"schemaVersion": FEATURE_OBSERVATION_VERSION, "scope": "scoring",
                "truncated": self.truncated, "nodes": copy.deepcopy(list(self.nodes.values()))}


async def persist_feature_observation(owner, run_id, session, *, final_chunk):
    observer = getattr(getattr(session, "stateful_workflow", None), "feature_observation", None)
    if observer is not None:
        if final_chunk:
            emit_feature_observation_trace(session)
        await owner._append_log(run_id, "info", FEATURE_OBSERVATION_MESSAGE,
            {"featureObservation": {**observer.diagnostics(), "finalChunk": bool(final_chunk)}})


def emit_feature_observation_trace(session):
    """Only the final real replay emits aggregate facts, not synthetic kernel calls."""
    from .event_trace import emit_trace
    context = getattr(session, "stateful_workflow", None)
    observer = getattr(context, "feature_observation", None)
    if observer is None:
        return
    for entry in getattr(context, "state_machine_warmup", {}).get("prefixNodes", []):
        emit_trace("FEATURE_OBSERVATION", observation="prefix", **entry)
    for entry in observer.diagnostics()["nodes"]:
        common = {"nodeId": entry["nodeId"], "scoredRowCount": entry["scoredRowCount"]}
        emit_trace("FEATURE_OBSERVATION", observation="first_scored", **common,
                   timestamp=entry["firstScoredTimestamp"], firstFeatureTimestamp=entry["firstFeatureTimestamp"], **entry["firstScoredState"])
        for gate in entry["gates"]:
            emit_trace("FEATURE_OBSERVATION", observation="field_counts", **common, **gate)
    emit_trace("FEATURE_OBSERVATION", observation="coverage", truncated=observer.truncated,
               observedNodeCount=len(observer.nodes))
