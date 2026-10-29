"""Opt-in source-backed daily clocks; not a legacy label reinterpretation.

Proof hashes attest content integrity, not publisher authenticity. Consumers must
resolve expected proof/source/calendar hashes through their trusted owner and
pinned source manifest, never from client payloads. No native runner is enabled
by importing this module. Ordinary bar_clock.v1 and next-open rules are unchanged.
"""
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
import hashlib
import json
import math
import re
from zoneinfo import ZoneInfo

PROOF_SCHEMA = 'daily-minute-clock-proof.v1'
CLOCK_SCHEMA = 'daily-execution-clock.v1'
CALENDAR_SCHEMA = 'daily-matching-calendar.v1'
BASIS = 'nominal_chicago_17_aggregation_boundary_not_observed_publication.v1'
SOURCE_SEMANTICS = 'ordered_utc_minutes.chicago_17_trade_date.v1'
_ZONE = ZoneInfo('America/Chicago')
_MINUTE = timedelta(minutes=1)
_SHA = re.compile(r'[a-f0-9]{64}')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _stamp(value):
    if getattr(value, 'nanosecond', 0):
        raise ValueError('daily_clock_submicrosecond_timestamp')
    if isinstance(value, str):
        if len(value) > 40 or re.search(r'\.\d{7,}', value):
            raise ValueError('daily_clock_invalid_timestamp')
        value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('daily_clock_aware_timestamp_required')
    return value.astimezone(UTC)


def _text(value):
    return _stamp(value).isoformat().replace('+00:00', 'Z')


def _label(value):
    stamp = _stamp(value)
    if stamp.time() != time():
        raise ValueError('daily_clock_trade_date_label_required')
    return stamp


def _trade_date(stamp):
    local = stamp.astimezone(_ZONE)
    return local.date() + (timedelta(days=1) if local.hour >= 17 else timedelta())


def _sequence_hash(values):
    h = hashlib.sha256(); h.update(b'[')
    for index, value in enumerate(values):
        if index:
            h.update(b',')
        h.update(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode())
    h.update(b']')
    return h.hexdigest()


def build_daily_minute_proof(rows, *, trade_date_label, source_contract, instrument_id, available_at=None):
    """Hash actual ordered minute tuples (timestamp, O,H,L,C,V), never infer gaps.

    Source acquisition/rollover permissions remain with the importer. Generated
    availability is conservative model evidence, not a vendor publication claim.
    The caller persists this proof with the unchanged OHLCV daily aggregation.
    """
    label = _label(trade_date_label)
    if not isinstance(instrument_id, str) or not re.fullmatch(r'future\.[A-Z0-9._-]{1,32}', instrument_id):
        raise ValueError('daily_clock_instrument_required')
    if not isinstance(source_contract, str) or not re.fullmatch(r'[A-Z0-9._@:+-]{1,160}', source_contract):
        raise ValueError('daily_clock_source_contract_required')
    times, content, previous = [], [], None
    for row in rows:
        if len(times) >= 1440:
            raise ValueError('daily_clock_minute_count_invalid')
        if len(row) != 6:
            raise ValueError('daily_clock_minute_shape_invalid')
        stamp = _stamp(row[0])
        if stamp.second or stamp.microsecond or (previous is not None and stamp <= previous):
            raise ValueError('daily_clock_minutes_not_strictly_ordered')
        if _trade_date(stamp) != label.date():
            raise ValueError('daily_clock_minute_trade_date_mismatch')
        values = list(row[1:])
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in values):
            raise ValueError('daily_clock_nonfinite_ohlcv')
        # Databento minute volume is an integer contract count. Within this
        # explicit domain pandas and scalar sum agree exactly; never alter
        # the legacy producer OHLCV to make a rounded proof fit.
        if values[4] < 0 or values[4] > 2**53 or int(values[4]) != values[4]:
            raise ValueError('daily_clock_integer_volume_required')
        values = [float(v) for v in values]
        o, h, l, c, v = values
        if v < 0 or h < max(o, l, c) or l > min(o, h, c):
            raise ValueError('daily_clock_invalid_ohlcv')
        times.append(_text(stamp)); content.append([_text(stamp), *values]); previous = stamp
    if not times or len(times) > 1440:
        raise ValueError('daily_clock_minute_count_invalid')
    nominal = datetime.combine(label.date(), time(17), _ZONE).astimezone(UTC)
    available = max(nominal, _stamp(times[-1]) + _MINUTE,
                    _stamp(available_at) if available_at is not None else nominal)
    volume = sum(int(r[5]) for r in content)
    if volume > 2**53:
        raise ValueError('daily_clock_volume_precision_exceeded')
    proof = dict(schemaVersion=PROOF_SCHEMA, sourceSemantics=SOURCE_SEMANTICS,
        instrumentId=instrument_id, sourceContract=source_contract,
        tradeDateLabel=_text(label), firstMinuteTime=times[0], lastMinuteTime=times[-1],
        minuteCount=len(times), minuteTimesHash=_sequence_hash(times),
        sourceMinuteHash=_sequence_hash(content),
        dailyOhlcvHash=digest([content[0][1], max(r[2] for r in content),
            min(r[3] for r in content), content[-1][4], float(volume)]),
        availableAt=_text(available), availabilityBasis=BASIS)
    return {**proof, 'proofHash': digest(proof)}


