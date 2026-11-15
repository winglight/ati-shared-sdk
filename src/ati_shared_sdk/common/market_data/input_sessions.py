"""Versioned source-input sessions, independent of trade/score admission.

Old requests have no contract and retain their historical input semantics. A new
contract binds every source, including its warmup, before any feature is built.
"""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import UTC, datetime
from zoneinfo import ZoneInfo
from functools import lru_cache
import json
from typing import Any

from ati_shared_sdk.common.market_data.research_coverage import timeframe_step
from ati_shared_sdk.common.market_data.references import decode_reference_locator
from ati_shared_sdk.common.canonical_json import canonical_hash

INPUT_SESSION_VERSION = "research-source-input-session.v1"


def _instant(value: Any) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("input_session_invalid: timestamps must be timezone-aware")
    return parsed.astimezone(UTC)


def input_session_policy(session: str) -> dict[str, str]:
    if session not in {"RTH", "ETH"}:
        raise ValueError("input_session_invalid: an explicit data session is required")
    return {"schemaVersion": INPUT_SESSION_VERSION, "session": session,
            "scope": "SOURCE_AND_WARMUP", "higherContext": "EXPLICIT_NATIVE_SOURCE"}


def validate_input_session_policy(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping) or dict(value) != input_session_policy(value.get("session")):
        raise ValueError("input_session_invalid: unsupported frozen policy")
    return dict(value)


def bind_input_session_contract(snapshot: Mapping[str, Any]) -> dict[str, Any] | None:
    raw_policy = snapshot.get("inputSessionPolicy")
    if raw_policy is None:
        return None
    policy = validate_input_session_policy(raw_policy)
    from ati_shared_sdk.common.market_data.coverage_contract import validate_snapshot_bar_coverage
    # Bind the complete frozen DATA_CHECK source window, not the narrowed scoring
    # phase. Never infer warmup sessions from the list used to score PnL.
    rows = validate_snapshot_bar_coverage(snapshot)
    raw_rows=snapshot.get('sourceBarCoverage') or []
    legacy_rth=(policy['session']=='RTH' and 'inputSessionIntervals' not in snapshot
        and raw_rows and all(row.get('coverageBasis')!='OBSERVED_TIMESTAMPS' for row in raw_rows))
    if not legacy_rth:
        from .observed_input_scope import build
        return build(snapshot,policy,rows)
    # Existing exact RTH contracts retain their original interval semantics.
    # New UNKNOWN snapshots must provide an explicit strategy interval policy;
    # observed date summaries never substitute for that policy.
    from .research_coverage import validate_source_bar_coverage
    from .coverage_contract import coverage_policy
    rows=validate_source_bar_coverage(raw_rows,policy=coverage_policy(snapshot),
        start=snapshot.get('startTime'),end=snapshot.get('endTime'),
        source_windows=snapshot.get('contextSourceWindows'))
    sources = []
    for row in rows:
        native = row.get("coverageRole") == "HIGHER_CONTEXT"
        if (row.get("session") != ("NATIVE" if native else policy["session"])
                or (native and row.get("sessionProfile") != "CME_MNQ_NATIVE_CONTEXT")):
            raise ValueError("input_session_invalid: dataset selection differs from the frozen data session")
        sources.append({key: deepcopy(row[key]) for key in (
            "datasetKey", "symbol", "timeframe", "instrumentId", "calendar", "sessionProfile",
            "session", "timezone", "datasetVersion", "manifestHash", "window")})
        source = sources[-1]
        source["coverageHash"] = canonical_hash(row)
        source["coverageRole"] = row.get("coverageRole", "PRIMARY")
        source["mode"] = "NATIVE_CONTEXT" if native else "EXACT_SESSION"
        if native:
            source["sourceWindow"] = deepcopy(row["contextProof"]["readWindow"])
        else:
            source["sessions"] = [{key: deepcopy(value) for key, value in item.items()
                if key in {"date", "startTime", "endTime", "sessionOpen", "sessionClose", "matchingIntervals"}}
                for item in row["sessions"]]
            for field in ("calendarVersion", "calendarEvidenceHash", "calendarEvidenceBounds"):
                if field in row:
                    source[field] = deepcopy(row[field])
    body = {"schemaVersion": INPUT_SESSION_VERSION, "policy": policy, "datasets": sources}
    contract = {**body, "contentHash": canonical_hash(body)}
    _validated_contract(json.dumps(contract, sort_keys=True, separators=(",", ":")))
    return contract


