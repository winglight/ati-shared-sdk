"""Correlate option decisions across services sharing a monotonic clock."""

import json
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from time import monotonic_ns
from uuid import uuid4

from .canonical import digest, utc_string


def _clock_id():
    # Linux containers share the host's monotonic clock unless they run in a
    # separate time namespace. On other platforms use a per-process identity.
    try:
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        namespace = Path('/proc/self/ns/time').readlink()
        return sha256(f'{boot}:{namespace}'.encode()).hexdigest()
    except OSError:
        return uuid4().hex


CLOCK_ID = _clock_id()
LOG_PREFIX = 'option_decision_latency '


def exit_trace(intent_id):
    return digest(['option-close', intent_id])


def order_attempt(order_group_id):
    return digest(['option-order', order_group_id])


def mark():
    return {'clock_id': CLOCK_ID, 'monotonic_ns': monotonic_ns(),
            'observed_at': utc_string(datetime.now(timezone.utc))}


def record(logger, trace_id, point, timestamp, **facts):
    """Emit one sample with no account identifiers, order payload, or prices."""
    sample = {'trace_id': trace_id, 'point': point, **timestamp, **facts}
    logger.info('%s%s', LOG_PREFIX, json.dumps(sample, separators=(',', ':'), allow_nan=False))