_PROOF_KEYS = {'schemaVersion', 'sourceSemantics', 'instrumentId', 'sourceContract', 'tradeDateLabel', 'firstMinuteTime',
    'lastMinuteTime', 'minuteCount', 'minuteTimesHash', 'sourceMinuteHash', 'dailyOhlcvHash',
    'availableAt', 'availabilityBasis', 'proofHash'}


def validate_daily_proof(proof, *, expected_proof_hash, expected_source_minute_hash,
                         expected_source_contract, daily_ohlcv):
    """Expected hashes must come from the trusted pinned physical-source owner."""
    if not isinstance(proof, Mapping) or set(proof) != _PROOF_KEYS:
        raise ValueError('daily_clock_complete_source_proof_required')
    if (proof['schemaVersion'] != PROOF_SCHEMA or proof['availabilityBasis'] != BASIS
            or proof['sourceSemantics'] != SOURCE_SEMANTICS):
        raise ValueError('daily_clock_source_semantics_mismatch')
    for name in ('minuteTimesHash', 'sourceMinuteHash', 'dailyOhlcvHash', 'proofHash'):
        if not isinstance(proof[name], str) or not _SHA.fullmatch(proof[name]):
            raise ValueError('daily_clock_invalid_hash')
    if (not isinstance(daily_ohlcv, (list, tuple)) or len(daily_ohlcv) != 5
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in daily_ohlcv)):
        raise ValueError('daily_clock_invalid_daily_ohlcv')
    if (proof['proofHash'] != expected_proof_hash or proof['sourceMinuteHash'] != expected_source_minute_hash
            or proof['sourceContract'] != expected_source_contract
            or digest({k:v for k,v in proof.items() if k != 'proofHash'}) != proof['proofHash']
            or digest([float(v) for v in daily_ohlcv]) != proof['dailyOhlcvHash']):
        raise ValueError('daily_clock_source_binding_mismatch')
    label = _label(proof['tradeDateLabel'])
    first, last, available = map(_stamp, (proof['firstMinuteTime'], proof['lastMinuteTime'], proof['availableAt']))
    nominal = datetime.combine(label.date(), time(17), _ZONE).astimezone(UTC)
    if (type(proof['minuteCount']) is not int or not 1 <= proof['minuteCount'] <= 1440
            or first > last or any(t.second or t.microsecond for t in (first, last))
            or _trade_date(first) != label.date() or _trade_date(last) != label.date()
            or available < max(last + _MINUTE, nominal)
            or not isinstance(proof['sourceContract'], str)
            or not re.fullmatch(r'[A-Z0-9._@:+-]{1,160}', proof['sourceContract'])
            or not isinstance(proof['instrumentId'], str)
            or not re.fullmatch(r'future\.[A-Z0-9._-]{1,32}', proof['instrumentId'])):
        raise ValueError('daily_clock_source_proof_inconsistent')
    return dict(proof)