@lru_cache(maxsize=32)
def _validated_contract(serialized: str) -> dict[str, Any]:
    contract = json.loads(serialized)
    if isinstance(contract,dict) and contract.get('schemaVersion')=='research-source-input-session.v2':
        from .observed_input_scope import validate
        return validate(contract)
    if (not isinstance(contract, dict) or set(contract) != {"schemaVersion", "policy", "datasets", "contentHash"}
            or contract["schemaVersion"] != INPUT_SESSION_VERSION
            or contract["contentHash"] != canonical_hash({key: value for key, value in contract.items() if key != "contentHash"})):
        raise ValueError("input_session_invalid: contract hash or version mismatch")
    policy = validate_input_session_policy(contract["policy"])
    datasets = contract["datasets"]
    if not isinstance(datasets, list) or not datasets:
        raise ValueError("input_session_invalid: source bindings are missing")
    result = {}
    for row in datasets:
        key = row.get("datasetKey")
        if (not key or key in result or key != f'{row.get("symbol")}|{row.get("timeframe")}'
                or not row.get("datasetVersion") or not row.get("manifestHash") or not row.get("coverageHash")):
            raise ValueError("input_session_invalid: ambiguous source identity")
        bounds = row.get("sourceWindow") if row.get("mode") == "NATIVE_CONTEXT" else row.get("window")
        lower, upper = _instant(bounds["startTime"]), _instant(bounds["endTime"])
        if lower >= upper:
            raise ValueError("input_session_invalid: empty source window")
        item = {"row": row, "lower": lower, "upper": upper}
        if row.get("mode") == "NATIVE_CONTEXT":
            if (row.get("session") != "NATIVE" or row.get("sessionProfile") != "CME_MNQ_NATIVE_CONTEXT"
                    or row.get("coverageRole") != "HIGHER_CONTEXT"
                    or row.get("symbol") != "MNQ" or row.get("instrumentId") != "future.MNQ"
                    or row.get("calendar") != "CME_FUTURES" or row.get("timezone") != "America/Chicago"
                    or row.get("timeframe") not in {"1h", "1d"}):
                raise ValueError("input_session_invalid: unknown native context semantics")
            from ati_shared_sdk.common.market_data.context_calendar import expected_mnq_context_slots
            schedule = expected_mnq_context_slots(row["timeframe"], lower, upper)
            item["nativeLabels"] = {entry["timestamp"] for entry in schedule["slots"]}
        elif row.get("mode") == "EXACT_SESSION":
            from ati_shared_sdk.common.market_data.session_profiles import exact_session_profile, exact_session_schedule
            if row.get("session") != policy["session"]:
                raise ValueError("input_session_invalid: source session differs from policy")
            profile = exact_session_profile(row["calendar"], row["session"], row["instrumentId"], row["timeframe"])
            if row["sessionProfile"] != profile.name or row["timezone"] != profile.timezone:
                raise ValueError("input_session_invalid: source profile differs from its calendar")
            calendar = exact_session_schedule(profile, row["instrumentId"], lower, upper)
            for field in ("calendarVersion", "calendarEvidenceHash", "calendarEvidenceBounds"):
                if row.get(field) != calendar["identity"].get(field):
                    raise ValueError("input_session_invalid: source calendar evidence differs")
            def daily_label(entry):
                return datetime.fromisoformat(entry["date"]).replace(tzinfo=ZoneInfo(profile.timezone)).astimezone(UTC)
            expected = {entry["date"]: entry for entry in calendar["sessions"]
                if (lower <= daily_label(entry) < upper if row["timeframe"] == "1d"
                    else _instant(entry["sessionOpen"]) < upper and _instant(entry["sessionClose"]) > lower)}
            sessions = row.get("sessions")
            if not isinstance(sessions, list) or len(sessions) != len(expected):
                raise ValueError("input_session_invalid: full source calendar is missing")
            intervals = []
            labels = set()
            for session in sessions:
                label = session.get("date")
                reference = expected.get(label)
                if (label in labels or reference is None
                        or any(_instant(session.get(field)) != _instant(reference[field])
                            for field in ("sessionOpen", "sessionClose"))):
                    raise ValueError("input_session_invalid: source calendar boundary mismatch")
                labels.add(label)
                expected_start = daily_label(reference) if row["timeframe"] == "1d" else _instant(reference["sessionOpen"])
                if (_instant(session.get("startTime")) != expected_start
                        or _instant(session.get("endTime")) != _instant(reference["sessionClose"])):
                    raise ValueError("input_session_invalid: source session label bounds mismatch")
                if row["session"] == "ETH":
                    actual = session.get("matchingIntervals") or []
                    wanted = reference["matchingIntervals"]
                    if (len(actual) != len(wanted) or any(
                        _instant(a[field]) != _instant(b[field])
                        for a, b in zip(actual, wanted) for field in ("startTime", "endTime"))):
                        raise ValueError("input_session_invalid: matching intervals mismatch")
                if row["timeframe"] == "1d":
                    if _instant(session["startTime"]) != daily_label(reference):
                        raise ValueError("input_session_invalid: daily source label differs from its calendar")
                    intervals.append((daily_label(reference), _instant(session["sessionClose"])))
                else:
                    intervals.extend((_instant(value["startTime"]), _instant(value["endTime"]))
                        for value in reference.get("matchingIntervals", [{"startTime": reference["sessionOpen"], "endTime": reference["sessionClose"]}]))
            intervals.sort()
            item.update(intervals=intervals, starts=[value[0] for value in intervals])
        else:
            raise ValueError("input_session_invalid: unsupported source selection")
        result[key] = item
    return result


