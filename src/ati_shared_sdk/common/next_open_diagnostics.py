"""Bounded public facts for strict next-open failures; never order payloads."""
from datetime import datetime
import math
import re
from typing import Mapping


NEXT_OPEN_ERRORS = {
    'exact_next_bar_open_exit_unavailable': 'EXACT_NEXT_BAR_OPEN_EXIT_UNAVAILABLE',
    'next-open clock is inside scheduled closure': 'NEXT_OPEN_CLOCK_INSIDE_SCHEDULED_CLOSURE',
}


def next_open_details(value):
    """Revalidate at each persistence/read boundary. Unknown fields are dropped."""
    if not isinstance(value, Mapping):
        return {}
    out = {}
    for key in ('expectedOpenEpoch', 'observedOpenEpoch', 'originalExpectedEpoch', 'resolvedExpectedEpoch'):
        item = value.get(key)
        if type(item) in (int, float) and math.isfinite(item) and 0 <= item <= 253402300799:
            out[key] = item
    for key in ('barTime', 'signalCreatedAt', 'closureStart', 'closureEnd'):
        item = value.get(key)
        if not isinstance(item, str) or not 1 <= len(item) <= 40:
            continue
        try:
            stamp = datetime.fromisoformat(item.replace('Z', '+00:00'))
            if stamp.tzinfo is not None and stamp.utcoffset() is not None:
                out[key] = stamp.isoformat().replace('+00:00', 'Z')
        except ValueError:
            pass
    patterns = {
        'symbol': r'[A-Z0-9._-]{1,32}',
        'orderId': r'pending-(?:entry|exit)-[a-f0-9]{16}',
        'scheduleHash': r'[a-f0-9]{64}',
        'scheduleId': r'[A-Za-z0-9._:-]{1,160}',
        # References are identifiers, not URL query strings or free-form text.
        'evidenceRef': r'[A-Za-z0-9._:/#-]{1,256}',
    }
    for key, pattern in patterns.items():
        item = value.get(key)
        if isinstance(item, str) and re.fullmatch(pattern, item):
            out[key] = item
    return out


class NextOpenExecutionError(ValueError):
    """Same ValueError message/strict failure, with independently safe evidence."""
    def __init__(self, message, **details):
        if message not in NEXT_OPEN_ERRORS:
            raise ValueError('unsupported next-open diagnostic')
        super().__init__(message)
        self.next_open_diagnostic = {
            'code': NEXT_OPEN_ERRORS[message], 'details': next_open_details(details),
        }
