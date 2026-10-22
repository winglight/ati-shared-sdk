"""Bounded microstructure features and an explicit conditional direction label.

Pure computation only. A sourceContractRef binds a producer's declaration; it
does not authenticate it. Readers must verify the immutable source manifest,
calendar, producer evidence and permissions before using this opt-in adapter.
No asset, band, feature selection, stale tolerance or action is chosen here.
"""

from __future__ import annotations

import math
import re
from collections import deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Literal, Mapping
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, model_validator

from .ml_signal import content_hash

OBJECTIVE_ID = "microstructure-vwap-direction-v1"
PROJECTION_PROFILE = "microstructure-minute-v1"
FEATURE_IDS = ("rel_spread_close", "depth_imb", "microprice_dev", "signed_vol_share_15m")
HORIZON = {
    "kind": "EVENT_DURATION", "entryDelaySeconds": 60, "holdingSeconds": 900,
    "observationBarSeconds": 60, "timestampConvention": "BAR_START",
}
CONDITIONAL_POPULATION = "CONDITIONAL_NON_NEUTRAL"
MINUTE = timedelta(minutes=1)
NY = ZoneInfo("America/New_York")
EPS = 1e-8
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
FeatureId = Literal["rel_spread_close", "depth_imb", "microprice_dev", "signed_vol_share_15m"]
QUOTE_FIELDS = ("close_bid_price", "close_ask_price", "close_bid_size", "close_ask_size", "nbbo_quote_count")
CARRIER_FIELDS = ("trade_at_ask", "trade_at_mid_ask", "trade_at_bid", "trade_at_bid_mid", "volume", "finra_volume")
TARGET_FIELDS = ("vwap", "volume")
_QUOTE_FIELDS = set(QUOTE_FIELDS)
_TRADE_FIELDS = set(CARRIER_FIELDS) | set(TARGET_FIELDS)