def snapshot_input_session_contract(snapshot):
    policy = snapshot.get("inputSessionPolicy")
    if policy is None:
        return None
    contract = snapshot.get("inputSessionContract")
    if not isinstance(contract, Mapping) or contract.get("policy") != validate_input_session_policy(policy):
        raise ValueError("input_session_invalid: snapshot contract differs from its frozen policy")
    _validated_contract(json.dumps(contract, sort_keys=True, separators=(",", ":")))
    return deepcopy(contract)


def input_session_source_bounds(contract):
    if contract is None:
        return {}
    return {tuple(key.split("|")): (source["lower"], source["upper"])
        for key, source in _validated_contract(json.dumps(contract, sort_keys=True, separators=(",", ":"))).items()}


def request_input_session_contract(request: Any) -> dict[str, Any] | None:
    raw = getattr(request.execution, "researchInputSessionContract", None)
    if raw is None:
        return None
    sources = _validated_contract(json.dumps(raw, sort_keys=True, separators=(",", ":")))
    roles = getattr(request.execution, "researchDatasetRoles", None)
    for key, source in sources.items():
        role = source["row"].get("coverageRole")
        if ((roles is not None and roles.get(key) != role)
                or (role == "HIGHER_CONTEXT" and (roles is None or roles.get(key) != role))):
            raise ValueError("input_session_invalid: request source roles differ from frozen contract")
    return raw


def bind_prepared_input_sessions(request: Any, manifest: Mapping[str, Any]) -> dict[str, Any]:
    return bind_prepared_input_contract(request_input_session_contract(request), manifest)


