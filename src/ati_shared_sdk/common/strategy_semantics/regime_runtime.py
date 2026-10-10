"""Bounded, causal bar-to-return execution for the versioned regime indicators.

Calendar contract
-----------------
The caller supplies exchange-calendar-resolved ``barEnd`` (or ``end``),
``sessionId``, and either ``expectedPreviousEnd`` or a gap-free ``sequence``.
The calendar's identity/version are mandatory data configuration. An explicit
null expectedPreviousEnd identifies a calendar baseline; it never authorizes
joining a previous price. No fixed-hour, weekend, holiday, or DST inference is
performed. Start-labelled data must supply an explicit resolved end. ``closed``
or ``is_closed`` must be exactly True and ``availableAt`` is mandatory.

All indicators in one runtime consume one shared return deque. Per push, memory
is O(max(N + lagBars)) plus bounded lag diagnostics and duplicate identities;
math work is O(N) for VR/ACF and O(N*K) for DFA, never O(total history).
"""
from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Iterable, Mapping
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import math
from numbers import Real
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .regime_indicators import (
    canonical_regime_name,
    compute_regime_indicator,
    normalize_regime_params,
    semantic_parameter_hash,
    stable_log_return,
)

REGIME_RUNTIME_VERSION = "regime_runtime.v1"
REGIME_STATE_VERSION = "regime_runtime_state.v1"
RETURN_DEFINITION_VERSION = "log_close_difference_v1"
SDK_VERSION = "0.1.0"
EXAMPLE_DATA_CONFIG = {
    "symbol": "TEST", "contract": "FIXTURE", "priceField": "close", "timeframe": "1m",
    "session": "ETH", "timezone": "UTC", "calendarId": "test-calendar",
    "calendarVersion": "v1", "adjustmentMethod": "none", "dataVersion": "fixture-v1",
    "timestampLabel": "end", "snapshotMode": "point_in_time",
}
_REASON_ORDER = (
    "non_finite_input", "non_positive_price", "previous_price_invalid", "missing_input",
    "discontinuity_reset", "insufficient_history", "zero_variance", "invalid_fluctuation",
    "numeric_failure",
)
_NONEMPTY_STRING_SCHEMA = {"type": "string", "minLength": 1, "pattern": r"\S"}
_AWARE_TIMESTAMP_SCHEMA = {
    "type": "string", "format": "date-time", "pattern": r"(?:Z|[+-]\d{2}:\d{2})$",
    "description": "ISO 8601 timestamp with explicit UTC offset; never a naive exchange-local time.",
}
REGIME_DATA_CONFIG_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "urn:ati:regime:data-config:v1",
    "title": "Versioned regime data identity",
    "type": "object", "additionalProperties": False,
    "required": ["symbol", "priceField", "timeframe", "session", "timezone", "calendarId", "calendarVersion", "adjustmentMethod", "dataVersion"],
    "properties": {
        "symbol": dict(_NONEMPTY_STRING_SCHEMA),
        "contract": dict(_NONEMPTY_STRING_SCHEMA),
        "continuousContractMethod": {**_NONEMPTY_STRING_SCHEMA, "description": "Declared, traceable continuous-contract selection method; contract or this field is mandatory."},
        "priceField": {"type": "string", "const": "close"},
        "timeframe": {**_NONEMPTY_STRING_SCHEMA, "description": "Selected trading-bar period; calendar adjacency is supplied per row, never inferred from this label."},
        "session": {"type": "string", "enum": ["ETH", "RTH"]},
        "timezone": {**_NONEMPTY_STRING_SCHEMA, "description": "Valid IANA exchange timezone, validated with zoneinfo."},
        "calendarId": dict(_NONEMPTY_STRING_SCHEMA),
        "calendarVersion": dict(_NONEMPTY_STRING_SCHEMA),
        "adjustmentMethod": {**_NONEMPTY_STRING_SCHEMA, "description": "none or a declared traceable adjustment/roll method; an adjusted series also requires its version and revision availability."},
        "adjustmentVersion": dict(_NONEMPTY_STRING_SCHEMA),
        "adjustmentRevisionAvailableAt": dict(_AWARE_TIMESTAMP_SCHEMA),
        "dataVersion": dict(_NONEMPTY_STRING_SCHEMA),
        "timestampLabel": {"type": "string", "enum": ["start", "end"], "default": "end"},
        "snapshotMode": {"type": "string", "enum": ["point_in_time", "retrospective"], "default": "point_in_time"},
        "periodSeconds": {"type": "integer", "minimum": 1},
    },
    "anyOf": [{"required": ["contract"]}, {"required": ["continuousContractMethod"]}],
    "allOf": [{"if": {"required": ["adjustmentMethod"], "properties": {"adjustmentMethod": {"not": {"const": "none"}}}},
               "then": {"required": ["adjustmentVersion"]}},
              {"if": {"allOf": [{"required": ["adjustmentMethod"], "properties": {"adjustmentMethod": {"not": {"const": "none"}}}}, {"not": {"required": ["snapshotMode"], "properties": {"snapshotMode": {"const": "retrospective"}}}}]},
               "then": {"required": ["adjustmentRevisionAvailableAt"]}}],
    "examples": [dict(EXAMPLE_DATA_CONFIG)],
}
_REGIME_BAR_PROPERTIES = {
    "close": {"type": ["number", "null"], "description": "Finite positive closing price. Null/nonpositive/nonfinite or malformed source prices produce per-row quality diagnostics, never filled values."},
    "barEnd": dict(_AWARE_TIMESTAMP_SCHEMA), "end": dict(_AWARE_TIMESTAMP_SCHEMA),
    "timestamp": {**_AWARE_TIMESTAMP_SCHEMA, "description": "End fallback only when dataConfig.timestampLabel=end. Start labels require explicit calendar-resolved barEnd/end."},
    "start": dict(_AWARE_TIMESTAMP_SCHEMA), "availableAt": dict(_AWARE_TIMESTAMP_SCHEMA),
    "closed": {"const": True}, "is_closed": {"const": True}, "isClosed": {"const": True},
    "sessionId": {**_NONEMPTY_STRING_SCHEMA, "description": "Exchange-calendar session identifier; never inferred from calendar day or fixed hours."},
    "expectedPreviousEnd": {"anyOf": [dict(_AWARE_TIMESTAMP_SCHEMA), {"type": "null"}],
                            "description": "Calendar-resolved preceding selected trading-bar end. Null establishes a baseline, never permission to bridge a gap."},
    "sequence": {"type": "integer", "minimum": 0, "description": "Calendar-selected gap-free bar ordinal; consecutive selected bars increment by one. May restart only at a reset session boundary."},
    "eventId": dict(_NONEMPTY_STRING_SCHEMA), "revisionVersion": dict(_NONEMPTY_STRING_SCHEMA),
    "revisionAvailableAt": dict(_AWARE_TIMESTAMP_SCHEMA), "isRevision": {"type": "boolean"},
    "split": {"type": "boolean"}, "rollover": {"type": "boolean"},
    "symbol": dict(_NONEMPTY_STRING_SCHEMA), "contract": dict(_NONEMPTY_STRING_SCHEMA),
    "timeframe": dict(_NONEMPTY_STRING_SCHEMA), "session": {"type": "string", "enum": ["ETH", "RTH"]},
    "calendarId": dict(_NONEMPTY_STRING_SCHEMA), "calendarVersion": dict(_NONEMPTY_STRING_SCHEMA),
    "dataVersion": dict(_NONEMPTY_STRING_SCHEMA),
}
REGIME_FRAME_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "urn:ati:regime:frame:v1", "title": "Causal calendar-resolved regime input frame",
    "type": "array",
    "description": "Ordered bar events. This describes valid input; malformed source rows retain null row-quality evidence instead of aborting the batch. For start-labelled data, require explicit barEnd/end and start/timestamp together. Related data identity must match dataConfig. All present closure aliases must be true.",
    "items": {
        "type": "object", "additionalProperties": True,
        "required": ["close", "availableAt", "sessionId"], "properties": _REGIME_BAR_PROPERTIES,
        "allOf": [
            {"anyOf": [{"required": ["barEnd"]}, {"required": ["end"]}, {"required": ["timestamp"]}]},
            {"anyOf": [{"required": ["closed"]}, {"required": ["is_closed"]}, {"required": ["isClosed"]}]},
            {"anyOf": [{"required": ["expectedPreviousEnd"]}, {"required": ["sequence"]}]},
        ],
    },
    "examples": [[{"barEnd": "2026-01-02T14:31:00Z", "availableAt": "2026-01-02T14:31:00Z", "closed": True,
                   "sessionId": "2026-01-02", "expectedPreviousEnd": None, "close": 100.0}]],
}
_DATA_FIELDS = frozenset(REGIME_DATA_CONFIG_SCHEMA["properties"])