class MicrostructureNotReady(ValueError):
    """A precise fail-closed contract/data error, safe to expose as a reason code."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True, revalidate_instances="always")

    @property
    def ref(self) -> str:
        return content_hash(self.model_dump(mode="json", by_alias=True))


class SourceContract(Contract):
    # All producer semantics must be explicit. UNKNOWN is deliberately unsupported.
    projection_profile: Literal["microstructure-minute-v1"] = Field(alias="projectionProfile")
    timestamp_convention: Literal["BAR_START"] = Field(alias="timestampConvention")
    timestamp_timezone: Literal["UTC"] = Field(alias="timestampTimezone")
    bar_duration_seconds: Literal[60] = Field(alias="barDurationSeconds")
    quote_availability: Literal["BAR_COMPLETE_AVAILABLE_AT"] = Field(alias="quoteAvailability")
    trade_availability: Literal["BAR_COMPLETE_AVAILABLE_AT"] = Field(alias="tradeAvailability")
    volume_scope: Literal["EXCHANGE_ONLY"] = Field(alias="volumeScope")
    finra_volume_scope: Literal["FINRA_SEPARATE_NONOVERLAPPING"] = Field(alias="finraVolumeScope")
    trade_location_scope: Literal["EXCHANGE_PLUS_FINRA"] = Field(alias="tradeLocationScope")
    vwap_scope: Literal["EXCHANGE_ONLY"] = Field(alias="vwapScope")
    clock_evidence_ref: Hash = Field(alias="clockEvidenceRef")


class MicrostructureAdapter(Contract):
    schema_version: Literal["ati.microstructure_adapter.v1"] = Field(
        default="ati.microstructure_adapter.v1", alias="schemaVersion"
    )
    source_ref: Hash = Field(alias="sourceRef")
    calendar_ref: Hash = Field(alias="calendarRef")
    source_contract: SourceContract = Field(alias="sourceContract")
    feature_ids: tuple[FeatureId, ...] = Field(alias="featureIds", min_length=1, max_length=4)
    stale_cap_bars: Annotated[int, Field(strict=True, ge=0, le=390)] | None = Field(
        default=None, alias="staleCapBars"
    )
    neutral_band_bps: StrictFloat | StrictInt = Field(alias="neutralBandBps", ge=0)
    zero_return_policy: Literal["EXCLUDE"] = Field(alias="zeroReturnPolicy")
    up_action: Literal["BUY", "SELL", "HOLD"] = Field(alias="upAction")
    down_action: Literal["BUY", "SELL", "HOLD"] = Field(alias="downAction")

    @model_validator(mode="after")
    def explicit_contract(self):
        if len(set(self.feature_ids)) != len(self.feature_ids):
            raise ValueError("microstructure_duplicate_feature")
        if any(f != "signed_vol_share_15m" for f in self.feature_ids) and self.stale_cap_bars is None:
            raise ValueError("microstructure_stale_policy_not_frozen")
        if not _finite(self.neutral_band_bps):
            raise ValueError("microstructure_band_not_finite")
        if self.up_action == self.down_action:
            raise ValueError("microstructure_action_mapping_ambiguous")
        return self


def clock(value) -> datetime:
    """Accept explicit UTC only; never guess units or reinterpret a naive clock."""
    if not isinstance(value, (str, datetime)):
        raise MicrostructureNotReady("CLOCK_TYPE_INVALID")
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError) as exc:
        raise MicrostructureNotReady("CLOCK_INVALID") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise MicrostructureNotReady("CLOCK_TIMEZONE_REQUIRED")
    if result.utcoffset() != timedelta(0):
        raise MicrostructureNotReady("CLOCK_NOT_UTC")
    return result.astimezone(timezone.utc)


def _finite(value):
    try:
        return math.isfinite(value)
    except (OverflowError, TypeError, ValueError):
        return False


def _number(value, *, positive=False) -> float:
    if type(value) not in (int, float):
        raise MicrostructureNotReady("SOURCE_NUMERIC_INVALID")
    if not _finite(value) or (value <= 0 if positive else value < 0):
        raise MicrostructureNotReady("SOURCE_NUMERIC_INVALID")
    return value


def required_source_fields(feature_ids, *, include_target=True) -> tuple[str, ...]:
    """Projection only, not a default selection or proof that a provider has data."""
    if not feature_ids or any(f not in FEATURE_IDS for f in feature_ids):
        raise MicrostructureNotReady("FEATURE_SELECTION_NOT_FROZEN")
    fields = {"timestamp", "end", "symbol", "timeframe", "sourceContractRef"}
    if any(f != "signed_vol_share_15m" for f in feature_ids):
        fields.update((*QUOTE_FIELDS, "quoteAvailableAt"))
    if "signed_vol_share_15m" in feature_ids:
        fields.update((*CARRIER_FIELDS, "tradeAvailableAt"))
    if include_target:
        fields.update((*TARGET_FIELDS, "tradeAvailableAt"))
    return tuple(sorted(fields))


def validate_source_bar(row, *, symbol, source_contract, required_fields=()):
    """Validate only requested dependencies; current-row tape is not a lagged feature.

    Base identity/interval validation always runs. Availability is mandatory for
    the requested quote or trade fields, with no generic availableAt fallback.
    Raw sourceRef is optional: the immutable reader binds the whole source hash.
    """
    source = SourceContract.model_validate(source_contract)
    if not isinstance(row, Mapping) or symbol not in {"SPY", "QQQ"}:
        raise MicrostructureNotReady("SOURCE_BAR_INVALID")
    if row.get("symbol") != symbol or row.get("timeframe") != "1m":
        raise MicrostructureNotReady("SOURCE_IDENTITY_MISMATCH")
    if row.get("sourceContractRef") != source.ref:
        raise MicrostructureNotReady("SOURCE_CONTRACT_BINDING_MISMATCH")
    if row.get("sourceRef") is not None and not re.fullmatch(r"[0-9a-f]{64}", str(row["sourceRef"])):
        raise MicrostructureNotReady("SOURCE_BINDING_MISMATCH")
    start, end = clock(row.get("timestamp")), clock(row.get("end"))
    if start.second or start.microsecond or end - start != MINUTE:
        raise MicrostructureNotReady("BAR_GRID_INVALID")
    if any(row[k] is not True for k in ("isClosed", "is_closed", "closed") if k in row):
        raise MicrostructureNotReady("BAR_NOT_CLOSED")
    result = dict(row, timestamp=start, end=end)
    needed = set(required_fields)
    for name in needed & (_QUOTE_FIELDS | _TRADE_FIELDS):
        if row.get(name) is None:
            raise MicrostructureNotReady("SOURCE_FIELD_MISSING")
        if name == "nbbo_quote_count":
            if type(row[name]) is not int or row[name] < 0:
                raise MicrostructureNotReady("QUOTE_COUNT_INVALID")
        else:
            _number(row[name], positive=name in {"close_bid_price", "close_ask_price", "vwap"})
    for fields, key in ((_QUOTE_FIELDS, "quoteAvailableAt"), (_TRADE_FIELDS, "tradeAvailableAt")):
        if needed & fields:
            if row.get(key) is None:
                raise MicrostructureNotReady("SOURCE_AVAILABILITY_MISSING")
            available = clock(row[key])
            if available < end:
                raise MicrostructureNotReady("SOURCE_AVAILABILITY_BEFORE_CLOSE")
            result[key] = available
    if set(QUOTE_FIELDS) <= needed:
        if row["close_ask_price"] < row["close_bid_price"]:
            raise MicrostructureNotReady("CROSSED_QUOTE")
        depth = row["close_bid_size"] + row["close_ask_size"]
        if not _finite(depth):
            raise MicrostructureNotReady("SOURCE_NUMERIC_INVALID")
        if depth <= 0:
            raise MicrostructureNotReady("ZERO_QUOTE_DEPTH")
    if set(CARRIER_FIELDS) <= needed:
        total = row["volume"] + row["finra_volume"]
        located = sum(row[k] for k in CARRIER_FIELDS[:4])
        if not _finite(total) or not _finite(located) or located > total:
            raise MicrostructureNotReady("TRADE_VOLUME_SCOPE_INCONSISTENT")
    if set(TARGET_FIELDS) <= needed and row["volume"] <= 0:
        raise MicrostructureNotReady("TARGET_VWAP_NO_EXCHANGE_TRADE")
    return result


def _sessions(calendar, adapter, symbol):
    if symbol not in {"SPY", "QQQ"}:
        raise MicrostructureNotReady("SYMBOL_NOT_FROZEN")
    if not isinstance(calendar, (list, tuple)) or not calendar:
        raise MicrostructureNotReady("CALENDAR_NOT_FROZEN")
    if content_hash({"sessions": calendar}) != adapter.calendar_ref:
        raise MicrostructureNotReady("CALENDAR_BINDING_MISMATCH")
    sessions = []
    for item in calendar:
        if not isinstance(item, Mapping):
            raise MicrostructureNotReady("SESSION_CALENDAR_INVALID")
        start, end = clock(item.get("sessionOpen")), clock(item.get("sessionClose"))
        local_start, local_end = start.astimezone(NY), end.astimezone(NY)
        if (
            local_start.date() != local_end.date() or item.get("date") != local_start.date().isoformat()
            or local_start.weekday() >= 5
            or (local_start.hour, local_start.minute, local_start.second, local_start.microsecond) != (9, 30, 0, 0)
            or (local_end.hour, local_end.minute, local_end.second, local_end.microsecond) not in ((13, 0, 0, 0), (16, 0, 0, 0))
            or (sessions and sessions[-1]["end"] >= start)
        ):
            raise MicrostructureNotReady("SESSION_CALENDAR_INVALID")
        sessions.append({"sessionId": item["date"], "start": start, "end": end})
    return sessions


def _failure(reason, *, index=None, session_id=None, adapter=None, symbol=None):
    return {
        "schemaVersion": "ati.microstructure_feature.v1", "status": "NOT_READY",
        "reasonCode": reason, "sourceBarIndex": index, "sessionId": session_id,
        "symbol": symbol, "featureIds": list(adapter.feature_ids) if adapter else [],
        "features": None, "featureValues": None, "featureAvailableAt": None,
        "decisionTime": None, "sourceRef": adapter.source_ref if adapter else None,
        "calendarRef": adapter.calendar_ref if adapter else None,
        "featureAdapterRef": adapter.ref if adapter else None, "tradingAuthority": "NONE",
    }


class MicrostructureFeatureState:
    """One session; at most max(15, staleCapBars) prior bars, no full-history cache."""

    def __init__(self, *, session, adapter, symbol):
        self.adapter = MicrostructureAdapter.model_validate(adapter)
        self.symbol, self.session = symbol, session
        self._past = deque(maxlen=max(15, self.adapter.stale_cap_bars or 0))
        self._last = None
        self._error = None

    def push(self, row, *, source_index):
        out = _failure("UNKNOWN", index=source_index, session_id=self.session["sessionId"], adapter=self.adapter, symbol=self.symbol)
        try:
            row = validate_source_bar(row, symbol=self.symbol, source_contract=self.adapter.source_contract)
            if row.get("sourceRef") is not None and row["sourceRef"] != self.adapter.source_ref:
                raise MicrostructureNotReady("SOURCE_BINDING_MISMATCH")
            if not self.session["start"] <= row["timestamp"] < row["end"] <= self.session["end"]:
                raise MicrostructureNotReady("BAR_OUTSIDE_SESSION")
        except MicrostructureNotReady as exc:
            self._error = exc.reason
            out["reasonCode"] = exc.reason
            return out
        start, end = row["timestamp"], row["end"]
        out.update(sourceBarStartTime=start.isoformat(), sourceBarEndTime=end.isoformat(), decisionTime=end.isoformat())
        expected = self.session["start"] if self._last is None else self._last + MINUTE
        if start != expected:
            self._error = "BAR_GRID_INCOMPLETE"
        self._last = start
        try:
            if self._error:
                raise MicrostructureNotReady(self._error)
            values, available = {}, end
            if any(f != "signed_vol_share_15m" for f in self.adapter.feature_ids):
                quote = validate_source_bar(row, symbol=self.symbol, source_contract=self.adapter.source_contract, required_fields=QUOTE_FIELDS)
                available = max(available, quote["quoteAvailableAt"])
                if quote["nbbo_quote_count"] == 0:
                    cap = self.adapter.stale_cap_bars
                    recent = [*self._past, quote][-(cap + 1):]
                    fresh = False
                    for prior in reversed(recent):
                        checked = validate_source_bar(prior, symbol=self.symbol, source_contract=self.adapter.source_contract, required_fields=("nbbo_quote_count",))
                        available = max(available, checked["quoteAvailableAt"])
                        if checked["nbbo_quote_count"] > 0:
                            fresh = True
                            break
                    if not fresh:
                        raise MicrostructureNotReady("STALE_QUOTE" if len(recent) == cap + 1 else "QUOTE_FRESHNESS_UNPROVEN")
                bid, ask, bs, ass = (quote[k] for k in QUOTE_FIELDS[:4])
                mid, depth = (bid + ask) / 2, max(bs + ass, EPS)
                quote_values = {
                    "rel_spread_close": (ask - bid) / max(mid, EPS),
                    "depth_imb": (bs - ass) / depth,
                    "microprice_dev": (ask * bs + bid * ass) / depth - mid,
                }
                values.update({k: v for k, v in quote_values.items() if k in self.adapter.feature_ids})
            if "signed_vol_share_15m" in self.adapter.feature_ids:
                if len(self._past) < 15:
                    raise MicrostructureNotReady("CARRIER_WARMUP_INCOMPLETE")
                prior_rows = list(self._past)[-15:]
                numerators, denominators = [], []
                for n, prior in enumerate(prior_rows):
                    if prior["timestamp"] != start - MINUTE * (15 - n):
                        raise MicrostructureNotReady("CARRIER_GRID_INCOMPLETE")
                    trade = validate_source_bar(prior, symbol=self.symbol, source_contract=self.adapter.source_contract, required_fields=CARRIER_FIELDS)
                    available = max(available, trade["tradeAvailableAt"])
                    numerators.append(trade["trade_at_ask"] + trade["trade_at_mid_ask"] - trade["trade_at_bid"] - trade["trade_at_bid_mid"])
                    denominators.append(max(trade["volume"] + trade["finra_volume"], 1))
                values["signed_vol_share_15m"] = math.fsum(numerators) / math.fsum(denominators)
            if not all(math.isfinite(v) for v in values.values()):
                raise MicrostructureNotReady("FEATURE_NUMERIC_INVALID")
            out.update(status="OK", reasonCode="FEATURE_ONLY_NO_SIGNAL", features=[values[k] for k in self.adapter.feature_ids], featureValues=values, featureAvailableAt=available.isoformat(), decisionTime=available.isoformat())
        except MicrostructureNotReady as exc:
            out["reasonCode"] = exc.reason
        except (OverflowError, ZeroDivisionError):
            out["reasonCode"] = "FEATURE_NUMERIC_INVALID"
        self._past.append(row)
        return out


def _feature_contexts(bars, *, calendar, adapter, symbol):
    sessions = _sessions(calendar, adapter, symbol)
    session_index, state, previous = 0, None, None
    for index, raw in enumerate(bars):
        try:
            row = validate_source_bar(raw, symbol=symbol, source_contract=adapter.source_contract)
            if row.get("sourceRef") is not None and row["sourceRef"] != adapter.source_ref:
                raise MicrostructureNotReady("SOURCE_BINDING_MISMATCH")
            start = row["timestamp"]
            if previous is not None and start <= previous:
                raise MicrostructureNotReady("BAR_ORDER_OR_DUPLICATE")
            previous = start
            while session_index < len(sessions) and start >= sessions[session_index]["end"]:
                session_index += 1
                state = None
            if session_index == len(sessions) or start < sessions[session_index]["start"]:
                raise MicrostructureNotReady("BAR_OUTSIDE_SESSION")
            session = sessions[session_index]
            if state is None:
                state = MicrostructureFeatureState(session=session, adapter=adapter, symbol=symbol)
            yield session, row, state.push(row, source_index=index)
        except MicrostructureNotReady as exc:
            if state is not None:
                state._error = exc.reason
            yield None, None, _failure(exc.reason, index=index, adapter=adapter, symbol=symbol)


def _close_source(function):
    from functools import wraps

    @wraps(function)
    def wrapped(bars, **kwargs):
        iterator = iter(bars)
        try:
            yield from function(iterator, **kwargs)
        finally:
            close = getattr(iterator, "close", None)
            if close is not None:
                close()
    return wrapped


@_close_source
def feature_receipts(bars, *, calendar, adapter, symbol):
    """One label-free receipt per source row, in source order, with bounded state."""
    try:
        adapter = MicrostructureAdapter.model_validate(adapter)
    except (ValueError, TypeError):
        yield _failure("CONFIG_NOT_READY", symbol=symbol)
        return
    try:
        for _, _, receipt in _feature_contexts(bars, calendar=calendar, adapter=adapter, symbol=symbol):
            yield receipt
    except MicrostructureNotReady as exc:
        yield _failure(exc.reason, adapter=adapter, symbol=symbol)


def _event(window, *, adapter, symbol, fit_cutoff):
    session, row, feature = window[0]
    out = {
        **feature, "schemaVersion": "ati.microstructure_direction_event.v1",
        "objectiveId": OBJECTIVE_ID, "label": None, "directionClass": None,
        "targetAvailableAt": None, "labelAdapterRef": adapter.ref,
        "conditionalPopulation": CONDITIONAL_POPULATION,
        "neutralBandBps": adapter.neutral_band_bps,
    }
    def fail(reason):
        return {**out, "status": "NOT_READY", "reasonCode": reason}
    if feature["status"] != "OK":
        return out
    if clock(feature["decisionTime"]) > row["end"]:
        return fail("NO_CAUSALLY_FILLABLE_ROWS")
    if len(window) != 17 or row["timestamp"] + 17 * MINUTE > session["end"]:
        return fail("TARGET_WINDOW_INCOMPLETE")
    for offset, (target_session, target_row, _) in enumerate(window):
        if target_session != session or target_row["timestamp"] != row["timestamp"] + offset * MINUTE:
            return fail("TARGET_GRID_INCOMPLETE")
    try:
        entry = validate_source_bar(window[1][1], symbol=symbol, source_contract=adapter.source_contract, required_fields=TARGET_FIELDS)
        exit_row = validate_source_bar(window[16][1], symbol=symbol, source_contract=adapter.source_contract, required_fields=TARGET_FIELDS)
        available = max(entry["tradeAvailableAt"], exit_row["tradeAvailableAt"], exit_row["end"])
        if fit_cutoff is not None and available > fit_cutoff:
            return fail("LABEL_NOT_AVAILABLE_AT_FIT_CUTOFF")
        exact = Decimal(str(exit_row["vwap"])) / Decimal(str(entry["vwap"])) - 1
        band = Decimal(str(adapter.neutral_band_bps)) / Decimal(10000)
        if abs(exact) <= band:
            return fail("NEUTRAL_RETURN_EXCLUDED")
        result = float(exact)
        if not math.isfinite(result) or abs(result) <= adapter.neutral_band_bps / 10000:
            return fail("TARGET_RETURN_NUMERIC_INVALID")
        direction = "UP" if exact > 0 else "DOWN"
        return {
            **out, "status": "OK", "reasonCode": "CONDITIONAL_DIRECTION_LABEL_ONLY",
            "label": int(direction == "UP"), "directionClass": direction,
            "forwardReturn": result, "entryVwap": entry["vwap"], "exitVwap": exit_row["vwap"],
            "targetStartTime": entry["timestamp"].isoformat(),
            "targetEndTime": exit_row["timestamp"].isoformat(),
            "targetObservationEndTime": exit_row["end"].isoformat(),
            "targetAvailableAt": available.isoformat(),
        }
    except MicrostructureNotReady as exc:
        return fail(exc.reason)


@_close_source
def event_rows(bars, *, calendar, adapter, symbol, fit_cutoff=None):
    """Yield one candidate per source minute; at most 17 target rows retained.

    VWAP is an outcome proxy, never an executable fill. No fit cutoff is invented;
    omitted cutoff leaves targetAvailableAt for the caller's sealed split checks.
    """
    try:
        adapter = MicrostructureAdapter.model_validate(adapter)
    except (ValueError, TypeError):
        yield _failure("CONFIG_NOT_READY", symbol=symbol)
        return
    cutoff = clock(fit_cutoff) if fit_cutoff is not None else None
    pending = deque()
    try:
        for context in _feature_contexts(bars, calendar=calendar, adapter=adapter, symbol=symbol):
            session, row, feature = context
            if session is None or (pending and pending[0][0] != session):
                while pending:
                    yield _event(list(pending), adapter=adapter, symbol=symbol, fit_cutoff=cutoff)
                    pending.popleft()
            if row is None:
                yield {**feature, "objectiveId": OBJECTIVE_ID, "label": None, "directionClass": None, "targetAvailableAt": None, "labelAdapterRef": adapter.ref}
                continue
            pending.append(context)
            if len(pending) != 17:
                continue
            yield _event(list(pending), adapter=adapter, symbol=symbol, fit_cutoff=cutoff)
            pending.popleft()
    except MicrostructureNotReady as exc:
        yield _failure(exc.reason, adapter=adapter, symbol=symbol)
    while pending:
        yield _event(list(pending), adapter=adapter, symbol=symbol, fit_cutoff=cutoff)
        pending.popleft()


def validate_event_dataset(dataset, *, adapter):
    """Reject a derived dataset that changes event, population, class or clock semantics."""
    adapter = MicrostructureAdapter.model_validate(adapter)
    if (
        dataset.get("objectiveId") != OBJECTIVE_ID or dataset.get("labelAdapterRef") != adapter.ref
        or dataset.get("labelHorizon") != HORIZON or dataset.get("labelHorizonBars") is not None
    ):
        raise MicrostructureNotReady("DATASET_LABEL_CONTRACT_MISMATCH")
    if not dataset.get("rows"):
        raise MicrostructureNotReady("NO_CAUSALLY_FILLABLE_ROWS")
    for row in dataset["rows"]:
        decision, feature_available, start, end, available, source_start, source_end, observation_end = map(clock, (
            row.get("decisionTime"), row.get("featureAvailableAt"), row.get("targetStartTime"),
            row.get("targetEndTime"), row.get("targetAvailableAt"),
            row.get("sourceBarStartTime"), row.get("sourceBarEndTime"), row.get("targetObservationEndTime"),
        ))
        value = row.get("forwardReturn")
        if (
            row.get("labelAdapterRef") != adapter.ref
            or row.get("conditionalPopulation") != CONDITIONAL_POPULATION
            or type(row.get("neutralBandBps")) not in (int, float)
            or row.get("neutralBandBps") != adapter.neutral_band_bps
            or type(value) not in (int, float) or not _finite(value)
            or abs(value) <= adapter.neutral_band_bps / 10000
            or type(row.get("label")) is not int or row["label"] not in (0, 1)
            or row.get("directionClass") != ("UP" if value > 0 else "DOWN")
            or row["label"] != int(value > 0)
            or not feature_available <= decision == start < end
            or source_start.second or source_start.microsecond
            or source_end != source_start + MINUTE or start != source_end
            or end - start != 15 * MINUTE or available < end + MINUTE
            or observation_end != end + MINUTE
            or decision.astimezone(NY).date() != end.astimezone(NY).date()
            or row.get("sessionId") != decision.astimezone(NY).date().isoformat()
        ):
            raise MicrostructureNotReady("DATASET_EVENT_ROW_INVALID")