def bind_prepared_input_contract(contract: Mapping[str, Any] | None, manifest: Mapping[str, Any]) -> dict[str, Any]:
    if contract is None:
        return dict(manifest)
    if contract.get('schemaVersion')=='research-source-input-session.v2':
        from .observed_input_scope import bind
        return bind(contract,manifest)
    sources = _validated_contract(json.dumps(contract, sort_keys=True, separators=(",", ":")))
    for key, source in sources.items():
        row = source["row"]
        if any((manifest.get(field) or {}).get(key) != row[expected]
                for field, expected in (("sourceDatasetVersions", "datasetVersion"), ("sourceManifestHashes", "manifestHash"))):
            raise ValueError(f"input_session_invalid: prepared source identity differs for {key}")
        lower = _instant((manifest.get("datasetStartTimes") or {}).get(key))
        upper = _instant((manifest.get("datasetEndTimes") or {}).get(key))
        if not source["lower"] <= lower < upper <= source["upper"]:
            raise ValueError(f"input_session_invalid: prepared history leaves certified source window for {key}")
    return {**manifest, "inputSessionContractHash": contract["contentHash"]}


def filter_source_input_bars(request: Any, bars: Sequence[dict[str, Any]], *, symbol: str, timeframe: str) -> list[dict[str, Any]]:
    contract = request_input_session_contract(request)
    if contract is None:
        return list(bars)  # Legacy input semantics are unbound, never certified RTH-only.
    manifest = decode_reference_locator(request.market_data_snapshot_locator)
    return filter_prepared_source_bars(contract, manifest, bars, symbol=symbol, timeframe=timeframe)


def filter_prepared_source_bars(contract, manifest, bars, *, symbol, timeframe):
    if contract is None:
        return list(bars)
    if contract.get('schemaVersion')=='research-source-input-session.v2':
        from .observed_input_scope import filter_bars
        return filter_bars(contract,manifest,bars,symbol=symbol,timeframe=timeframe)
    sources = _validated_contract(json.dumps(contract, sort_keys=True, separators=(",", ":")))
    key = f"{symbol.strip().upper()}|{timeframe.strip().lower()}"
    source = sources.get(key)
    if source is None:
        raise ValueError(f"input_session_invalid: subscription is not frozen: {key}")
    if manifest.get("inputSessionContractHash") != contract["contentHash"]:
        raise ValueError("input_session_invalid: prepared input contract is missing or changed")
    for field, expected in (("sourceDatasetVersions", "datasetVersion"), ("sourceManifestHashes", "manifestHash")):
        if (manifest.get(field) or {}).get(key) != source["row"][expected]:
            raise ValueError(f"input_session_invalid: source identity changed: {key}")
    selected = []
    step = timeframe_step(timeframe)
    for bar in bars:
        stamp = _instant(bar.get("timestamp") or bar.get("time"))
        if not source["lower"] <= stamp < source["upper"]:
            raise ValueError(f"input_session_invalid: bar leaves certified history window: {key}")
        if source["row"]["mode"] == "NATIVE_CONTEXT":
            if stamp not in source["nativeLabels"]:
                raise ValueError("input_session_invalid: native context label is outside its source calendar")
            selected.append(bar)
            continue
        index = bisect_right(source["starts"], stamp) - 1
        if index < 0:
            continue
        opened, closed = source["intervals"][index]
        if not opened <= stamp < closed:
            continue
        if timeframe == "1d":
            if stamp != opened:
                raise ValueError("input_session_invalid: daily source label differs from its calendar")
        elif (stamp - opened) % step:
            raise ValueError("input_session_invalid: source bar is off the selected session grid")
        # An OHLC that straddles the selected close cannot certify RTH input.
        completed = _instant(bar["end"]) if bar.get("end") is not None else (closed if timeframe == "1d" else stamp + step)
        if completed <= stamp or completed > closed:
            raise ValueError("input_session_invalid: source bar crosses the selected session close")
        selected.append(bar)
    return selected