def _calendar(value, expected_hash, needed_dates):
    """Validate a complete, externally verified frozen calendar, not infer one."""
    keys = {'schemaVersion', 'instrumentId', 'calendarId', 'evidenceRef', 'startDate', 'endDateExclusive', 'days'}
    if (not isinstance(value, Mapping) or set(value) != keys or value['schemaVersion'] != CALENDAR_SCHEMA
            or not isinstance(expected_hash, str) or not _SHA.fullmatch(expected_hash)
            or digest(value) != expected_hash
            or any(not isinstance(value[k], str) or not 1 <= len(value[k]) <= 256 for k in ('calendarId','evidenceRef'))):
        raise ValueError('daily_clock_calendar_binding_mismatch')
    start, end = date.fromisoformat(value['startDate']), date.fromisoformat(value['endDateExclusive'])
    if not 0 < (end-start).days <= 3660 or not isinstance(value['days'], list) or len(value['days']) != (end-start).days:
        raise ValueError('daily_clock_calendar_scope_incomplete')
    days, previous = {}, None
    for index, row in enumerate(value['days']):
        day = start + timedelta(days=index)
        if (not isinstance(row, Mapping) or set(row) != {'tradeDate', 'matchingIntervals'}
                or row['tradeDate'] != day.isoformat() or not isinstance(row['matchingIntervals'], list)
                or len(row['matchingIntervals']) > 24):
            raise ValueError('daily_clock_calendar_day_missing')
        times, count = [], 0
        needed = day.isoformat() in needed_dates
        for interval in row['matchingIntervals']:
            if not isinstance(interval, Mapping) or set(interval) != {'openTime', 'closeTime'}:
                raise ValueError('daily_clock_calendar_interval_invalid')
            opened, closed = _stamp(interval['openTime']), _stamp(interval['closeTime'])
            if (opened >= closed or (closed-opened).total_seconds() > 86400
                    or any(t.second or t.microsecond for t in (opened,closed))
                    or _trade_date(opened) != day or _trade_date(closed-_MINUTE) != day
                    or previous is not None and opened < previous):
                raise ValueError('daily_clock_calendar_interval_invalid')
            cursor = opened
            count += int((closed - opened).total_seconds() // 60)
            if count > 1440:
                raise ValueError('daily_clock_calendar_day_too_large')
            if needed:
                while cursor < closed:
                    times.append(_text(cursor)); cursor += _MINUTE
            previous = closed
        # Keep only a bounded daily summary, not years of minute strings.
        days[day.isoformat()] = (dict(minuteCount=len(times),
            minuteTimesHash=_sequence_hash(times), firstMinuteTime=times[0],
            lastMinuteTime=times[-1]) if times else ({'hasSession': True} if count else {}))
    return days


def resolve_daily_execution_clock(previous, current, *, previous_binding, current_binding,
                                  previous_ohlcv, current_ohlcv, calendar, expected_calendar_hash):
    """Opt-in causal resolver, no market data lookup, state mutation or fills.

    Bindings contain expected_proof_hash/expected_source_minute_hash resolved by
    the source owner and expected_source_contract from its authorized continuous
    contract chain for each trade date. In particular a rollover pair must be
    explicitly authorized by that frozen manifest, never copied from client
    proof fields or inferred from adjacent observations. Calendar/hash also
    require owner verification jointly bound to the instrument and source.
    Missing first/interior/last minutes and missing calendar dates fail closed.

    Current-day complete proof/OHLCV are OFFLINE DATA-INTEGRITY inputs only.
    Never use their future high/low/close/volume or minute completeness to drive
    the opening signal. The returned value contains clocks/identities only;
    availability-aware replay must separately gate all strategy observations.
    """
    p = validate_daily_proof(previous, daily_ohlcv=previous_ohlcv, **previous_binding)
    c = validate_daily_proof(current, daily_ohlcv=current_ohlcv, **current_binding)
    if p['instrumentId'] != c['instrumentId'] or calendar.get('instrumentId') != c['instrumentId']:
        raise ValueError('daily_clock_instrument_calendar_mismatch')
    labels = [p['tradeDateLabel'][:10], c['tradeDateLabel'][:10]]
    days = _calendar(calendar, expected_calendar_hash, set(labels))
    for proof, label in zip((p,c), labels):
        expected = days.get(label)
        if not expected:
            raise ValueError('daily_clock_calendar_scope_or_session_missing')
        if any(proof[key] != expected[key] for key in (
                'minuteTimesHash', 'minuteCount', 'firstMinuteTime', 'lastMinuteTime')):
            raise ValueError('daily_clock_expected_minutes_unavailable')
    later = [label for label, slots in days.items() if label > labels[0] and slots]
    if not later or labels[1] != later[0]:
        raise ValueError('daily_clock_next_session_missing')
    expected_open = _stamp(days[labels[1]]['firstMinuteTime'])
    if _stamp(p['availableAt']) > expected_open:
        raise ValueError('daily_clock_signal_unavailable_at_expected_open')
    return dict(schemaVersion=CLOCK_SCHEMA, signalAvailableAt=p['availableAt'],
        tradeDateLabel=c['tradeDateLabel'], expectedOpenTime=_text(expected_open),
        observedOpenTime=c['firstMinuteTime'], calendarHash=expected_calendar_hash,
        sourceProofHash=c['proofHash'], previousSourceProofHash=p['proofHash'])
