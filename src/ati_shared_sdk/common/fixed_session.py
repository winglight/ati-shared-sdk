"""User-configured local trading clock; no exchange calendar or broker lookup."""
from datetime import datetime, time, timezone, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def normalize_fixed_session(raw):
    if not isinstance(raw, dict) or set(raw) != {'timezone', 'open', 'close', 'weekdays'}:
        raise ValueError('fixedSession requires timezone, open, close and weekdays')
    try:
        ZoneInfo(raw['timezone'])
        clocks = [time.fromisoformat(raw[key]) for key in ('open', 'close')]
    except (ValueError, TypeError, ZoneInfoNotFoundError) as exc:
        raise ValueError('fixedSession requires an IANA timezone and HH:MM clocks') from exc
    if any(type(raw[key]) is not str or len(raw[key]) != 5 for key in ('open', 'close')):
        raise ValueError('fixedSession clocks must use HH:MM')
    if not clocks[0] < clocks[1]:
        raise ValueError('fixedSession close must follow open on the same local day')
    days = raw['weekdays']
    if not isinstance(days, list) or not days or any(type(day) is not int or not 0 <= day <= 6 for day in days) or len(set(days)) != len(days):
        raise ValueError('fixedSession weekdays must be distinct integers from 0 to 6')
    return {**raw, 'weekdays': sorted(days)}


class FixedSessionClock:
    def __init__(self, raw):
        self.policy = normalize_fixed_session(raw)
        self.zone = ZoneInfo(self.policy['timezone'])

    def at(self, timestamp, timeframe='1m'):
        from .session_risk import ExchangeSession, session_utc
        moment = session_utc(timestamp)
        day = moment.astimezone(self.zone).date()
        if day.weekday() not in self.policy['weekdays']:
            return None
        opened, closed = [datetime.combine(day, time.fromisoformat(self.policy[key]), self.zone).astimezone(timezone.utc)
                          for key in ('open', 'close')]
        return ExchangeSession(opened, closed, opened) if opened <= moment < closed else None

    def daily_context_ready_at(self, label):
        """Adopt an undated-end daily context at the next configured open.

        The UTC-midnight value is a date label. This is a conservative strategy
        observation policy, not a claim about vendor publication or settlement.
        The same labelled day's final OHLC never reaches its intraday entries.
        """
        from .session_risk import session_utc
        stamp = session_utc(label)
        if any((stamp.hour, stamp.minute, stamp.second, stamp.microsecond)):
            raise ValueError('Fixed-clock daily context requires a UTC-midnight date label')
        day = stamp.date() + timedelta(days=1)
        for _ in range(7):
            if day.weekday() in self.policy['weekdays']:
                return datetime.combine(day, time.fromisoformat(self.policy['open']), self.zone).astimezone(timezone.utc)
            day += timedelta(days=1)
        raise ValueError('Fixed-clock daily context has no configured opening day')


def fixed_session_schema():
    return {'type': 'object', 'additionalProperties': False,
        'required': ['timezone', 'open', 'close', 'weekdays'], 'properties': {
            'timezone': {'type': 'string', 'minLength': 1},
            'open': {'type': 'string', 'pattern': r'^\d{2}:\d{2}$'},
            'close': {'type': 'string', 'pattern': r'^\d{2}:\d{2}$'},
            'weekdays': {'type': 'array', 'minItems': 1, 'maxItems': 7, 'uniqueItems': True,
                         'items': {'type': 'integer', 'minimum': 0, 'maximum': 6}}}}
