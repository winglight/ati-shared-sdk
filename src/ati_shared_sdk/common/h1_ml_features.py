"""Preregistered equity H1 candidate profile over closed RTH one-minute bars.

The batch path uses the existing indicator primitives; the streaming path
maintains independent Wilder ATR20, HLC3 VWAP and five-minute state. Candidate
direction is supplied by the owned rule ledger, never inferred from outcomes.
Calendar opens/closes must come from the bound market-data source.
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

H1_PROFILE_ID = "equity-h1-or15-atr20-v1"
H1_FEATURE_NAMES = (
    "f_direction", "f_breakout_atr", "f_vwap_distance_atr", "f_range_atr",
    "f_body_atr", "f_close_location", "f_log_volume", "f_session_fraction",
)


def _time(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("h1_timestamp_must_be_aware")
    return parsed.astimezone(UTC)


def _calendar(rows: Sequence[Mapping[str, Any]]) -> list[tuple[datetime, datetime]]:
    sessions = [(_time(r.get("sessionOpen", r.get("startTime"))),
                 _time(r.get("sessionClose", r.get("endTime")))) for r in rows]
    if not sessions:
        raise ValueError("h1_session_calendar_required")
    for i, (op, cl) in enumerate(sessions):
        if cl <= op or (cl-op).total_seconds() % 300 or op.second or op.microsecond:
            raise ValueError("h1_session_calendar_invalid")
        local_open = op.astimezone(ZoneInfo("America/New_York"))
        local_close = cl.astimezone(ZoneInfo("America/New_York"))
        if (local_open.date() != local_close.date()
                or (local_open.hour, local_open.minute) != (9, 30)
                or (local_close.hour, local_close.minute) not in {(13, 0), (16, 0)}):
            raise ValueError("h1_session_calendar_profile_mismatch")
        if i and op < sessions[i-1][1]:
            raise ValueError("h1_session_calendar_order_invalid")
    return sessions


def _minutes(rows: Sequence[Mapping[str, Any]], sessions: list[tuple[datetime, datetime]]):
    previous = None
    session_index = 0
    expected = sessions[0][0]
    for raw in rows:
        t = _time(raw["timestamp"])
        if t.second or t.microsecond or (previous is not None and t <= previous):
            raise ValueError("h1_minute_order_invalid")
        while session_index < len(sessions) and t >= sessions[session_index][1]:
            session_index += 1
        if session_index == len(sessions) or t < sessions[session_index][0]:
            raise ValueError("h1_minute_outside_bound_session")
        v = {name: float(raw[name]) for name in ("open", "high", "low", "close", "volume")}
        if (not all(math.isfinite(x) for x in v.values()) or v["volume"] < 0
                or min(v[x] for x in ("open", "high", "low", "close")) <= 0
                or v["low"] > min(v["open"], v["close"])
                or v["high"] < max(v["open"], v["close"])):
            raise ValueError("h1_minute_ohlcv_invalid")
        if "availableAt" in raw and _time(raw["availableAt"]) != t + timedelta(minutes=1):
            raise ValueError("h1_minute_availability_invalid")
        for field in ("is_closed", "isClosed", "closed"):
            if raw.get(field) is not None and raw[field] is not True:
                raise ValueError("h1_minute_not_closed")
        for field in ("availableAt", "available_at", "end"):
            if raw.get(field) is not None and _time(raw[field]) != t + timedelta(minutes=1):
                raise ValueError("h1_minute_availability_invalid")
        if t != expected:
            raise ValueError("h1_causal_prefix_incomplete")
        yield session_index, t, v
        previous = t
        expected = t + timedelta(minutes=1)
        if expected == sessions[session_index][1] and session_index+1 < len(sessions):
            expected = sessions[session_index+1][0]


def _vector(bar, atr, vwap, opening, op, cl, side):
    if side not in {"LONG", "SHORT"}:
        raise ValueError("h1_candidate_side_invalid")
    if atr is None or atr <= 0 or vwap is None or opening is None:
        return {name: None for name in H1_FEATURE_NAMES}
    d = 1.0 if side == "LONG" else -1.0
    hi, lo = opening
    height = bar["high"] - bar["low"]
    available = bar["timestamp"] + timedelta(minutes=5)
    values = (d, (bar["close"]-hi)/atr if d == 1 else (lo-bar["close"])/atr,
              d*(bar["close"]-vwap)/atr, (hi-lo)/atr,
              (bar["close"]-bar["open"])/atr,
              (bar["close"]-bar["low"])/height if height else .5,
              math.log1p(bar["volume"]), (available-op)/(cl-op))
    if not all(math.isfinite(x) for x in values):
        raise ValueError("h1_feature_not_finite")
    return dict(zip(H1_FEATURE_NAMES, values, strict=True))


def _candidate_index(candidates):
    indexed = defaultdict(list)
    identities = set()
    for i, row in enumerate(candidates):
        identity = row.get("candidateId")
        if not identity or identity in identities:
            raise ValueError("h1_candidate_identity_invalid")
        identities.add(identity)
        available = _time(row.get("availableAt", row.get("decisionTime")))
        if row.get("eventTime") is not None and _time(row["eventTime"]) != available-timedelta(minutes=5):
            raise ValueError("h1_candidate_clock_invalid")
        if row.get("side") not in {"LONG", "SHORT"}:
            raise ValueError("h1_candidate_side_invalid")
        indexed[available].append((i, row["side"]))
    return indexed


def batch_h1_candidate_features(rows, *, candidates, session_calendar):
    """Independent batch reference, preserving ATR state across sessions."""
    from .strategy_semantics.indicators import atr_series, session_vwap_series
    sessions = _calendar(session_calendar)
    index = _candidate_index(candidates)
    grouped = defaultdict(list)
    for sid, t, values in _minutes(rows, sessions):
        op, _ = sessions[sid]
        bucket = op + timedelta(seconds=((t-op).total_seconds()//300)*300)
        grouped[(sid, bucket)].append((t, values))
    bars = []
    for (sid, t), items in sorted(grouped.items()):
        if [x[0] for x in items] != [t+timedelta(minutes=i) for i in range(5)]:
            continue
        bars.append({"sid": sid, "timestamp": t, "open": items[0][1]["open"],
                     "high": max(x[1]["high"] for x in items),
                     "low": min(x[1]["low"] for x in items), "close": items[-1][1]["close"],
                     "volume": math.fsum(x[1]["volume"] for x in items)})
    atr = atr_series([b["high"] for b in bars], [b["low"] for b in bars],
                     [b["close"] for b in bars], 20,
                     timestamps=[b["timestamp"] for b in bars], interval_seconds=300)
    vwap = session_vwap_series(bars, price_source="hlc3", session_timezone="America/New_York", reset_time="09:30:00")
    opening = {}
    for sid, (op, _) in enumerate(sessions):
        first = [b for b in bars if b["sid"] == sid and op <= b["timestamp"] < op+timedelta(minutes=15)]
        if [b["timestamp"] for b in first] == [op+timedelta(minutes=i) for i in (0,5,10)]:
            opening[sid] = (max(b["high"] for b in first), min(b["low"] for b in first))
    result = [None]*len(candidates)
    for b, a, v in zip(bars, atr, vwap, strict=True):
        sid = b["sid"]; op, cl = sessions[sid]; at = b["timestamp"]+timedelta(minutes=5)
        if b["timestamp"] < op+timedelta(minutes=15) or at >= cl:
            continue
        for i, side in index.get(at, ()):
            result[i] = _vector(b, a, v, opening.get(sid), op, cl, side)
    if any(v is None for v in result):
        raise ValueError("h1_candidate_closed_bar_unavailable")
    return result


def stream_h1_candidate_features(rows, *, candidates, session_calendar):
    """Evaluate only already closed five-minute bars, without future OHLCV."""
    sessions = _calendar(session_calendar)
    index = _candidate_index(candidates)
    result = [None]*len(candidates)
    active = None; minute_buffer = []; first = []; opening = None
    true_ranges = []; running_atr = None; previous_close = None; previous_time = None
    total_pv = total_volume = 0.0
    for sid, t, values in _minutes(rows, sessions):
        op, cl = sessions[sid]
        bucket = op+timedelta(seconds=((t-op).total_seconds()//300)*300)
        if active != (sid, bucket):
            if active is None or active[0] != sid:
                first = []; opening = None; total_pv = total_volume = 0.0
            active = (sid, bucket); minute_buffer = []
        minute_buffer.append((t, values))
        if t != bucket+timedelta(minutes=4):
            continue
        if [x[0] for x in minute_buffer] != [bucket+timedelta(minutes=i) for i in range(5)]:
            continue
        b = {"timestamp": bucket, "open": minute_buffer[0][1]["open"],
             "high": max(x[1]["high"] for x in minute_buffer),
             "low": min(x[1]["low"] for x in minute_buffer), "close": values["close"],
             "volume": math.fsum(x[1]["volume"] for x in minute_buffer)}
        tr = b["high"]-b["low"]
        if previous_time is not None and (bucket-previous_time).total_seconds() <= 600:
            tr = max(tr, abs(b["high"]-previous_close), abs(b["low"]-previous_close))
        true_ranges.append(tr)
        if len(true_ranges) == 20:
            running_atr = math.fsum(true_ranges)/20
        elif len(true_ranges) > 20:
            running_atr = (running_atr*19+tr)/20
        previous_close = b["close"]; previous_time = bucket
        total_pv += (b["high"]+b["low"]+b["close"])/3*b["volume"]
        total_volume += b["volume"]
        vwap = total_pv/total_volume if total_volume else None
        if bucket < op+timedelta(minutes=15):
            first.append(b)
            if [x["timestamp"] for x in first] == [op+timedelta(minutes=i) for i in (0,5,10)]:
                opening = (max(x["high"] for x in first), min(x["low"] for x in first))
            continue
        available = bucket+timedelta(minutes=5)
        if available >= cl:
            continue
        for i, side in index.get(available, ()):
            result[i] = _vector(b, running_atr, vwap, opening, op, cl, side)
    if any(v is None for v in result):
        raise ValueError("h1_candidate_closed_bar_unavailable")
    return result