class RegimeRuntimeError(ValueError):
    """Request/recovery error, with stable machine-readable code and path."""

    def __init__(self, message: str, *, code: str, path: str) -> None:
        super().__init__(message)
        self.code = code
        self.path = path

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "path": self.path, "message": str(self)}


def _fail(message: str, code: str, path: str) -> None:
    raise RegimeRuntimeError(message, code=code, path=path)


def _time(value: Any, path: str) -> datetime:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, OverflowError):
            _fail("Timestamp must be timezone-aware ISO 8601.", "invalid_timestamp", path)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        _fail("Timestamp must be timezone-aware ISO 8601.", "invalid_timestamp", path)
    return value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z") if value is not None else None


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _reasons(values: Iterable[str | None]) -> list[str]:
    unique = list(dict.fromkeys(x for x in values if x))
    return sorted(unique, key=lambda item: (_REASON_ORDER.index(item) if item in _REASON_ORDER else len(_REASON_ORDER), unique.index(item)))


def normalize_regime_data_config(config: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(config, Mapping):
        _fail("dataConfig must be an object.", "invalid_type", "dataConfig")
    extra = sorted(set(config) - _DATA_FIELDS, key=str)
    if extra:
        _fail("Unknown data configuration field.", "unknown_field", f"dataConfig.{extra[0]}")
    result = dict(config)
    for key in REGIME_DATA_CONFIG_SCHEMA["required"]:
        if not isinstance(result.get(key), str) or not result[key].strip():
            _fail("A nonempty string is required.", "required_field", f"dataConfig.{key}")
    for key in ("contract", "continuousContractMethod", "adjustmentVersion"):
        if key in result and (not isinstance(result[key], str) or not result[key].strip()):
            _fail("Expected a nonempty string.", "invalid_type", f"dataConfig.{key}")
    if not result.get("contract") and not result.get("continuousContractMethod"):
        _fail("Declare a contract or a continuous-contract method.", "required_field", "dataConfig.contract")
    if result["priceField"] != "close":
        _fail("Version one requires close prices.", "unsupported_value", "dataConfig.priceField")
    if result["session"] not in REGIME_DATA_CONFIG_SCHEMA["properties"]["session"]["enum"]:
        _fail("session must be ETH or RTH.", "unsupported_value", "dataConfig.session")
    try:
        ZoneInfo(result["timezone"])
    except (ValueError, ZoneInfoNotFoundError):
        _fail("Unknown exchange timezone.", "unsupported_value", "dataConfig.timezone")
    result.setdefault("timestampLabel", REGIME_DATA_CONFIG_SCHEMA["properties"]["timestampLabel"]["default"])
    result.setdefault("snapshotMode", REGIME_DATA_CONFIG_SCHEMA["properties"]["snapshotMode"]["default"])
    if not isinstance(result["timestampLabel"], str) or result["timestampLabel"] not in REGIME_DATA_CONFIG_SCHEMA["properties"]["timestampLabel"]["enum"]:
        _fail("Unsupported timestamp label.", "unsupported_value", "dataConfig.timestampLabel")
    if not isinstance(result["snapshotMode"], str) or result["snapshotMode"] not in REGIME_DATA_CONFIG_SCHEMA["properties"]["snapshotMode"]["enum"]:
        _fail("Unsupported snapshot mode.", "unsupported_value", "dataConfig.snapshotMode")
    if "periodSeconds" in result and (type(result["periodSeconds"]) is not int or result["periodSeconds"] <= 0):
        _fail("periodSeconds must be a positive integer.", "invalid_integer", "dataConfig.periodSeconds")
    if result["adjustmentMethod"] != "none":
        if not result.get("adjustmentVersion"):
            _fail("Adjusted series require a version.", "required_field", "dataConfig.adjustmentVersion")
        if result["snapshotMode"] == "point_in_time" and "adjustmentRevisionAvailableAt" not in result:
            _fail("Adjusted series require revision availability.", "required_field", "dataConfig.adjustmentRevisionAvailableAt")
    if "adjustmentRevisionAvailableAt" in result:
        result["adjustmentRevisionAvailableAt"] = _iso(_time(result["adjustmentRevisionAvailableAt"], "dataConfig.adjustmentRevisionAvailableAt"))
    return result


def _json_price(value: Any) -> Any:
    if isinstance(value, Real) and not isinstance(value, bool):
        try:
            number = float(value)
            return number if math.isfinite(number) else repr(number)
        except (ValueError, OverflowError):
            return repr(value)
    return None if value is None else {"type": type(value).__name__, "repr": repr(value)}


class RegimeRuntime:
    """One immutable data identity and one continuity policy per shared stream."""

    def __init__(self, indicators: list[dict[str, Any]], data_config: dict[str, Any]) -> None:
        self.data_config = normalize_regime_data_config(data_config)
        if not isinstance(indicators, list) or not indicators:
            _fail("At least one indicator is required.", "required_field", "indicators")
        self.indicators: dict[str, dict[str, Any]] = {}
        self.indicator_names: dict[str, str] = {}
        for index, item in enumerate(indicators):
            if not isinstance(item, Mapping):
                _fail("Indicator must be an object.", "invalid_type", f"indicators[{index}]")
            extra = set(item) - {"name", "parameters", "id"}
            if extra:
                _fail("Unknown indicator field.", "unknown_field", f"indicators[{index}].{sorted(extra)[0]}")
            name = canonical_regime_name(item.get("name"))
            identity = item.get("id", name)
            if not isinstance(identity, str) or not identity:
                _fail("Indicator id must be a nonempty string.", "invalid_type", f"indicators[{index}].id")
            if identity in self.indicators:
                _fail("Indicator ids must be unique.", "duplicate_indicator", f"indicators[{index}].id")
            self.indicator_names[identity] = name
            self.indicators[identity] = normalize_regime_params(name, item.get("parameters", {}))
        policies = {tuple(params[key] for key in ("sessionBoundary", "unexpectedGapPolicy", "numericPolicy")) for params in self.indicators.values()}
        if len(policies) != 1:
            _fail("Shared returns require identical continuity and numeric policies.", "incompatible_shared_policy", "indicators")
        self._session_policy = next(iter(self.indicators.values()))["sessionBoundary"]
        self._max_n = max(p["n"] for p in self.indicators.values())
        self._identity_limit = max(p["n"] + 1 + p["lagBars"] for p in self.indicators.values())
        self.parameter_hashes = {name: semantic_parameter_hash(self.indicator_names[name], params, self.data_config) for name, params in self.indicators.items()}
        self.config_hash = _digest({"runtimeVersion": REGIME_RUNTIME_VERSION, "indicators": self.parameter_hashes, "dataConfig": self.data_config})
        self._returns: deque[dict[str, Any]] = deque(maxlen=self._max_n)
        self._lag = {name: deque(maxlen=params["lagBars"] + 1) for name, params in self.indicators.items()}
        self._previous_price: float | None = None
        self._previous_available: str | None = None
        self._previous_invalid = False
        self._last_end: str | None = None
        self._last_available: str | None = None
        self._last_event_id: str | None = None
        self._last_fingerprint: str | None = None
        self._last_revision: str | None = None
        self._last_session: str | None = None
        self._last_contract: str | None = None
        self._last_sequence: int | None = None
        self._last_output: dict[str, Any] | None = None
        self._seen: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._seen_ids: dict[str, str] = {}
        self._processed_bars = 0
        self._current_provenance: dict[str, Any] = {}

    def _reset(self, *, bad_price: bool = False) -> None:
        self._returns.clear()
        for buffer in self._lag.values():
            buffer.clear()
        self._previous_price = None
        self._previous_available = None
        self._previous_invalid = bad_price
        self._last_output = None

    def _decorate(self, name: str, diagnostic: dict[str, Any], *, end: str | None, available: str | None, input_diagnostic: dict[str, Any]) -> dict[str, Any]:
        params = self.indicators[name]
        diagnostic.update({
            "definitionVersion": self.indicator_names[name], "runtimeVersion": REGIME_RUNTIME_VERSION,
            "returnDefinition": RETURN_DEFINITION_VERSION, "sdkVersion": SDK_VERSION,
            "parameters": deepcopy(params), "parameterHash": self.parameter_hashes[name],
            "numericPolicy": params["numericPolicy"], "dataConfig": deepcopy(self.data_config),
            "dataVersion": self.data_config["dataVersion"], "availableAt": available,
            "barEnd": end, "sourceBarEnd": end, "lagBars": params["lagBars"],
            "requiredN": params["n"], "requiredBars": params["n"] + 1 + params["lagBars"],
            "returnInput": deepcopy(input_diagnostic), "snapshotMode": self.data_config["snapshotMode"],
            "availabilityBasis": "logical_bar_close_retrospective_snapshot" if self.data_config["snapshotMode"] == "retrospective" else "declared_source_availability",
            "actualPIT": self.data_config["snapshotMode"] == "point_in_time",
        })
        diagnostic.update(deepcopy(self._current_provenance))
        if self.data_config["snapshotMode"] == "retrospective":
            diagnostic["actualPIT"] = False
        session_capacity = self._current_provenance.get("sessionExpectedBarCount")
        if params["sessionBoundary"] == "reset" and type(session_capacity) is int and params["n"] + 1 + params["lagBars"] > session_capacity:
            diagnostic.setdefault("warnings", []).append("session_warmup_unreachable")
            diagnostic["sessionWarmupBudget"] = {"scheduledPricePositions": session_capacity, "requiredPricePositions": params["n"] + 1 + params["lagBars"], "policy": "reset", "parametersChanged": False}
        diagnostic["reasons"] = _reasons(diagnostic.get("reasons", []) + [diagnostic.get("reason")])
        diagnostic["reason"] = diagnostic["reasons"][0] if diagnostic["reasons"] else None
        return diagnostic

    def _invalid(self, reasons: list[str], *, end: str | None = None, available: str | None = None, input_diagnostic: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
        reasons = _reasons(reasons)
        result = {}
        for name, params in self.indicators.items():
            base = compute_regime_indicator(self.indicator_names[name], [], params)
            base.update(value=None, status="invalid", reason=reasons[0], reasons=reasons, validN=0)
            result[name] = self._decorate(name, base, end=end, available=available, input_diagnostic=input_diagnostic or {"value": None, "reason": reasons[0], "reasons": reasons})
        return result

    def push(self, row: Mapping[str, Any], decision_time: Any = None) -> dict[str, dict[str, Any]]:
        """Process a row once. Unavailable/provisional rows never advance state.

        Historical revisions raise ``replay_required`` before state mutation.
        Replay with a new runtime, filtering each event by revisionAvailableAt.
        Ordinary row-quality failures produce null diagnostics instead of aborting.
        """
        self._current_provenance = {key: deepcopy(row[key]) for key in ("snapshotObservedAt", "sourceRevisionAvailableAt", "sourceAvailableAt", "referencePreparedAt", "referenceSelectionStartedAt", "adjustmentObservedAt", "sourceDatasetVersion", "sourceManifestHash", "viewDatasetVersion", "viewManifestHash", "regimeSourceVersion", "marketDataBridgeVersion", "regimeBridgeError", "sourceIdentityPinned", "sessionExpectedBarCount", "actualPIT") if isinstance(row, Mapping) and key in row}
        if not isinstance(row, Mapping):
            return self._invalid(["missing_input", "invalid_row_type"])
        end = available = None
        try:
            raw_end = row.get("barEnd", row.get("end"))
            if raw_end is None and self.data_config["timestampLabel"] == "end":
                raw_end = row.get("timestamp")
            end_dt = _time(raw_end, "row.barEnd")
            end = _iso(end_dt)
            available_dt = _time(row.get("availableAt"), "row.availableAt")
            available = _iso(available_dt)
            closure_fields = [row[field] for field in ("closed", "is_closed", "isClosed") if field in row]
            if not closure_fields or any(value is not True for value in closure_fields):
                return self._invalid(["bar_not_closed", row.get("regimeBridgeError")], end=end, available=available)
            if self.data_config["timestampLabel"] == "start":
                start_dt = _time(row.get("start", row.get("timestamp")), "row.start")
                if start_dt >= end_dt:
                    return self._invalid(["invalid_bar_interval"], end=end, available=available)
            if available_dt < end_dt:
                return self._invalid(["availability_before_close"], end=end, available=available)
            revision_available = row.get("revisionAvailableAt")
            if revision_available is not None and self.data_config["snapshotMode"] == "point_in_time":
                available_dt = max(available_dt, _time(revision_available, "row.revisionAvailableAt"))
            elif revision_available is not None:
                self._current_provenance.setdefault("sourceRevisionAvailableAt", revision_available)
            adjustment_available = self.data_config.get("adjustmentRevisionAvailableAt")
            if adjustment_available is not None and self.data_config["snapshotMode"] == "point_in_time":
                available_dt = max(available_dt, _time(adjustment_available, "dataConfig.adjustmentRevisionAvailableAt"))
            elif adjustment_available is not None:
                self._current_provenance.setdefault("sourceRevisionAvailableAt", adjustment_available)
            available = _iso(available_dt)
            decision = _time(decision_time, "decisionTime") if decision_time is not None else available_dt
            if available_dt > decision:
                return self._invalid(["not_yet_available"], end=end, available=available)
        except (RegimeRuntimeError, OverflowError, ValueError) as exc:
            reason = exc.code if isinstance(exc, RegimeRuntimeError) else "invalid_timestamp"
            return self._invalid(["missing_input", reason, row.get("regimeBridgeError")], end=end, available=available)

        if decision_time is not None:
            # A caller can ask an earlier decision after processing a late event.
            # Do not expose either a value or its return-input diagnostic from
            # state whose underlying prices were not available at that decision.
            dependencies = [self._previous_available] + [item["availableAt"] for item in self._returns]
            dependencies.extend(item["availableAt"] for buffer in self._lag.values() for item in buffer)
            known_available = max([available] + [item for item in dependencies if item is not None])
            if _time(known_available, "state.availableAt") > decision:
                if self._last_end is not None and end < self._last_end:
                    self._reset()
                    return self._invalid(["discontinuity_reset", "out_of_order", "not_yet_available"], end=end, available=known_available)
                return self._invalid(["not_yet_available"], end=end, available=known_available)

        session = row.get("sessionId")
        if not isinstance(session, str) or not session:
            self._reset()
            return self._invalid(["missing_input", "missing_session_id", "discontinuity_reset"], end=end, available=available)
        sequence = row.get("sequence")
        if "sequence" in row and (type(sequence) is not int or sequence < 0):
            self._reset()
            return self._invalid(["discontinuity_reset", "invalid_sequence"], end=end, available=available)
        expected = None
        if "expectedPreviousEnd" in row:
            try:
                expected = _iso(_time(row["expectedPreviousEnd"], "row.expectedPreviousEnd")) if row["expectedPreviousEnd"] is not None else None
            except RegimeRuntimeError:
                self._reset()
                return self._invalid(["discontinuity_reset", "invalid_expected_previous_end"], end=end, available=available)
        elif "sequence" not in row:
            self._reset()
            return self._invalid(["missing_input", "discontinuity_reset", "missing_continuity_evidence"], end=end, available=available)
        if expected is not None and expected >= end:
            self._reset()
            return self._invalid(["discontinuity_reset", "invalid_expected_previous_end"], end=end, available=available)
        identity_mismatches = [key for key in ("symbol", "timeframe", "session", "calendarId", "calendarVersion", "dataVersion") if key in row and row[key] != self.data_config[key]]
        if identity_mismatches:
            self._reset()
            return self._invalid(["discontinuity_reset", "data_identity_mismatch"], end=end, available=available)
        contract = row.get("contract", self.data_config.get("contract"))
        if contract is not None and (not isinstance(contract, str) or not contract):
            self._reset()
            return self._invalid(["missing_input", "discontinuity_reset", "invalid_contract"], end=end, available=available)
        if not self.data_config.get("continuousContractMethod") and contract != self.data_config.get("contract"):
            self._reset()
            return self._invalid(["discontinuity_reset", "contract_mismatch"], end=end, available=available)
        revision = row.get("revisionVersion", self.data_config["dataVersion"])
        if not isinstance(revision, str) or not revision:
            self._reset()
            return self._invalid(["missing_input", "invalid_revision_version"], end=end, available=available)
        event_id = row.get("eventId", end)
        if not isinstance(event_id, str) or not event_id:
            self._reset()
            return self._invalid(["missing_input", "invalid_event_id"], end=end, available=available)
        fingerprint = _digest({"end": end, "availableAt": available, "sessionId": session, "contract": contract, "revisionVersion": revision,
                               "eventId": event_id, "price": _json_price(row.get(self.data_config["priceField"])), "sequence": sequence,
                               "expectedPreviousEnd": expected, "hasExpectedPreviousEnd": "expectedPreviousEnd" in row,
                               "split": row.get("split") is True, "rollover": row.get("rollover") is True})
        prior_event = self._seen.get(end)
        prior_identity_end = self._seen_ids.get(event_id)
        if prior_identity_end is not None and prior_identity_end != end:
            self._reset()
            self._last_output = self._invalid(["discontinuity_reset", "duplicate_conflict"], end=end, available=available)
            return deepcopy(self._last_output)
        if row.get("isRevision") is True or (prior_event and prior_event["revision"] != revision) or (self._last_end and end <= self._last_end and revision != self._last_revision):
            _fail("Historical revisions require explicit invalidation and replay.", "replay_required", "row.revisionVersion")
        if prior_event:
            if prior_event["fingerprint"] == fingerprint:
                if end == self._last_end and self._last_output is not None:
                    return deepcopy(self._last_output)
                return self._invalid(["duplicate_ignored"], end=end, available=available)
            self._reset()
            result = self._invalid(["discontinuity_reset", "duplicate_conflict"], end=end, available=available)
            self._last_output = deepcopy(result)
            return result
        if self._last_end is not None and end <= self._last_end:
            self._reset()
            return self._invalid(["discontinuity_reset", "out_of_order"], end=end, available=available)

        reset_reasons: list[str] = []
        session_changed = self._last_session is not None and session != self._last_session
        if session_changed and self._session_policy == "reset":
            reset_reasons.append("session_boundary_reset")
        if self._last_end is not None:
            if "expectedPreviousEnd" in row and expected != self._last_end:
                # A calendar baseline on a reset session is expected, but carry
                # still requires explicit proof that these are adjacent bars.
                if not (session_changed and self._session_policy == "reset" and expected is None):
                    reset_reasons.append("unexpected_gap")
            if sequence is not None and self._last_sequence is not None and sequence != self._last_sequence + 1:
                if not (session_changed and self._session_policy == "reset"):
                    reset_reasons.append("unexpected_gap")
        if self._last_contract is not None and contract != self._last_contract and self.data_config["adjustmentMethod"] == "none":
            reset_reasons.append("contract_roll_reset")
        if row.get("split") is True or row.get("rollover") is True:
            if self.data_config["adjustmentMethod"] == "none":
                reset_reasons.append("unadjusted_corporate_action")
        if reset_reasons:
            self._reset(bad_price=self._previous_invalid)
        price = row.get(self.data_config["priceField"])
        input_diagnostic = stable_log_return(self._previous_price, price)
        input_reason = input_diagnostic.get("reason")
        input_diagnostic["reasons"] = [input_reason] if input_reason else []
        if self._previous_price is None and self._previous_invalid and input_reason == "insufficient_history":
            input_diagnostic.update(reason="previous_price_invalid", reasons=["previous_price_invalid"])
            input_reason = "previous_price_invalid"
        current_valid = isinstance(price, Real) and not isinstance(price, bool)
        try:
            current_valid = current_valid and math.isfinite(float(price)) and float(price) > 0.0
        except (ValueError, OverflowError):
            current_valid = False
        if not current_valid:
            self._reset(bad_price=True)
            reset_reasons.append("invalid_price_reset")
        elif input_reason == "numeric_failure":
            self._reset()
            reset_reasons.append("numeric_return_reset")
        elif input_diagnostic.get("value") is not None:
            return_available = max(x for x in (available, self._previous_available) if x is not None)
            self._returns.append({"value": input_diagnostic["value"], "availableAt": return_available})
        if current_valid:
            self._previous_price = float(price)
            self._previous_available = available
            self._previous_invalid = False

        result: dict[str, dict[str, Any]] = {}
        for name, params in self.indicators.items():
            window = list(self._returns)[-params["n"]:]
            diagnostic = compute_regime_indicator(self.indicator_names[name], [x["value"] for x in window], params)
            reasons = list(diagnostic.get("reasons", [])) + [diagnostic.get("reason"), input_reason]
            if reset_reasons:
                reasons.extend(["discontinuity_reset", *reset_reasons])
            diagnostic["reasons"] = _reasons(reasons)
            diagnostic["reason"] = diagnostic["reasons"][0] if diagnostic["reasons"] else None
            if not current_valid:
                diagnostic.update(value=None, status="invalid")
            elif reset_reasons:
                diagnostic.update(value=None, status="warmup")
            output_available = max([available] + [x["availableAt"] for x in window])
            diagnostic = self._decorate(name, diagnostic, end=end, available=output_available, input_diagnostic=input_diagnostic)
            if reset_reasons or not current_valid:
                result[name] = diagnostic
                # Reset rows occupy a new causal bar position, but stale values
                # from the previous continuity segment have already been purged.
                delayed_warmup = deepcopy(diagnostic)
                delayed_warmup.update(value=None, status="warmup", reason="insufficient_history", reasons=["insufficient_history"])
                self._lag[name].append(delayed_warmup)
                continue
            delayed_diagnostic = deepcopy(diagnostic)
            if params["lagBars"] and input_reason == "previous_price_invalid":
                delayed_diagnostic["reasons"] = [item for item in delayed_diagnostic["reasons"] if item != "previous_price_invalid"]
                delayed_diagnostic["reason"] = delayed_diagnostic["reasons"][0] if delayed_diagnostic["reasons"] else None
            self._lag[name].append(delayed_diagnostic)
            delay = params["lagBars"]
            if len(self._lag[name]) <= delay:
                waiting = deepcopy(diagnostic)
                waiting_reasons = _reasons(diagnostic["reasons"] + ["insufficient_history", "lag_warmup"])
                waiting.update(value=None, status="warmup", reason=waiting_reasons[0], reasons=waiting_reasons)
                result[name] = waiting
            else:
                shifted = deepcopy(self._lag[name][0])
                shifted["barEnd"] = end
                shifted["availableAt"] = max(available, shifted["availableAt"])
                shifted["returnInput"] = deepcopy(input_diagnostic)
                result[name] = shifted
        self._last_end, self._last_available = end, available
        self._last_event_id, self._last_fingerprint = event_id, fingerprint
        self._last_revision, self._last_session, self._last_contract = revision, session, contract
        self._last_sequence = sequence
        self._last_output = deepcopy(result)
        self._seen[end] = {"fingerprint": fingerprint, "revision": revision, "eventId": event_id}
        self._seen_ids[event_id] = end
        while len(self._seen) > self._identity_limit:
            _, removed = self._seen.popitem(last=False)
            self._seen_ids.pop(removed["eventId"], None)
        self._processed_bars += 1
        return result

    def run(self, rows: Iterable[Mapping[str, Any]], decision_time: Any = None, *, decision_times: Iterable[Any] | None = None) -> list[dict[str, dict[str, Any]]]:
        """Run an ordered chunk through precisely the incremental push path."""
        if decision_times is None:
            return [self.push(row, decision_time=decision_time) for row in rows]
        if decision_time is not None:
            _fail("Choose decision_time or decision_times.", "conflicting_arguments", "decisionTime")
        sentinel = object()
        from itertools import zip_longest
        output = []
        for row, at in zip_longest(rows, decision_times, fillvalue=sentinel):
            if row is sentinel or at is sentinel:
                _fail("Each row needs exactly one decision time.", "length_mismatch", "decisionTimes")
            output.append(self.push(row, decision_time=at))
        return output

    def checkpoint(self) -> dict[str, Any]:
        """JSON-safe bounded state. No unbounded price or output history."""
        payload = {
            "stateVersion": REGIME_STATE_VERSION, "algorithmVersion": REGIME_RUNTIME_VERSION,
            "returnDefinition": RETURN_DEFINITION_VERSION, "configHash": self.config_hash,
            "parameterHashes": deepcopy(self.parameter_hashes), "dataConfig": deepcopy(self.data_config),
            "indicators": deepcopy(self.indicators), "indicatorNames": deepcopy(self.indicator_names), "returns": list(self._returns),
            "lagBuffers": {name: list(buffer) for name, buffer in self._lag.items()},
            "previousPrice": self._previous_price, "previousAvailableAt": self._previous_available,
            "previousInvalid": self._previous_invalid, "lastEnd": self._last_end,
            "lastAvailableAt": self._last_available, "lastEventId": self._last_event_id,
            "lastFingerprint": self._last_fingerprint, "lastRevisionVersion": self._last_revision,
            "lastSessionId": self._last_session, "lastContract": self._last_contract,
            "lastSequence": self._last_sequence, "lastOutput": deepcopy(self._last_output),
            "seenEvents": list(self._seen.items()), "processedBars": self._processed_bars,
            "windowStatistics": {"retainedN": len(self._returns), "mode": "bounded_recompute"},
        }
        payload["stateHash"] = _digest(payload)
        return deepcopy(payload)

    def restore(self, checkpoint: Mapping[str, Any]) -> "RegimeRuntime":
        """Validate compatibility and integrity before changing any live state."""
        if not isinstance(checkpoint, Mapping):
            _fail("Checkpoint must be an object.", "invalid_checkpoint", "checkpoint")
        saved = deepcopy(dict(checkpoint))
        expected = {"stateVersion": REGIME_STATE_VERSION, "algorithmVersion": REGIME_RUNTIME_VERSION,
                    "returnDefinition": RETURN_DEFINITION_VERSION, "configHash": self.config_hash,
                    "parameterHashes": self.parameter_hashes, "dataConfig": self.data_config, "indicators": self.indicators, "indicatorNames": self.indicator_names}
        for key, value in expected.items():
            if saved.get(key) != value:
                _fail("Checkpoint is incompatible; replay is required.", "checkpoint_incompatible", f"checkpoint.{key}")
        state_hash = saved.pop("stateHash", None)
        try:
            if state_hash != _digest(saved):
                _fail("Checkpoint integrity check failed.", "invalid_checkpoint", "checkpoint.stateHash")
            required_keys = set(self.checkpoint()) - {"stateHash"}
            if set(saved) != required_keys:
                raise ValueError("unexpected checkpoint fields")
            returns = saved["returns"]
            if not isinstance(returns, list) or len(returns) > self._max_n:
                raise ValueError("invalid returns")
            for entry in returns:
                if set(entry) != {"value", "availableAt"} or isinstance(entry["value"], bool) or not isinstance(entry["value"], Real) or not math.isfinite(entry["value"]):
                    raise ValueError("invalid return")
                _time(entry["availableAt"], "checkpoint.returns.availableAt")
            if set(saved["lagBuffers"]) != set(self._lag):
                raise ValueError("invalid lag buffers")
            for name, buffer in saved["lagBuffers"].items():
                if not isinstance(buffer, list) or len(buffer) > self.indicators[name]["lagBars"] + 1:
                    raise ValueError("invalid lag buffer")
            previous = saved["previousPrice"]
            if previous is not None and (isinstance(previous, bool) or not isinstance(previous, Real) or not math.isfinite(previous) or previous <= 0):
                raise ValueError("invalid previous price")
            for key in ("previousAvailableAt", "lastEnd", "lastAvailableAt"):
                if saved[key] is not None:
                    _time(saved[key], f"checkpoint.{key}")
            if type(saved["processedBars"]) is not int or saved["processedBars"] < 0:
                raise ValueError("invalid count")
            if not isinstance(saved["seenEvents"], list) or len(saved["seenEvents"]) > self._identity_limit:
                raise ValueError("invalid duplicate cache")
            seen = OrderedDict(saved["seenEvents"])
            if len(seen) != len(saved["seenEvents"]):
                raise ValueError("duplicate checkpoint event")
            for end, event in seen.items():
                _time(end, "checkpoint.seenEvents.end")
                if set(event) != {"fingerprint", "revision", "eventId"} or any(not isinstance(v, str) or not v for v in event.values()):
                    raise ValueError("invalid event identity")
            if len({event["eventId"] for event in seen.values()}) != len(seen):
                raise ValueError("duplicate event identity")
            if type(saved["previousInvalid"]) is not bool:
                raise ValueError("invalid previous-price marker")
            if saved["lastSequence"] is not None and (type(saved["lastSequence"]) is not int or saved["lastSequence"] < 0):
                raise ValueError("invalid sequence")
            for key in ("lastEventId", "lastFingerprint", "lastRevisionVersion", "lastSessionId", "lastContract"):
                if saved[key] is not None and (not isinstance(saved[key], str) or not saved[key]):
                    raise ValueError(f"invalid {key}")
            if saved["lastOutput"] is not None and (not isinstance(saved["lastOutput"], dict) or set(saved["lastOutput"]) != set(self.indicators)):
                raise ValueError("invalid last output")
            if saved["windowStatistics"] != {"retainedN": len(returns), "mode": "bounded_recompute"}:
                raise ValueError("invalid window statistics")
            for name, buffer in saved["lagBuffers"].items():
                for diagnostic in buffer:
                    if not isinstance(diagnostic, dict) or diagnostic.get("definitionVersion") != self.indicator_names[name] or diagnostic.get("parameterHash") != self.parameter_hashes[name]:
                        raise ValueError("invalid lag diagnostic")
                    _time(diagnostic.get("availableAt"), "checkpoint.lagBuffers.availableAt")
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            _fail(f"Invalid checkpoint state: {exc}", "invalid_checkpoint", "checkpoint")
        self._returns = deque(returns, maxlen=self._max_n)
        self._lag = {name: deque(saved["lagBuffers"][name], maxlen=params["lagBars"] + 1) for name, params in self.indicators.items()}
        self._previous_price, self._previous_available = saved["previousPrice"], saved["previousAvailableAt"]
        self._previous_invalid = saved["previousInvalid"]
        self._last_end, self._last_available = saved["lastEnd"], saved["lastAvailableAt"]
        self._last_event_id, self._last_fingerprint = saved["lastEventId"], saved["lastFingerprint"]
        self._last_revision, self._last_session, self._last_contract = saved["lastRevisionVersion"], saved["lastSessionId"], saved["lastContract"]
        self._last_sequence, self._last_output = saved["lastSequence"], saved["lastOutput"]
        self._seen, self._processed_bars = seen, saved["processedBars"]
        self._seen_ids = {item["eventId"]: end for end, item in seen.items()}
        return self
